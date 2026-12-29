#!/usr/bin/env python3
"""Seeded macOS file-lifecycle differential test. Use only generated, private trees."""
import argparse
import ctypes as ct
import hashlib
import json
import mmap
import os
import platform
import plistlib
import random
import stat
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "data"))
from test_mounted import EXTENSIONS, Tool, remove_verified_scratch, require
sys.path.pop(0)


def native(symbol, returns, *arguments):
    fn = getattr(ct.CDLL(None, use_errno=True), symbol)
    fn.argtypes = arguments
    fn.restype = returns
    return fn


# Python on macOS omits the Linux os.*xattr functions. Darwin's signatures
# include an additional position parameter and different flag values.
if sys.platform == "darwin":
    string, ptr, size, uint, integer = ct.c_char_p, ct.c_void_p, ct.c_size_t, ct.c_uint32, ct.c_int
    get_attr = native("getxattr", ct.c_ssize_t, string, string, ptr, size, uint, integer)
    set_attr = native("setxattr", integer, string, string, ptr, size, uint, integer)
    remove_attr = native("removexattr", integer, string, string, integer)
    list_attrs = native("listxattr", ct.c_ssize_t, string, ptr, size, integer)
    clone = native("clonefile", integer, string, string, uint)

NOFOLLOW = 1  # Both CLONE_NOFOLLOW and XATTR_NOFOLLOW in the Darwin SDK.
KEY = b"com.itzikiusa.smartdisk.integrity"


def checked(code):
    if code < 0:
        number = ct.get_errno()
        raise OSError(number, os.strerror(number))
    return code


def read_buffer(fn, before, after):
    length = checked(fn(*before, None, 0, *after))
    buffer = ct.create_string_buffer(length)
    require(checked(fn(*before, buffer, length, *after)) == length, "Extended attribute changed")
    return buffer.raw


def attributes(path):
    raw = os.fsencode(path)
    names = read_buffer(list_attrs, (raw,), (NOFOLLOW,))
    return {os.fsdecode(key): hashlib.sha256(read_buffer(get_attr, (raw, key), (0, NOFOLLOW))).hexdigest()
            for key in names.split(b"\0") if key}


def fields(path):
    info = path.lstat()
    result = {"mode": stat.S_IMODE(info.st_mode), "attributes": attributes(path)}
    if stat.S_ISREG(info.st_mode):
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(256 * 1024), b""):
                digest.update(chunk)
            require(handle.tell() == info.st_size, "File length changed while reading")
        result.update(kind="file", sha256=digest.hexdigest(), bytes=info.st_size, links=info.st_nlink)
        if path.name == "clock.txt":
            result["mtime_ns"] = info.st_mtime_ns
    elif stat.S_ISDIR(info.st_mode):
        result.update(kind="directory")
    elif stat.S_ISLNK(info.st_mode):
        result.update(kind="symlink", target=os.readlink(path))
    else:
        raise RuntimeError(f"Unexpected node {path.name}")
    return result


def snapshot(root):
    """Do not follow links. Inode numbers differ, so compare groups of linked names."""
    require(stat.S_ISDIR(root.lstat().st_mode), "Fixture root changed")
    records = {}
    groups = {}
    pending = [root]
    while pending:
        path = pending.pop()
        name = str(path.relative_to(root))
        row = records[name] = fields(path)
        if row["kind"] == "directory":
            pending.extend(path.iterdir())
        elif row["kind"] == "file" and row["links"] > 1:
            info = path.lstat()
            groups.setdefault((info.st_dev, info.st_ino), []).append(name)
    for names in groups.values():
        linked = sorted(names)
        for name in linked:
            require(records[name]["links"] == len(linked), f"Unexpected link count at {name}")
            records[name]["aliases"] = linked
    return records


def compare(expected, actual):
    if expected == actual:
        return
    for name in sorted(expected.keys() | actual.keys()):
        a, b = expected.get(name), actual.get(name)
        if a is None or b is None:
            raise ValueError(f"{name!r} is {'unexpected' if a is None else 'missing'}")
        if a != b:
            keys = sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))
            raise ValueError(f"{name!r} differs in {keys}. Expected {a!r}, found {b!r}")


