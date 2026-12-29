"""Read-only source selection and an independent oracle for disposable copies."""

import hashlib
import os
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

CHUNK = 1024 * 1024
# Darwin sys/stat.h and sys/fcntl.h. Python 3.9 omits these flags.
DATALESS = getattr(stat, "SF_DATALESS", 0x40000000)
NO_SYMLINKS = 0x20000000 if sys.platform == "darwin" else os.O_NOFOLLOW


class InvalidCorpus(Exception):
    pass


def require(value, reason):
    if not value:
        raise InvalidCorpus(reason)


def elapsed(start, size):
    seconds = perf_counter() - start
    return dict(seconds=seconds, mib_per_s=size / CHUNK / seconds if seconds else None)


def signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def dataless(info):
    return bool(getattr(info, "st_flags", 0) & DATALESS)


@dataclass(frozen=True)
class Item:
    path: Path
    identity: tuple
    allocated: int

    @property
    def length(self):
        return self.identity[2]

    @contextmanager
    def open(self):
        # Check before opening to avoid hydrating a cloud placeholder. The descriptor
        # check also rejects a rename, FIFO substitution or edit since selection.
        info = self.path.lstat()
        require(not dataless(info) and signature(info) == self.identity, "source changed before reading")
        fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK | NO_SYMLINKS)
        with os.fdopen(fd, "rb") as handle:
            current = os.fstat(fd)
            require(stat.S_ISREG(current.st_mode) and not dataless(current)
                    and signature(current) == self.identity, "source changed during open")
            yield handle
            require(signature(os.fstat(fd)) == self.identity, "source changed while reading")


def select(source, limit=None):
    """Order by relative path bytes. Never split an input file to fill the limit."""
    root = source.lstat()
    require(stat.S_ISDIR(root.st_mode) and not dataless(root), "source must be a local directory")
    counts = dict(links=0, dataless=0, other_device=0, special=0, hardlink_duplicates=0, over_limit=0)
    candidates = []

    def fail(error):
        raise error

    for parent, directories, files, fd in os.fwalk(source, onerror=fail, follow_symlinks=False):
        require(os.fstat(fd).st_dev == root.st_dev, "source filesystem changed")
        children = []
        for name in directories + files:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                counts["links"] += 1
            elif info.st_dev != root.st_dev:
                counts["other_device"] += 1
            elif dataless(info):
                counts["dataless"] += 1
            elif stat.S_ISDIR(info.st_mode):
                children.append(name)
            elif stat.S_ISREG(info.st_mode):
                candidates.append(Item(Path(parent) / name, signature(info), info.st_blocks * 512))
            else:
                counts["special"] += 1
        directories[:] = children

    seen = set()
    chosen = []
    size = allocated = 0
    for item in sorted(candidates, key=lambda row: os.fsencode(row.path)):
        inode = item.identity[:2]
        if inode in seen:
            counts["hardlink_duplicates"] += 1
            continue
        seen.add(inode)
        if limit is not None and size + item.length > limit:
            counts["over_limit"] += 1
            continue
        chosen.append(item)
        size += item.length
        allocated += item.allocated
    require(size > 0, "no nonempty regular file fits the sample")
    return chosen, dict(files=len(chosen), logical_bytes=size, allocated_bytes=allocated, skipped=counts)


@contextmanager
def open_directory(path, device, *, dir_fd=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | NO_SYMLINKS, dir_fd=dir_fd)
    try:
        require(os.fstat(fd).st_dev == device, "copy folder is on an unexpected filesystem")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def new_file(folder, name):
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=folder)
    with os.fdopen(fd, "wb") as handle:
        yield handle


def transfer(source, destination, edit=False):
    """Write ordinary bytes only. The source and stored byte streams get separate checksums."""
    middle = source.length // 2
    digest = hashlib.sha256()
    edited = hashlib.sha256() if edit else None
    offset = 0
    with source.open() as original:
        while True:
            block = original.read(CHUNK)
            if not block:
                break
            digest.update(block)
            if edit:
                if offset <= middle < offset + len(block):
                    block = bytearray(block)
                    block[middle - offset] ^= 1
                edited.update(block)
            require(destination.write(block) == len(block), "short write")
            offset += len(block)
    require(offset == source.length, "source length changed")
    return digest.digest(), edited.digest() if edit else digest.digest()


