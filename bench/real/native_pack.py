"""Copy a quiescent, disposable compiler cache on local macOS APFS.

The input and the requested destination must be separate directories.
Stage a read-only snapshot of eligible regular files using APFS clones.
Only those private clones go through ditto. Recheck the entire source and
copy before publishing a new directory with RENAME_EXCL. Never delete or
replace a source entry, even when packing fails.
"""
from contextlib import contextmanager
from collections import Counter
import ctypes
import errno
import os
from pathlib import Path
import resource
import shutil
import stat
import sys
import tempfile
import time

from apfs_usage import Allocation

COMPRESSED = 0x20
DATALESS = 0x40000000
NOFOLLOW_ANY = 0x20000000
RENAME_EXCL = 4
CHUNK = 1 << 20
# Oversized binaries are usually incompressible through ditto. Cloning
# them keeps any data stream also shared by the public Cargo target.
MAX_CANDIDATE = 512 * CHUNK

if sys.platform == "darwin":
    _libc = ctypes.CDLL(None, use_errno=True)
    _clone = _libc.fclonefileat
    _clone.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_int)
    _rename = _libc.renameatx_np
    _rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    _attributes = _libc.flistxattr
    _attributes.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int)
    _attributes.restype = ctypes.c_ssize_t


def require(ok, message):
    if not ok:
        raise ValueError(message)


def checked(rc):
    if rc < 0:
        code = ctypes.get_errno() or errno.EIO
        raise OSError(code, os.strerror(code))
    return rc


def stamp(s):
    return (s.st_dev, s.st_ino, s.st_nlink, s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns,
            s.st_uid, s.st_gid, s.st_flags)


@contextmanager
def opened(path, *, directory=False, expected=None):
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | NOFOLLOW_ANY
    fd = os.open(path, flags | (os.O_DIRECTORY if directory else 0))
    try:
        actual = os.fstat(fd)
        require((stat.S_ISDIR if directory else stat.S_ISREG)(actual.st_mode), "unexpected entry type")
        if expected is not None:
            require(stamp(actual) == stamp(expected), "entry changed before open")
        yield fd
        if expected is not None:
            require(stamp(os.fstat(fd)) == stamp(expected), "entry changed while open")
    finally:
        os.close(fd)


def safe_entry(info, device, *, check_links_later=False):
    require(info.st_dev == device and info.st_uid == os.geteuid() and not info.st_flags & DATALESS,
            "unexpected device, owner or cloud placeholder")
    require(not info.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX | stat.S_IWOTH),
            "unexpected cache permissions")
    require(stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and
            (info.st_nlink == 1 or check_links_later and info.st_nlink > 1)),
            "unsupported link, mount or special cache entry")


def hard_links(entries):
    """Accept only complete groups. A single unseen alias can refer outside the cache."""
    links, first, counts = {}, {}, Counter()
    for name, info in entries.items():
        if not stat.S_ISREG(info.st_mode) or info.st_nlink == 1:
            continue
        counts[info.st_ino] += 1
        prior = first.setdefault(info.st_ino, name)
        require(stamp(entries[prior]) == stamp(info), "inconsistent hard link metadata")
        if name != prior:
            links[name] = prior
    require(all(counts[key] == entries[name].st_nlink for key, name in first.items()),
            "hard link outside the cache or missing from the inventory")
    return links


def inventory(root):
    start = root.lstat()
    require(stat.S_ISDIR(start.st_mode), "expected a cache directory")
    safe_entry(start, start.st_dev)
    entries = {Path("."): start}
    usage = Allocation()
    with opened(root, directory=True, expected=start) as pin:
        def visit(fd, folder):
            for name in sorted(os.listdir(fd)):
                item = os.stat(name, dir_fd=fd, follow_symlinks=False)
                safe_entry(item, start.st_dev, check_links_later=True)
                relative = folder / name
                entries[relative] = item
                if stat.S_ISDIR(item.st_mode):
                    with opened(root / relative, directory=True, expected=item) as child:
                        visit(child, relative)
        visit(pin, Path("."))
    aliases = hard_links(entries)
    for name, info in entries.items():
        if stat.S_ISREG(info.st_mode) and name not in aliases:
            usage.visit(root / name, info)
    return entries, usage.fields()["apfs_unique_bytes"]


def candidate(s):
    return (4096 <= s.st_size < MAX_CANDIDATE and s.st_flags == 0
            and s.st_blocks * 512 >= s.st_size)


def snapshot(source, entries, raw):
    # Numeric names avoid exposing paths to the recursive system copier.
    # Never transform a file with application-specific extended attributes.
    names, aliases = {}, hard_links(entries)
    with opened(raw, directory=True) as dst:
        for rel, info in entries.items():
            if rel not in aliases and stat.S_ISREG(info.st_mode) and candidate(info):
                with opened(source / rel, expected=info) as fd:
                    if checked(_attributes(fd, None, 0, 0)):
                        continue
                    name = str(len(names))
                    checked(_clone(fd, dst, os.fsencode(name), 0))
                    names[rel] = name
    return names


