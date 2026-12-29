#!/usr/bin/env python3
"""Prove that a verified export is readable by macOS with no SmartDisk service."""
import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

sys.dont_write_bytecode = True
from files import Tool, compare, snapshot, remove_verified_scratch, require
from test_mounted import write_files, verify_files, check_offline, EXTENSIONS


def exercise(tool, extension):
    store = tool.root / extension
    mount = store / "Volume"
    output = tool.root / (extension + " recovery.raw")
    target = tool.root / (extension + " unpacked")
    helper = tool.check("create", store, extension, False, extension, "2")
    tool.check("mount", store, extension, True)
    try:
        data, fingerprint = write_files(mount / "proof")
        verify_files(mount / "proof", data, fingerprint)
        gap = mount / "proof" / "large tail"
        with gap.open("xb") as handle:
            handle.seek(16 * 1024 * 1024 + 1)
            handle.write(b"last bytes")
        records = snapshot(mount / "proof")
        tool.invoke("export", store, output, reject=True)
        require(not output.exists(), "published an active image")
    finally:
        tool.check("eject", store, extension, False)

    trap = tool.root / (extension + "-unrelated.raw")
    trap.write_bytes(b"keep")
    tool.invoke("export", store, trap, reject=True)
    require(trap.read_bytes() == b"keep", "changed unrelated file")
    output.symlink_to(trap)
    tool.invoke("export", store, output, reject=True)
    require(output.is_symlink() and trap.read_bytes() == b"keep", "followed a symlink")
    output.unlink()

    tool.check("export", store, extension, False, output)
    check_offline(store)
    info = output.stat()
    require(info.st_size == helper["capacity_bytes"] and info.st_blocks * 512 < info.st_size,
            "raw image has the wrong size or is fully allocated")
    require((info.st_mode & 0o077) == 0, "image is not private")
    target.mkdir()
    subprocess.run(["/usr/sbin/diskutil", "image", "attach", "--readOnly", "--nobrowse",
                    "--mountPoint", target, output], check=True, stdout=subprocess.DEVNULL)
    require(os.path.ismount(target) and target.stat().st_dev != tool.root.stat().st_dev, "no separate mount")
    try:
        require(os.statvfs(target).f_flag & os.ST_RDONLY, "native mount should be read-only")
        compare(records, snapshot(target / "proof"))
        uri = (target / "proof/events.sqlite").as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            require(db.execute("PRAGMA integrity_check").fetchone() == ("ok",), "database not portable")
    finally:
        subprocess.run(["/usr/sbin/diskutil", "eject", target], check=True, stdout=subprocess.DEVNULL)
    check_offline(tool.root)
    tool.check("verify", store, extension, False)
    return dict(profile=extension, engine=helper["engine"], objects=len(records), raw_bytes=info.st_size,
                raw_allocated_bytes=info.st_blocks * 512, verified=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    root = Path(tempfile.mkdtemp(dir=args.scratch.resolve(), prefix="smartdisk-export-"))
    print("Private recovery fixture", root, file=sys.stderr, flush=True)
    identity = root.lstat()
    tool = Tool(args.tool.resolve(), root)
    rows = [exercise(tool, ext) for ext in EXTENSIONS]
    remove_verified_scratch(root, (identity.st_dev, identity.st_ino))
    print(json.dumps(dict(verified=True, cases=rows)))


if __name__ == "__main__":
    main()
