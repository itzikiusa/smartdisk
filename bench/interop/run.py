#!/usr/bin/env python3
"""Alternate Blood and Rust on private APFS images, comparing every generation."""
import argparse
import json
import os
import random
import re
import sqlite3
import sys
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integrity"))
import files
from files import EXTENSIONS, Tool, remove_verified_scratch, require
sys.path.pop(0)


ENGINES = ("blood", "rust")
# Each optional codec runs on both layouts. Exercise both extremes and the
# intermediate block sizes, alongside the actual defaults selected by the app.
OVERRIDES = (
    ("development", "raw", 4), ("builds", "raw", 128),
    ("development", "lzfse", 16), ("builds", "lzfse", 32),
    ("databases", "lzbitmap", 8), ("builds", "lzbitmap", 64),
    ("development", "lz4", 128), ("builds", "lz4", 4),
)
ATTR = b"com.itzikiusa.smartdisk.interop"


def configurations(matrix):
    return [(profile, None, None) for profile in EXTENSIONS] + (list(OVERRIDES) if matrix else [])


def prepare(root, seed):
    files.prepare(root, seed)
    # These names are outside the random-operation deck. They persist across
    # every exchange, even when a deck operation removes or replaces a file.
    random_bytes = random.Random(seed).randbytes(512 * 1024 + 113)
    for name in ("archive.rlib", "duplicate.rlib"):
        (root / name).write_bytes(random_bytes)
    (root / "empty").touch()
    (root / "zeros.bin").write_bytes(bytes(512 * 1024 + 3))
    with (root / "gap.bin").open("xb") as handle:
        handle.seek(1024 * 1024 - 1)
        handle.write(b"end")


def ledger(root, revision, rows, line, attr, block):
    # A separate reference database on the Mac gets the same SQL. DELETE
    # journaling and fixed statements keep the closed main files deterministic.
    with closing(sqlite3.connect(root / "ledger.sqlite")) as db:
        require(db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",),
                "Expected rollback journaling")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA fullfsync=ON")
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, payload BLOB NOT NULL)")
            db.executemany("INSERT INTO events VALUES(?,?)", rows)
    log = root / "ledger.jsonl"
    with log.open("ab") as out:
        require(out.write(line) == len(line), "Short log write")
        out.flush()
        os.fsync(out.fileno())
    files.checked(files.set_attr(os.fsencode(log), ATTR, attr, len(attr), 0, files.NOFOLLOW))
    # Alternately break and restore one duplicate across a policy boundary.
    patch = rows[0][1][:41] if revision % 2 else (root / "archive.rlib").read_bytes()[block - 3:block + 38]
    files.patch_at(root / "duplicate.rlib", block - 3, patch)
    previous = root / f"output-{revision - 1}.o"
    if revision:
        previous.unlink()
    with (root / f"output-{revision}.o").open("xb") as out:
        out.write(rows[-1][1])


def attribute(path, key):
    return files.read_buffer(files.get_attr, (os.fsencode(path), os.fsencode(key)), (0, files.NOFOLLOW))


def check_contents(reference, mounted, rows, log, attr):
    expected = files.snapshot(reference)
    files.compare(expected, files.snapshot(mounted))
    counts = Counter(tree_checks=1, names_checked=len(expected))
    for name, entry in expected.items():
        if entry["kind"] == "file":
            left, right = (reference / name).read_bytes(), (mounted / name).read_bytes()
            require(left == right, "Raw file contents differ")
            counts["files_compared"] += 1
            counts["bytes_compared"] += len(left)
        for key in entry["attributes"]:
            require(attribute(reference / name, key) == attribute(mounted / name, key),
                    "Raw extended attributes differ")
            counts["attributes_compared"] += 1
    # Keep an in-memory oracle for the logical records, independent of both
    # filesystems. The closed database is opened immutably for validation.
    uri = (mounted / "ledger.sqlite").as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "Database failed integrity check")
        require(db.execute("SELECT id,payload FROM events ORDER BY id").fetchall() == rows,
                "Recovered database rows differ")
    log_path = mounted / "ledger.jsonl"
    require(log_path.read_bytes() == log, "Log differs from expected history")
    require(attribute(log_path, ATTR) == attr, "Ledger attribute differs from expected revision")
    counts.update(sqlite_checks=1, database_rows_checked=len(rows))
    return files.digest(expected), counts


def validate(data, engine, config, geometry, builds):
    profile, codec, kib = config
    require(data["engine"] == engine, "Wrong storage engine")
    revision = data["engine_build"]
    require(re.fullmatch("[0-9a-f]{64}", revision), "Missing engine archive checksum")
    require(builds.setdefault(engine, revision) == revision, "Engine changed during the run")
    require(len(set(builds.values())) == len(builds), "Helpers report identical engine archives")
    require(data["cleanup_pending"] is False and data["verification_required"] is False,
            "Volume operation left pending cleanup or verification")
    current = data["codec"], data["block_bytes"], data["shared_blocks"]
    require(data["id"] == profile and data["shared_blocks"] is (profile == "builds"),
            "Unexpected extension layout")
    if codec:
        require(current[:2] == (codec, kib * 1024), "Codec or block override ignored")
    require(geometry is None or current == geometry, "Storage geometry changed between engines")
    return current