def compress(raw, processed):
    tool = "/usr/bin/ditto"
    pid = os.posix_spawn(tool, [tool, "--noclone", "--hfsCompression", str(raw), str(processed)],
                         {"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    child, status, cost = os.wait4(pid, 0)
    require(child == pid and os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0,
            "ditto did not finish the cache copy")
    return cost


def assemble(source, entries, names, processed, output):
    copied = 0
    aliases = hard_links(entries)
    for rel, info in entries.items():
        target = output / rel
        if stat.S_ISDIR(info.st_mode):
            target.mkdir(mode=0o700)
            continue
        if rel in aliases:
            # Both names belong to the new tree. Never link to the input.
            primary = output / aliases[rel]
            with opened(primary.parent, directory=True) as src, opened(target.parent, directory=True) as dst:
                first = os.stat(primary.name, dir_fd=src, follow_symlinks=False)
                require(stat.S_ISREG(first.st_mode) and first.st_dev == info.st_dev
                        and first.st_ino != info.st_ino and first.st_nlink < info.st_nlink,
                        "unexpected hard link source")
                os.link(primary.name, target.name, src_dir_fd=src, dst_dir_fd=dst, follow_symlinks=False)
                alias = os.stat(target.name, dir_fd=dst, follow_symlinks=False)
                require(os.path.samestat(first, alias) and alias.st_nlink == first.st_nlink + 1,
                        "destination hard link changed")
            continue
        chosen, expected = source / rel, info
        if rel in names:
            alternative = processed / names[rel]
            other = alternative.lstat()
            safe_entry(other, info.st_dev)
            require(stat.S_ISREG(other.st_mode) and other.st_size == info.st_size,
                    "system copy has an unexpected size or type")
            if other.st_flags & COMPRESSED and other.st_blocks < info.st_blocks:
                chosen, expected = alternative, other
                copied += 1
        with opened(chosen, expected=expected) as fd, opened(target.parent, directory=True) as parent:
            checked(_clone(fd, parent, os.fsencode(target.name), 0))
        # Never chmod or utime the source. The clone has a distinct inode.
        with opened(target) as fd:
            clone = os.fstat(fd)
            require(clone.st_dev == info.st_dev and clone.st_ino != info.st_ino and clone.st_nlink == 1,
                    "unexpected destination inode")
            if clone.st_mode != info.st_mode:
                os.fchmod(fd, stat.S_IMODE(info.st_mode))
            if clone.st_mtime_ns != info.st_mtime_ns:
                os.utime(fd, ns=(info.st_atime_ns, info.st_mtime_ns))
    for rel in reversed(entries):
        info = entries[rel]
        if stat.S_ISDIR(info.st_mode):
            with opened(output / rel, directory=True) as fd:
                os.fchmod(fd, stat.S_IMODE(info.st_mode))
                os.utime(fd, ns=(info.st_atime_ns, info.st_mtime_ns))
                os.fsync(fd)
    return copied


def verify(source, output, entries):
    result, size = inventory(output)
    require(entries.keys() == result.keys(), "different cache tree")
    aliases = hard_links(entries)
    require(aliases == hard_links(result), "different hard link groups")
    compressed = logical = compressed_bytes = count = 0
    for rel, before in entries.items():
        after = result[rel]
        require((before.st_mode, before.st_mtime_ns) == (after.st_mode, after.st_mtime_ns),
                "mode or modification time changed")
        if stat.S_ISDIR(before.st_mode) or rel in aliases:
            continue
        require(before.st_size == after.st_size and not os.path.samestat(before, after),
                "different file size or shared input inode")
        count += 1
        logical += before.st_size
        if after.st_flags & COMPRESSED:
            compressed += 1
            compressed_bytes += after.st_size
        with opened(source / rel, expected=before) as a, opened(output / rel, expected=after) as b:
            todo = before.st_size
            while todo:
                data = os.read(a, min(CHUNK, todo))
                require(data and os.read(b, len(data)) == data, "cache bytes changed")
                todo -= len(data)
            require(not os.read(a, 1) and not os.read(b, 1), "cache file grew")
    for root, expected in ((source, entries), (output, result)):
        current, _ = inventory(root)
        require(current.keys() == expected.keys() and all(stamp(current[k]) == stamp(v) for k, v in expected.items()),
                "cache changed during verification")
    return dict(logical_bytes=logical, packed_bytes=size, files=count, hard_link_aliases=len(aliases),
                compressed_files=compressed, compressed_logical_bytes=compressed_bytes)


def discard_temporary(folder, names, identity):
    # Only unlink the numeric files created by this invocation. No recursive
    # cleanup. On any unexpected entry, keep the private folder for diagnosis.
    with opened(folder, directory=True) as fd:
        require(os.path.samestat(os.fstat(fd), identity) and set(os.listdir(fd)) == set(names.values()),
                "temporary folder changed")
        for name in names.values():
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            safe_entry(info, identity.st_dev)
            require(stat.S_ISREG(info.st_mode), "unexpected temporary entry")
            os.unlink(name, dir_fd=fd)
    require(os.path.samestat(folder.lstat(), identity), "temporary folder replaced")
    folder.rmdir()


def pack(source, dest):
    """Produce one new verified cache. Only use trusted, idle, disposable cache data."""
    require(sys.platform == "darwin", "requires APFS on macOS")
    source, dest = Path(source), Path(dest)
    require(source.is_absolute() and dest.is_absolute() and source.resolve(strict=True) == source
            and dest.parent.resolve(strict=True) == dest.parent and dest.name not in ("", ".", "..")
            and not os.path.lexists(dest) and source not in dest.parents, "select a separate new destination")
    start = time.perf_counter()
    cpu = resource.getrusage(resource.RUSAGE_SELF)
    entries, original = inventory(source)
    require(any(stat.S_ISREG(i.st_mode) for i in entries.values()), "empty cache")
    parent = dest.parent.lstat()
    safe_entry(parent, entries[Path(".")].st_dev)
    # On case-insensitive APFS two paths can name the same input directory
    # despite differing as strings. Do not even stage within that tree.
    require(stat.S_ISDIR(parent.st_mode) and not parent.st_mode & 0o022
            and all(not os.path.samestat(parent, s) for s in entries.values() if stat.S_ISDIR(s.st_mode)),
            "select a separate, owner-controlled destination directory")
    # Ditto can allocate each eligible clone separately, including files which
    # remain uncompressed. Source allocation may count shared data only once.
    aliases = hard_links(entries)
    temporary_bytes = sum(((s.st_size + 4095) // 4096) * 4096 for name, s in entries.items()
                          if name not in aliases and stat.S_ISREG(s.st_mode) and candidate(s))
    require(shutil.disk_usage(dest.parent).free >= max(original, temporary_bytes) + (2 << 30),
            "insufficient room for temporary copy")
    with opened(dest.parent, directory=True) as parent_fd:
        scratch = Path(tempfile.mkdtemp(prefix=".smartdisk-cache-", dir=dest.parent))
        pin = scratch.lstat()
        require(os.path.samestat(parent, dest.parent.lstat()) and pin.st_mode & 0o077 == 0,
                "unexpected temporary folder")
        raw, processed, output = scratch / "source", scratch / "encoded", scratch / "result"
        raw.mkdir(mode=0o700)
        raw_id = raw.lstat()
        mapping = snapshot(source, entries, raw)
        child = compress(raw, processed) if mapping else None
        processed_id = processed.lstat() if mapping else None
        copied = assemble(source, entries, mapping, processed, output)
        if mapping:
            discard_temporary(processed, mapping, processed_id)
        discard_temporary(raw, mapping, raw_id)
        ready = time.perf_counter()
        ready_output = output.lstat()
        metrics = verify(source, output, entries)
        require(os.path.samestat(parent, dest.parent.lstat()) and os.path.samestat(pin, scratch.lstat()),
                "destination changed before publication")
        with opened(scratch, directory=True) as temporary:
            require(os.path.samestat(pin, os.fstat(temporary)), "staging folder replaced")
            require(stamp(output.lstat()) == stamp(ready_output), "verified output changed")
            checked(_rename(temporary, b"result", parent_fd, os.fsencode(dest.name), RENAME_EXCL))
        os.fsync(parent_fd)
        require(os.path.samestat(parent, dest.parent.lstat()) and os.path.samestat(ready_output, dest.lstat()),
                "published folder changed")
        require(os.path.samestat(pin, scratch.lstat()), "staging folder changed during publication")
        scratch.rmdir()
    end = time.perf_counter()
    cost = resource.getrusage(resource.RUSAGE_SELF)
    return dict(verified=True, source_bytes=original, **metrics, cloned_files=metrics["files"] - copied,
                wall_ms=(end - start) * 1000, copy_wall_ms=(ready - start) * 1000, verify_wall_ms=(end - ready) * 1000,
                user_ms=1000 * (cost.ru_utime - cpu.ru_utime + (child.ru_utime if child else 0)),
                system_ms=1000 * (cost.ru_stime - cpu.ru_stime + (child.ru_stime if child else 0)),
                child_peak_rss_bytes=child.ru_maxrss if child else 0)
