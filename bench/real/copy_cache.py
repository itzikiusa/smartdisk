#!/usr/bin/env python3
"""Copy an idle, disposable developer cache into a new folder with one-time APFS compression."""
import argparse
import json
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_pack import inventory, pack, require, verify


def compare(source, dest):
    require(sys.platform == "darwin", "requires local APFS on macOS")
    for path in (source, dest):
        require(path.is_absolute() and path.resolve(strict=True) == path, "use absolute paths without symlinks")
    require(not source.samefile(dest), "select two different cache folders")
    entries, original = inventory(source)
    require(dest.stat().st_dev == source.stat().st_dev, "compare folders on the same host volume")
    receipt = verify(source, dest, entries)
    require(receipt["files"] > 0, "empty cache")
    return dict(verified=True, source_bytes=original, **receipt)


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "Stop builds first. Use only rebuildable, local compiler caches. Keep the original. "
        "This experiment checks contents, modes and modification times. "
        "It does not preserve every backup attribute or compress later writes."))
    parser.add_argument("source", type=Path, help="absolute path to an existing cache directory")
    parser.add_argument("destination", type=Path, help="new, unused absolute path on the same APFS volume")
    parser.add_argument("--compare", action="store_true",
                        help="compare two existing folders without creating or changing files")
    parser.add_argument("--json", action="store_true", help="print byte counts as JSON")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        action = compare if args.compare else pack
        result = action(args.source, args.destination)
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"Cache verification did not complete. {exc}", file=sys.stderr)
        if not args.compare:
            print("Keep the source. A private staging folder can remain beside the destination.", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, sort_keys=True, allow_nan=False))
        return 0
    before, after = result["source_bytes"], result["packed_bytes"]
    print(f'Verified {result["files"]:,} distinct files ({result["logical_bytes"]:,} bytes) '
          f'and {result["hard_link_aliases"]:,} extra hard link names. '
          f'{result["compressed_files"]:,} files have the compression flag.')
    print(f"The source inventory uses {before:,} bytes and the copy uses {after:,} bytes.")
    if before and after:
        print(f"The source-to-copy allocation ratio is {before / after:.2f}×.")
    print("Both folders still exist. They can share APFS blocks. These figures are not free space recovered.")
    print("New or rewritten files can use ordinary storage. Check your build before relying on the copy.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