def exchange(tools, index, config, first, seed, rounds, report, builds):
    profile, codec, kib = config
    root = tools[first].root
    store = root / f"image-{index}"
    reference, mounted = root / f"oracle-{index}", store / "Volume" / "proof"
    second = next(name for name in ENGINES if name != first)
    engine = first
    geometry = None
    live = False
    operations = files.plan(seed, 2 * rounds * len(files.CASES))
    rng = random.Random(seed)
    rows, log, history = [], b"", []
    counts = report["counts"]

    def command(action, *arguments):
        nonlocal live, geometry
        report["phase"] = action
        report["engine"] = engine
        if action == "mount":
            live = True  # A failed helper can also require cleanup.
        online = action in ("mount", "checkpoint", "status")
        data = tools[engine].check(action, store, profile, online, *arguments)
        live = online
        geometry = validate(data, engine, config, geometry, builds)
        counts[action + "_calls"] += 1
        return data

    try:
        options = ("--codec", codec, "--block-kib", str(kib)) if codec else ()
        command("create", profile, "2", *options)
        report.update(codec=geometry[0], block_bytes=geometry[1], shared_blocks=geometry[2])
        command("mount")
        report["phase"] = "prepare"
        prepare(reference, seed)
        prepare(mounted, seed)
        for revision in range(2 * rounds):
            report["revision"] = revision
            report["phase"] = "write"
            for _ in files.CASES:
                op = next(operations)
                report["operation"] = op.kind
                files.compare(files.apply(reference, op), files.apply(mounted, op))
                counts["deck_operations"] += 1
            report.pop("operation")
            batch = [(len(rows) + i, rng.randbytes(size)) for i, size in
                     enumerate((4097, 0, 1, 8192, 16383, 32769, 131071, 257))]
            line = (json.dumps({"revision": revision, "value": rng.getrandbits(64)}) + "\n").encode()
            attr = rng.randbytes(257) + b"\0" + revision.to_bytes(4, "little")
            for tree in (reference, mounted):
                ledger(tree, revision, batch, line, attr, geometry[1])
            rows.extend(batch)
            log += line
            report["phase"] = "before_eject"
            signature, checks = check_contents(reference, mounted, rows, log, attr)
            counts.update(checks)
            history.append(signature)
            counts["generations_written"] += 1
            if revision % 2 == 0:
                command("checkpoint")
            command("eject")
            writer = engine
            engine = second if writer == first else first
            command("verify")
            command("mount")
            command("status")
            report["phase"] = "cross_read"
            signature, checks = check_contents(reference, mounted, rows, log, attr)
            require(signature == history[-1], "Reference tree changed across the exchange")
            counts.update(checks)
            counts[f"{writer}_to_{engine}"] += 1
        command("eject")
        report["physical_bytes_at_close"] = command("verify")["physical_bytes"]
        report.update(phase="complete", verified=True)
        return geometry, history
    except (Exception, KeyboardInterrupt):
        # One normal eject of the private image only. Never force or kill.
        if live:
            try:
                tools[engine].check("eject", store, profile, False)
                report["cleanup"] = "ejected"
            except Exception as error:
                print(f"Cleanup requires attention. {error}", file=sys.stderr)
                report["cleanup"] = "inspect"
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for engine in ENGINES:
        parser.add_argument("--" + engine, type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=2, help="One write per engine per round per image")
    parser.add_argument("--seed", type=int, default=193)
    parser.add_argument("--matrix", action="store_true", help="Include explicit codec and block size overrides")
    args = parser.parse_args()
    paths = {name: getattr(args, name).resolve() for name in ENGINES}
    if sys.platform != "darwin" or not all(p.is_file() and os.access(p, os.X_OK) for p in paths.values()):
        parser.error("Provide executable Blood and Rust helpers on macOS")
    if paths["blood"].samefile(paths["rust"]) or not args.scratch.is_dir() or not 1 <= args.rounds <= 128:
        parser.error("Use distinct helpers, an existing scratch parent and 1 to 128 rounds")
    files.require_local_apfs(args.scratch.resolve())
    root = Path(tempfile.mkdtemp(prefix="smartdisk-interop-", dir=args.scratch.resolve()))
    print(f"Private test directory {root}", file=sys.stderr, flush=True)
    info = root.lstat()
    tools = {name: Tool(path, root) for name, path in paths.items()}
    result = dict(verified=False, rounds=args.rounds, seed=args.seed, matrix=args.matrix,
                  sqlite=sqlite3.sqlite_version, images=[], paired_configurations=0, engine_builds={})
    try:
        for number, config in enumerate(configurations(args.matrix)):
            # Use the same seed, attribute values, operation sequence and rows
            # for each pair. Only the order of the two engine builds changes.
            history = None
            for first in ENGINES:
                report = dict(creator=first, profile=config[0], counts=Counter(), verified=False)
                result["images"].append(report)
                index = len(result["images"])
                current = exchange(tools, index, config, first, args.seed + number, args.rounds,
                                   report, result["engine_builds"])
                require(history is None or current == history, "Paired image histories differ")
                history = current
                print(f"Verified image {index} using {first} first, {config[0]}, "
                      f"{report['codec']}, {report['block_bytes']} bytes", file=sys.stderr, flush=True)
            result["paired_configurations"] += 1
        remove_verified_scratch(root, (info.st_dev, info.st_ino))
        result["verified"] = True
    except (Exception, KeyboardInterrupt) as error:
        # Keep paths and diagnostic details out of the shareable JSON.
        print(f"Preserved failed run at {root}. {error}", file=sys.stderr)
        result["error_type"] = type(error).__name__
    result["counts"] = sum((r["counts"] for r in result["images"]), Counter())
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
