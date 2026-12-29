#!/usr/bin/env python3
"""64-bit offsets, holes, truncation and regrowth on a mounted disposable volume."""
import argparse
import hashlib
import json
import mmap
import os
from pathlib import Path
import random
import sys
import tempfile

from files import Tool, remove_verified_scratch, require, require_local_apfs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "data"))
from test_mounted import check_offline, check_online

LENGTH = 180_000_000_000
GIB = 1 << 30
WINDOW = 1 << 17
POINTS = (0, 2 * GIB, 4 * GIB, 8 * GIB, 32 * GIB, 70_000_000_000, 128 * GIB, LENGTH)
STARTS = tuple(max(0, min(p - WINDOW // 2, LENGTH - WINDOW)) for p in POINTS)


def update(fd, windows, phase):
    rng = random.Random(9505 + phase)
    if phase == 0:
        # Establish the last byte before filling any windows.
        require(os.pwrite(fd, b"\0", LENGTH - 1) == 1, "missing final byte")
        require(os.fstat(fd).st_blocks * 512 < 8 * 1024 ** 2, "expected a sparse file")
        for i, start in enumerate(STARTS):
            contents = rng.randbytes(WINDOW) if i % 2 else bytes([i + 1]) * WINDOW
            require(os.pwrite(fd, contents, start) == WINDOW, "partial fixture write")
            windows[start][:] = contents
    elif phase == 1:
        for start in STARTS:
            alignment = start % mmap.ALLOCATIONGRANULARITY
            with mmap.mmap(fd, WINDOW + alignment, access=mmap.ACCESS_WRITE, offset=start - alignment) as region:
                for offset in (0, WINDOW // 2 - 31, WINDOW - 81):
                    new = rng.randbytes(81)
                    region[alignment + offset:alignment + offset + len(new)] = new
                    windows[start][offset:offset + len(new)] = new
                region.flush()
    elif phase == 2:
        # A cut inside a previously mapped block must discard its old tail.
        keep = 70_000_000_003
        os.ftruncate(fd, keep)
        require(os.pread(fd, WINDOW, keep) == b"", "data beyond truncation")
        os.ftruncate(fd, LENGTH)
        for start in STARTS:
            offset = min(max(0, keep - start), WINDOW)
            windows[start][offset:] = bytes(WINDOW - offset)
    else:
        raise ValueError("unknown mutation")
    os.fsync(fd)


def compare(fd, windows):
    require(os.fstat(fd).st_size == LENGTH, "logical file length changed")
    h = hashlib.sha256()
    count = 0
    for start in STARTS:
        actual = os.pread(fd, WINDOW, start)
        require(actual == windows[start], f"unexpected bytes near {start}")
        count += len(actual)
        h.update(actual)
        for hole in (start - WINDOW, start + WINDOW):
            if 0 <= hole <= LENGTH - WINDOW:
                require(os.pread(fd, WINDOW, hole) == bytes(WINDOW), "nonzero adjacent hole")
                count += WINDOW
    require(not os.pread(fd, 1, LENGTH), "unexpected byte beyond end")
    return dict(compared_bytes=count, windows_sha256=h.hexdigest())


def exercise(tool, root):
    store = root / "image"
    file = store / "Volume/large.bin"
    identity = {}

    def call(action, *args):
        data = tool.invoke(action, store, *args)
        live = action in ("mount", "checkpoint")
        require(data["mounted"] == live and data["id"] == "builds" and data["path"] == str(store)
                and data["mountpoint"] == str(file.parent) and data["capacity_bytes"] == 256 * GIB
                and not data.get("storage_error") and not data["verification_required"]
                and not data["cleanup_pending"], "unexpected large-file volume")
        for key in ("engine", "engine_build"):
            require(identity.setdefault(key, data[key]) == data[key], "engine changed")
        if live:
            check_online(store)
            require(data["metrics"]["errors"] == 0, "helper reported storage errors")
        else:
            check_offline(store)
        return data

    call("create", "builds", "256")
    windows = {k: bytearray(WINDOW) for k in STARTS}
    snapshots = []
    for phase in range(4):
        call("mount")
        try:
            flags = os.O_NOFOLLOW | (os.O_RDWR if phase < 3 else os.O_RDONLY)
            if phase == 0:
                flags |= os.O_CREAT | os.O_EXCL
            fd = os.open(file, flags, 0o600)
            try:
                if phase:
                    require(compare(fd, windows) == snapshots[-1]["check"], "windows changed on remount")
                if phase < 3:
                    update(fd, windows, phase)
                    checked = compare(fd, windows)
            finally:
                os.close(fd)
            info = call("checkpoint")
            require(info["physical_bytes"] < GIB, "unexpected growth of sparse backing")
            if phase < 3:
                snapshots.append(dict(check=checked, physical_bytes=info["physical_bytes"]))
        finally:
            call("eject")
        call("verify")
    return dict(**identity, verified=True, file_bytes=LENGTH, starts=STARTS, window_bytes=WINDOW,
                snapshots=snapshots, compared_bytes=sum(s["check"]["compared_bytes"] for s in snapshots) * 2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("scratch", "tool"):
        parser.add_argument("--" + name, type=lambda s: Path(s).resolve(strict=True), required=True)
    args = parser.parse_args()
    require(sys.platform == "darwin", "macOS required")
    require_local_apfs(args.scratch)
    os.umask(0o077)
    root = Path(tempfile.mkdtemp(prefix="smartdisk-large-", dir=args.scratch))
    original = root.stat()
    try:
        result = exercise(Tool(args.tool, root), root)
        remove_verified_scratch(root, (original.st_dev, original.st_ino))
        print(json.dumps(result))
    except BaseException:
        print("Retained large-file test", root, file=sys.stderr)
        raise