def digest(records):
    return hashlib.sha256(json.dumps(records, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# Fixed total slot count bounds the amount of data re-read by full checks.
FOLDERS = ("src", "target/debug/deps", "logs and databases", "資料/תיקייה/🧪",
           ".hidden/worktree", "deep/" + "nested/" * 10 + "leaf")
FILENAMES = ("main.rs", "lib-first.rlib", "index.sqlite", "café.txt", "a #1 ('b').log",
             "cafe\u0301.swift", "a" * 196 + ".dat")
SLOTS = [Path(folder, str(i) + "-" + FILENAMES[i % len(FILENAMES)])
         for i, folder in enumerate(FOLDERS * 6)]
BOUNDARIES = (512, 4096, 8192, 16384, 32768, 65536, 131072, 262144)
SIZES = (0, 1, 2) + tuple(n + delta for n in BOUNDARIES for delta in (-1, 0, 1))
CASES = (
    "atomic_save", "empty", "append", "pwrite", "overlap", "cross_boundary",
    "truncate", "extend", "truncate_regrow", "sparse", "duplicate", "clone_mutate",
    "rename_over_open", "unlink_open", "hardlink_edit", "symlink", "dangling",
    "mmap_shared", "mmap_private", "attributes", "permission", "timestamp",
    "directory_rename", "read_ranges", "zero_length_write", "replace_contents",
)


@dataclass(frozen=True)
class Operation:
    number: int
    kind: str
    seed: int


def plan(seed, count):
    """Shuffle a complete deck before repeating so rare cases cannot disappear."""
    rng = random.Random(seed)
    deck = list(CASES)
    for i in range(count):
        if i % len(deck) == 0:
            rng.shuffle(deck)
        yield Operation(i + 1, deck[i % len(deck)], rng.getrandbits(64))


def payload(rng, length):
    mode = rng.randrange(4)
    if mode == 0:
        return bytes(length)
    if mode == 1:
        return rng.randbytes(length)
    pattern = b"func status() -> Int { return 204 }\n" if mode == 2 else rng.randbytes(257)
    return (pattern * (length // len(pattern) + 1))[:length]


def prepare(root, seed):
    root.mkdir(mode=0o700)
    rng = random.Random(seed)
    for i, relative in enumerate(SLOTS):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload(rng, SIZES[i % len(SIZES)]))
    (root / "links").mkdir()
    (root / "left" / "inner").mkdir(parents=True)
    (root / "left" / "inner" / "nested.json").write_bytes(rng.randbytes(911))
    clock = root / "clock.txt"
    clock.write_bytes(b"preserve the timestamp")
    os.utime(clock, ns=(1700000000000000000,) * 2)


def patch_at(path, offset, blob):
    with path.open("r+b", buffering=0) as handle:
        require(os.pwrite(handle.fileno(), blob, offset) == len(blob), "Short positional write")
        os.fsync(handle.fileno())
        require(os.pread(handle.fileno(), len(blob), offset) == blob, "Positional write readback failed")


def replace(path, stage, blob):
    with stage.open("xb") as out:
        out.write(blob)
        out.flush()
        os.fsync(out.fileno())
    os.replace(stage, path)


def apply(root, op):
    rng = random.Random(op.seed)
    src, dst = [root / name for name in rng.sample(SLOTS, 2)]
    require(all(stat.S_ISREG(p.lstat().st_mode) and p.resolve().is_relative_to(root) for p in (src, dst)),
            "An input slot is no longer a regular fixture file")
    touched = [src, dst]
    original = src.read_bytes()
    stage = root / ".new"
    generation = (op.number - 1) // len(CASES)
    boundary = BOUNDARIES[generation % len(BOUNDARIES)]
    length = rng.choice(SIZES)
    offset = rng.choice([0, 1, rng.randrange(262144), len(original), max(0, len(original) - 1)])
    block = payload(rng, rng.choice([1, 7, 511, 4097, 8191, 32769]))
    kind = op.kind
    if kind == "atomic_save":
        replace(src, stage, payload(rng, length))
    elif kind == "empty":
        src.write_bytes(b"")
    elif kind == "replace_contents":
        src.write_bytes(payload(rng, length))
    elif kind == "append":
        with src.open("ab") as out:
            out.write(block)
            out.flush()
            os.fsync(out.fileno())
        require(src.read_bytes() == original + block, "Append changed the prefix")
    elif kind == "pwrite":
        patch_at(src, offset, block)
    elif kind == "overlap":
        patch_at(src, offset, rng.randbytes(4097))
        patch_at(src, offset + 1023, rng.randbytes(8193))
    elif kind == "cross_boundary":
        patch_at(src, boundary - 3, rng.randbytes(17))
    elif kind == "zero_length_write":
        patch_at(src, len(original) + boundary, b"")
        require(src.read_bytes() == original, "Empty write changed file")
    elif kind == "truncate":
        end = rng.randrange(len(original) + 1)
        os.truncate(src, end)
        require(src.read_bytes() == original[:end], "Truncation changed the retained prefix")
    elif kind == "extend":
        os.truncate(src, len(original) + boundary)
        require(src.read_bytes() == original + bytes(boundary), "Extension was not zero-filled")
    elif kind == "truncate_regrow":
        keep = len(original) // 3
        os.truncate(src, keep)
        os.truncate(src, len(original))
        require(src.read_bytes() == original[:keep] + bytes(len(original) - keep), "Stale tail reappeared")
    elif kind == "sparse":
        src.write_bytes(b"start")
        gap = 1024 * 1024 + boundary - 1
        patch_at(src, 5 + gap, b"end")
        require(src.read_bytes() == b"start" + bytes(gap) + b"end", "Sparse gap changed")
    elif kind == "duplicate":
        replace(dst, stage, original)
        require(dst.read_bytes() == original and not dst.samefile(src), "Independent duplicate failed")
    elif kind == "clone_mutate":
        checked(clone(os.fsencode(src), os.fsencode(stage), NOFOLLOW))
        os.replace(stage, dst)
        require(dst.read_bytes() == original and not dst.samefile(src), "APFS clone failed")
        patch_at(dst, 0, bytes([(original[0] if original else 0) ^ 255]))
        require(src.read_bytes() == original and dst.read_bytes() != original, "Clone mutation leaked")
    elif kind == "rename_over_open":
        old = dst.read_bytes()
        with dst.open("rb") as held:
            os.replace(src, dst)
            require(not src.exists() and dst.read_bytes() == original, "Rename changed data")
            with src.open("xb") as out:
                out.write(block)
            require(held.read() == old, "Rename invalidated the old handle")
    elif kind == "unlink_open":
        with src.open("r+b", buffering=0) as held:
            src.unlink()
            with src.open("xb") as out:
                out.write(block)
            require(held.read() == original, "Unlink changed the open descriptor")
            held.write(b"only old handle")
            os.fsync(held.fileno())
            require(src.read_bytes() == block, "Old file descriptor modified its replacement")
    elif kind in ("hardlink_edit", "symlink", "dangling"):
        alias = root / "links" / (kind + str(rng.randrange(4)))
        alias.unlink(missing_ok=True)
        if kind == "hardlink_edit":
            os.link(src, alias)
            patch_at(alias, offset, block)
            require(alias.samefile(src) and src.read_bytes() == alias.read_bytes(), "Hard link diverged")
        else:
            target = "absent" if kind == "dangling" else os.path.relpath(src, alias.parent)
            alias.symlink_to(target)
            require(os.readlink(alias) == target, "Symbolic link target mismatch")
            if kind == "symlink":
                require(alias.read_bytes() == original, "Symbolic link read failed")
            else:
                require(not alias.exists(), "Dangling link unexpectedly resolved")
        touched.append(alias)
    elif kind in ("mmap_shared", "mmap_private"):
        position = boundary - 1
        size = max(len(original), position + len(block))
        os.truncate(src, size)
        expected = bytearray(original.ljust(size, b"\0"))
        shared = kind == "mmap_shared"
        with src.open("r+b") as handle:
            access = mmap.ACCESS_WRITE if shared else mmap.ACCESS_COPY
            with mmap.mmap(handle.fileno(), 0, access=access) as pages:
                pages[position:position + len(block)] = block
                if shared:
                    pages.flush()
                    expected[position:position + len(block)] = block
            os.fsync(handle.fileno())
        require(src.read_bytes() == expected, "Unexpected mapped write visibility")
    elif kind == "attributes":
        key = KEY + str(generation % 3).encode()
        value = rng.randbytes(rng.choice([1, 64, 1024, 4097]))
        checked(set_attr(os.fsencode(src), key, value, len(value), 0, NOFOLLOW))
        require(read_buffer(get_attr, (os.fsencode(src), key), (0, NOFOLLOW)) == value, "xattr mismatch")
        if generation % 4 == 3:
            checked(remove_attr(os.fsencode(src), key, NOFOLLOW))
            require(os.fsdecode(key) not in attributes(src), "Removed xattr persisted")
    elif kind == "permission":
        src.chmod(rng.choice([0o600, 0o640, 0o700, 0o750]))
    elif kind == "timestamp":
        clock = root / "clock.txt"
        when = 1700000000000000000 + rng.randrange(10**15)
        os.utime(clock, ns=(when, when), follow_symlinks=False)
        require(clock.stat().st_mtime_ns == when, "Timestamp lost precision")
        touched.append(clock)
    elif kind == "directory_rename":
        old, new = (root / "left", root / "right") if generation % 2 == 0 else (root / "right", root / "left")
        inside = Path("inner/nested.json")
        with (old / inside).open("rb") as held:
            old.rename(new)
            require(not old.exists() and held.read() == (new / inside).read_bytes(), "Directory move failed")
        touched.append(new / inside)
    elif kind == "read_ranges":
        with src.open("rb", buffering=0) as handle:
            for start in [offset, boundary - 1, len(original), len(original) + 1]:
                require(os.pread(handle.fileno(), length, start) == original[start:start + length],
                        "Range read differed from sequential read")
    else:
        raise ValueError(f"Unknown case {kind}")
    return {str(p.relative_to(root)): fields(p) for p in touched}


def require_local_apfs(root):
    # A second mounted image, RAM disk or network filesystem cannot serve as
    # the physical APFS control in this comparison.
    device = subprocess.check_output(["/bin/df", "-P", root], text=True).splitlines()[1].split()[0]
    require(device.startswith("/dev/disk"), "Scratch parent must be on a physical APFS device")
    info = plistlib.loads(subprocess.check_output(["/usr/sbin/diskutil", "info", "-plist", device]))
    protocol = str(info.get("BusProtocol", "")).lower()
    require(info.get("FilesystemType") == "apfs" and not info.get("DiskImage") and
            not any(kind in protocol for kind in ("image", "virtual", "ram disk")),
            "Choose a physical APFS scratch parent")


def checkpoint(reference, mounted, report, step, reason):
    expected = snapshot(reference)
    actual = snapshot(mounted)
    compare(expected, actual)
    signature = digest(expected)
    report["checks"].append({
        "step": step, "reason": reason, "entries": len(expected), "sha256": signature,
        "paths_hashed": sum(1 for row in actual.values() if row["kind"] == "file"),
        "bytes_hashed": sum(row.get("bytes", 0) for row in actual.values()),
    })
    return signature


def lifecycle(tool, args, report, trace):
    profile = report["profile"]
    store = tool.root / profile
    mounted = store / "Volume" / "fixture"
    reference = tool.root / f"reference-{profile}"

    def command(action, online, *extra):
        report["phase"] = action
        return tool.check(action, store, profile, online, *extra)

    prepare(reference, args.seed)
    config = command("create", False, profile, "2")
    report.update(block_bytes=config["block_bytes"], codec=config["codec"],
                  shared_blocks=config["shared_blocks"])
    command("mount", True)
    report["phase"] = "initial fixture"
    prepare(mounted, args.seed)
    checkpoint(reference, mounted, report, 0, "initial")
    report["phase"] = "busy checks"
    for name in ("mount", "verify", "compact"):
        tool.invoke(name, store, reject=True)
        report["busy_rejections"] += 1
    with (mounted / "clock.txt").open("rb") as held:
        tool.invoke("eject", store, reject=True)
        require(held.read() == (reference / "clock.txt").read_bytes(), "Busy eject changed the open file")
        report["busy_rejections"] += 1
    command("status", True)
    checkpoint(reference, mounted, report, 0, "busy refusal")

    cycles = min(args.cycles, args.operations)
    boundaries = {i * args.operations // cycles for i in range(1, cycles + 1)}
    for op in plan(args.seed, args.operations):
        report["current"] = asdict(op)
        trace.write(json.dumps({"profile": profile, **asdict(op)}) + "\n")
        report["phase"] = "native control"
        expected = apply(reference, op)
        report["phase"] = "mounted operation"
        compare(expected, apply(mounted, op))
        report["cases"][op.kind] += 1
        report["completed"] += 1
        if op.number in boundaries:
            report["phase"] = "pre-eject comparison"
            signature = checkpoint(reference, mounted, report, op.number, "before eject")
            # Exercise both a plain eject and the explicit write barrier.
            if report["remounts"] % 2:
                command("checkpoint", True)
            command("eject", False)
            command("verify", False)
            if report["remounts"] == 1:
                command("compact", False)
                command("verify", False)
                report["compactions"] += 1
            command("mount", True)
            report["phase"] = "post-remount comparison"
            require(checkpoint(reference, mounted, report, op.number, "after remount") == signature,
                    "Reference tree changed across the remount")
            report["remounts"] += 1
            print(f"{profile} verified step {op.number} after remount {report['remounts']}",
                  file=sys.stderr, flush=True)
        elif op.number % args.check_every == 0:
            report["phase"] = "periodic comparison"
            checkpoint(reference, mounted, report, op.number, "periodic")
    command("eject", False)
    command("verify", False)
    command("status", False)
    report.pop("current")
    report.update(phase="complete", verified=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", required=True, type=Path)
    parser.add_argument("--scratch", required=True, type=Path, help="Existing native APFS parent")
    parser.add_argument("--seed", type=int, default=1729)
    parser.add_argument("--operations", type=int, default=2048, help="Actions per profile")
    parser.add_argument("--check-every", type=int, default=64)
    parser.add_argument("--cycles", type=int, default=3, help="Verified remounts per profile")
    parser.add_argument("--profiles", nargs="+", choices=EXTENSIONS, default=EXTENSIONS)
    args = parser.parse_args()
    if sys.platform != "darwin" or not args.tool.is_file() or not os.access(args.tool, os.X_OK):
        parser.error("Requires macOS and an executable smartdisk-volume")
    if not args.scratch.is_dir() or len(set(args.profiles)) != len(args.profiles):
        parser.error("Select an existing scratch parent and distinct profiles")
    if min(args.cycles, args.operations, args.check_every) < 1:
        parser.error("Operations, cycles and check interval must all be positive")
    require_local_apfs(args.scratch.resolve())
    # Never bind a cleanup handler to a potentially mounted tree.
    root = Path(tempfile.mkdtemp(dir=args.scratch.resolve(), prefix="smartdisk-integrity-"))
    print(f"Temporary lifecycle test root {root}", file=sys.stderr, flush=True)
    info = root.lstat()
    tool = Tool(args.tool.resolve(), root)
    result = {
        "seed": args.seed, "operations_per_profile": args.operations, "check_every": args.check_every,
        "cycles": min(args.cycles, args.operations), "python": platform.python_version(),
        "system": platform.mac_ver()[0], "profiles": [], "verified": False,
    }
    try:
        with (root / "operations.jsonl").open("x", encoding="utf-8", buffering=1) as trace:
            for profile in args.profiles:
                report = {"profile": profile, "checks": [], "cases": Counter(), "completed": 0,
                          "remounts": 0, "busy_rejections": 0, "compactions": 0, "verified": False}
                result["profiles"].append(report)
                lifecycle(tool, args, report, trace)
        remove_verified_scratch(root, (info.st_dev, info.st_ino))
        result["verified"] = True
    except (Exception, KeyboardInterrupt) as exc:
        result.update(error=f"{type(exc).__name__}: {exc}", preserved_root=str(root))
    result["completed"] = sum(p["completed"] for p in result["profiles"])
    result["tree_comparisons"] = sum(len(p["checks"]) for p in result["profiles"])
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