class Corpus:
    """Use numeric file names so source names never enter the mounted volume."""

    def __init__(self, items):
        self.items = items
        self.logical = sum(item.length for item in items)
        self.reference = {}
        self.changed = {}
        self.folders = {}

    @contextmanager
    def directory(self, parent, device, number, create=False):
        name = f"set-{number}"
        with open_directory(parent, device) as root:
            if create:
                os.mkdir(name, mode=0o700, dir_fd=root)
            with open_directory(name, device, dir_fd=root) as fd:
                inode = os.fstat(fd).st_ino
                if create:
                    self.folders[number] = inode
                require(self.folders[number] == inode, "copy directory was replaced")
                yield fd

    def write(self, parent, device, number):
        start = perf_counter()
        with self.directory(parent, device, number, create=True) as folder:
            for index, item in enumerate(self.items):
                with new_file(folder, str(index)) as out:
                    info = os.fstat(out.fileno())
                    require((info.st_dev, info.st_ino) != item.identity[:2], "source and copy are the same file")
                    digest, _ = transfer(item, out)
                if number == 0:
                    self.reference[index] = digest
                else:
                    require(digest == self.reference[index], "source digest changed")
        return elapsed(start, self.logical)

    def verify(self, parent, device, number):
        start = perf_counter()
        allocated = 0
        with self.directory(parent, device, number) as folder:
            require(len(os.listdir(folder)) == len(self.items), "unexpected file count")
            for index, item in enumerate(self.items):
                fd = os.open(str(index), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=folder)
                with os.fdopen(fd, "rb") as handle:
                    info = os.fstat(fd)
                    require(stat.S_ISREG(info.st_mode) and info.st_dev == device and info.st_nlink == 1
                            and info.st_size == item.length, "unexpected copied file metadata")
                    digest = hashlib.sha256()
                    if number == 0:
                        # Independently compare the native reference with the original,
                        # rather than relying on the code path that wrote it.
                        with item.open() as src:
                            for chunk in iter(lambda: handle.read(CHUNK), b""):
                                require(src.read(len(chunk)) == chunk, "native reference byte mismatch")
                                digest.update(chunk)
                            require(not src.read(1), "truncated native reference")
                    else:
                        for chunk in iter(lambda: handle.read(CHUNK), b""):
                            digest.update(chunk)
                    expected = self.changed.get((number, index), self.reference[index])
                    require(digest.digest() == expected, "copied file digest mismatch")
                    allocated += info.st_blocks * 512
        return dict(files=len(self.items), logical_bytes=self.logical, allocated_bytes=allocated,
                    **elapsed(start, self.logical))

    def replace_subset(self, parent, device, number):
        require(number > 1, "replacement requires a surviving duplicate")
        total = 0
        selected = [i for i, item in enumerate(self.items) if item.length > 0][::20]
        with self.directory(parent, device, number) as folder:
            for index in selected:
                item = self.items[index]
                with new_file(folder, "replacement") as out:
                    before, after = transfer(item, out, edit=True)
                require(before == self.reference[index] and after != before, "edit oracle failure")
                os.replace("replacement", str(index), src_dir_fd=folder, dst_dir_fd=folder)
                self.changed[number, index] = after
                total += item.length
        return dict(files_replaced=len(selected), bytes_rewritten=total)

    def remove(self, parent, device, number):
        # Remove only the exact private set and numbered files that we created.
        require(number in (0, 1), "unexpected deletion target")
        with self.directory(parent, device, number) as folder:
            require(len(os.listdir(folder)) == len(self.items), "unexpected deletion set")
            for index in range(len(self.items)):
                info = os.stat(str(index), dir_fd=folder, follow_symlinks=False)
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_dev == device,
                        "refusing to remove an unexpected entry")
                os.unlink(str(index), dir_fd=folder)
        with open_directory(parent, device) as root:
            name = f"set-{number}"
            info = os.stat(name, dir_fd=root, follow_symlinks=False)
            require(info.st_ino == self.folders[number] and info.st_dev == device, "copy directory was replaced")
            os.rmdir(name, dir_fd=root)
        del self.folders[number]
