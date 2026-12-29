#!/usr/bin/env python3
"""Replay a local troublesome codec block under mounted APFS and both engines."""
import argparse
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "data"))
from test_mounted import Tool, remove_verified_scratch, require

BLOCK = 128 * 1024
PAGE = 4096


def fixture(source, offset):
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and 0 <= offset <= info.st_size - BLOCK, "invalid source range")
        block = os.pread(fd, BLOCK, offset)
        require(len(block) == BLOCK, "incomplete source block")
    finally:
        os.close(fd)
    # Walk all 32 page alignments. The virtual disk, partition and file
    # extents need not start on a codec boundary. Include several repetitions.
    return bytearray((block + bytes(PAGE)) * (4 * BLOCK // PAGE))


def replay(root, tools, first, shared, original, expect_fallback):
    store = root / (first + "-" + shared)
    file = store / "Volume" / "replay.bin"
    expected = original.copy()
    rows = []
    for step, engine in enumerate([first, "rust" if first == "blood" else "blood", first]):
        tool = tools[engine]

        def command(action, *args):
            online = action in ("mount", "checkpoint")
            data = tool.check(action, store, "builds", online, *args)
            require(data["engine"] == engine and data["block_bytes"] == BLOCK and data["codec"] == "lzmesh"
                    and data["shared_blocks"] == (shared == "on") and not data.get("storage_error")
                    and not data["cleanup_pending"] and not data["verification_required"], "unexpected state")
            if online:
                require(data["metrics"]["errors"] == 0, "storage error")
            return data

        if step == 0:
            command("create", "builds", "2", "--codec", "lzmesh", "--block-kib", "128", "--dedup", shared)
        else:
            command("verify")
        command("mount")
        try:
            if step > 0:
                require(file.read_bytes() == expected, "payload changed after handoff")
            if step == 0:
                with file.open("xb") as out:
                    require(out.write(expected) == len(expected), "short write")
                    out.flush()
                    os.fsync(out.fileno())
            elif step == 1:
                with file.open("r+b") as out:
                    for index in range(0, len(expected), BLOCK + PAGE):
                        at = index + BLOCK // 2
                        expected[at] ^= 1
                        out.seek(at)
                        require(out.write(expected[at:at+1]) == 1, "short partial write")
                    out.flush()
                    os.fsync(out.fileno())
            status = command("checkpoint")
            fallbacks = status["metrics"]["encoding_fallbacks"]
            if step == 0 and expect_fallback:
                require(fallbacks > 0, "no codec candidate was rejected in the first pass")
            require(file.read_bytes() == expected, "payload changed before eject")
            rows.append(dict(engine=engine, engine_build=status["engine_build"], fallbacks=fallbacks))
        finally:
            command("eject")
    command("verify")
    return dict(shared=shared == "on", bytes=len(expected), partial_writes=len(expected) // (BLOCK + PAGE),
                sessions=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("rust", "blood", "scratch", "input"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--expect-fallback", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    source = fixture(args.input, args.offset)
    root = Path(tempfile.mkdtemp(dir=args.scratch.resolve(strict=True), prefix="smartdisk-replay-"))
    info = root.stat()
    try:
        tools = {k: Tool(getattr(args, k).resolve(strict=True), root) for k in ("rust", "blood")}
        reports = [replay(root, tools, engine, shared, source, args.expect_fallback)
                   for engine in tools for shared in ("on", "off")]
        remove_verified_scratch(root, (info.st_dev, info.st_ino))
    except BaseException:
        print("Preserved the private replay at", root, file=sys.stderr)
        raise
    print(json.dumps(dict(verified=True, expected_fallback=args.expect_fallback, cases=reports)))


if __name__ == "__main__":
    main()
