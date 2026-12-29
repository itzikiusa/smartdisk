#!/usr/bin/env python3
"""Check ordinary APFS access to a packed copy, including a one-byte edit."""
import argparse
import hashlib
import json
import mmap
import os
from pathlib import Path
import platform
import sys
import tempfile
import time

sys.dont_write_bytecode = True
from native_pack import COMPRESSED, opened, pack, require, safe_entry
from run import remove_verified_scratch


def snapshot(handle):
    stat = os.fstat(handle)
    return dict(allocated_bytes=stat.st_blocks * 512, logical_bytes=stat.st_size,
                compressed=bool(stat.st_flags & COMPRESSED))


def exercise(root, path):
    raw = root / "original"
    raw.mkdir()
    work = root / "cache"
    info = path.lstat()
    safe_entry(info, info.st_dev)
    require(4096 <= info.st_size <= 32 << 20, "choose a file from 4 KiB to 32 MiB")
    with opened(path, expected=info) as fd, (raw / "library").open("xb") as out:
        original = bytearray()
        while len(original) < info.st_size:
            data = os.read(fd, info.st_size - len(original))
            require(data, "short read")
            out.write(data)
            original.extend(data)
        require(not os.read(fd, 1), "file changed")
    result = pack(raw, work)
    require(result["compressed_files"] == 1, "choose a file compressible through ditto")
    copy = work / "library"
    states = {}
    with opened(copy) as reader:
        states["opened"] = snapshot(reader)
        with mmap.mmap(reader, 0, access=mmap.ACCESS_READ) as mapped:
            states["mapped"] = snapshot(reader)
            require(mapped[:] == original, "mapped read differs")
            states["read"] = snapshot(reader)
    offset = len(original) // 2 + 7
    expected = bytearray(original)
    expected[offset] ^= 0x5a
    start = time.perf_counter()
    with copy.open("r+b", buffering=0) as writer:
        handle = writer.fileno()
        states["writable"] = snapshot(handle)
        require(os.pwrite(handle, expected[offset:offset + 1], offset) == 1, "short write")
        os.fsync(handle)
        states["edited"] = snapshot(handle)
    elapsed = time.perf_counter() - start
    with opened(copy) as reader:
        states["reopened"] = snapshot(reader)
        require(os.read(reader, len(expected)) == expected and not os.read(reader, 1), "edit changed other data")
    require((raw / "library").read_bytes() == original, "edit affected original")
    with opened(path, expected=info) as fd:
        require(os.read(fd, len(original)) == original and not os.read(fd, 1), "source changed")
    return dict(verified=True, schema=1, source_sha256=hashlib.sha256(original).hexdigest(),
                os=platform.mac_ver()[0], machine=platform.machine(), states=states, edit_bytes=1,
                checked_bytes=len(original), edit_ms=elapsed * 1000)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, required=True)
    parser.add_argument("--scratch", type=lambda s: Path(s).resolve(strict=True), required=True)
    args = parser.parse_args()
    os.umask(0o077)
    root = Path(tempfile.mkdtemp(dir=args.scratch, prefix="smartdisk-apfs-edit-"))
    info = root.lstat()
    print("Private scratch", root, file=sys.stderr)
    result = exercise(root, args.file.absolute())
    remove_verified_scratch(root, (info.st_dev, info.st_ino))
    print(json.dumps(result, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
