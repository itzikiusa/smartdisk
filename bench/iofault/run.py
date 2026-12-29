#!/usr/bin/env python3
"""Replay real SQLite VFS calls against disposable, offline SmartDisk images."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from typing import NamedTuple


ROOT = Path(__file__).resolve().parents[2]
CODECS = ("raw", "lz4", "lzfse", "lzbitmap", "lzmesh", "lzraven")
FAULTS = {
    "xRead": ("read-error", "short-read", "exit"),
    "xWrite": ("write-error", "full", "short-write", "exit", "torn-exit"),
    "xSync": ("sync-error", "exit", "synced-exit"),
    "xTruncate": ("truncate-error", "exit"),
}
CRASH = {"exit", "torn-exit", "synced-exit"}
PHASES = {
    "base": ("open", "read", "write", "sync", "checkpoint", "compact", "readback", "close"),
    "packed": ("open", "read", "write", "sync", "checkpoint", "readback", "close"),
    "recovery": ("open", "read", "checkpoint", "readback", "close"),
}


class Event(NamedTuple):
    index: int
    phase: str
    file: str
    call: str
    offset: int
    length_or_flags: int


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def configurations(scenarios, all_configs, policy_count):
    require(policy_count in (4, 6), f"unexpected number of available policies {policy_count}")
    layouts = [(p, s) for p in range(policy_count) for s in range(2)] if all_configs else [(1, 0), (2, 1)]
    return [(scenario, p, s) for scenario in scenarios for p, s in layouts
            if scenario != "packed" or p != 0]


def build(work, engine):
    lib = ROOT / ".build" / engine / "libsmartblocks.a"
    require(lib.is_file(), f"build the {engine} static library first")
    flags = ["-DSD_RUST_ENGINE=1"] if engine == "rust" else []
    store = ROOT / "Sources/ImageStore"
    binary = work / "probe"
    subprocess.run([
        "xcrun", "clang", "-std=c11", "-D_DARWIN_C_SOURCE", "-Wall", "-Wextra", "-Werror",
        "-O2", *flags, "-I", store, "-I", store / "include", *sorted(store.glob("*.c")),
        Path(__file__).with_name("driver.c").resolve(), lib, "-lcompression", "-lsqlite3", "-o", binary,
    ], cwd=work, check=True, env=dict(os.environ, TMPDIR=str(work)))
    return binary


def run(binary, folder, *args):
    return subprocess.run([binary, *map(str, args)], cwd=folder, capture_output=True, text=True,
                          timeout=30, env=dict(os.environ, SMARTDISK_IOFAULT_DIR=str(folder),
                                               TMPDIR=str(folder)))


def output(process, expected=0):
    require(process.returncode == expected, f"{process.args[1]} exited {process.returncode}, "
            f"expected {expected}. {process.stderr.strip()}")
    return process.stdout.strip()


def parse(text):
    events, results = [], {}
    for line in text.splitlines():
        fields = line.split()
        if fields[0] == "event":
            _, idx, phase, kind, call, off, size = fields
            events.append(Event(int(idx), phase, kind, call, int(off), int(size)))
        else:
            require(fields[0] == "result" and fields[1] not in results, f"unexpected record {line}")
            results[fields[1]] = int(fields[2])
    return events, results


def select(events, mode):
    if mode == "all":
        return events
    groups = defaultdict(list)
    for event in events:
        groups[event.phase, event.file, event.call].append(event)
    selected = set()
    for group in groups.values():
        selected.add(group[0])
        if mode != "quick":
            selected.add(group[-1])
            # Include a full data page even if both ends are WAL framing.
            page = next((e for e in group if e.call == "xWrite" and e.length_or_flags >= 4096), None)
            if page:
                selected.add(page)
    return sorted(selected)


def validate(event, action, results, state, scenario):
    require(state in ("old", "new"), "native verification did not return a complete image")
    if action in CRASH:
        require(event.phase not in results, "crashed phase unexpectedly returned")
    elif event:
        require(event.phase in results, "injected operation did not return")
    if event is None:
        require(results == dict.fromkeys(PHASES[scenario], 0), f"control run failed {results}")
    if scenario == "recovery":
        require(state == "old", "WAL replay lost a durable commit or published a pending write")
        return
    if results.get("sync") == 0:
        require(state == "new", "lost a successfully synced transaction")
    elif event and event.phase == "sync" and results.get("write") == 0:
        # A commit may have reached storage before an error or an abrupt exit.
        # Either complete state is legal until the sync is acknowledged.
        if action not in CRASH:
            for name in ("retry-sync", "retry-read", "retry-write", "close"):
                require(results.get(name, 0) != 0, f"{name} did not report the failed commit")
    else:
        require(state == "old", "unsynced or rejected request changed the image")
    if event and event.phase in ("checkpoint", "compact", "readback", "close"):
        require(results.get("sync") == 0, "missing sync acknowledgement before maintenance")


def check_encoding(folder, scenario, policy, shared):
    """Inspect the closed control image independently of ImageStore's byte verification."""
    wal = folder / "image.sqlite-wal"
    require(not wal.exists() or wal.stat().st_size == 0, "control has uncheckpointed WAL data")
    uri = (folder / "image.sqlite").as_uri() + "?mode=ro&immutable=1"
    count = 2 if scenario == "base" else 8
    with closing(sqlite3.connect(uri, uri=True)) as db:
        header = db.execute("SELECT format,policy,shared,block_size FROM image").fetchall()
        require(header == [("SmartDisk/3", policy, shared, 4096)], "control image configuration changed")
        query = ("SELECT slot,o.payload FROM blocks LEFT JOIN objects o USING(digest)" if shared else
                 "SELECT slot,payload FROM blocks")
        rows = db.execute(query + " WHERE slot < ? ORDER BY slot", (count,)).fetchall()
    require([slot for slot, _ in rows] == list(range(count)), "missing control slots")
    for slot, payload in rows:
        plain = bytes([0x6b if scenario == "base" else slot + 1]) * 4096
        if scenario == "packed" and slot == 6:
            plain = plain[:123] + b"\x6b" * 173 + plain[296:]
        if policy:
            require(isinstance(payload, bytes) and 32 < len(payload) < 4096,
                    f"expected a compressed payload at slot {slot}")
            require(payload[-32:] == hashlib.sha256(plain).digest(),
                    f"incorrect decoded checksum at slot {slot}")
        else:
            require(payload == plain, f"expected raw bytes at slot {slot}")
    return dict(checked_slots=count, compressed_slots=count if policy else 0,
                largest_payload_bytes=max(len(payload) for _, payload in rows))


def replay(binary, seed, scenario, event=None, action="trace", failures=None, control=None):
    with tempfile.TemporaryDirectory(dir=binary.parent, prefix="case-") as tmp:
        case = Path(tmp)
        trial_dir = case / "interrupted" if failures else case
        if failures:
            trial_dir.mkdir(mode=0o700)
        shutil.copyfile(seed / "image.sqlite", trial_dir / "image.sqlite")
        if scenario == "recovery":
            # Deliberately omit the dead writer's shared-memory index. The
            # first opener must scan the complete WAL and rebuild this index.
            shutil.copyfile(seed / "image.sqlite-wal", trial_dir / "image.sqlite-wal")
        results = {}
        try:
            trial = run(binary, trial_dir, "trial", event.index if event else 0, action, scenario)
            # Preserve the pre-reopen files for diagnostics when requested.
            check_dir = case
            if failures:
                check_dir = case / "reopen"
                shutil.copytree(trial_dir, check_dir)
            recovery = run(binary, check_dir, "check", scenario)
            events, results = parse(output(trial, 86 if action in CRASH else 0))
            if event:
                require(events == [event], f"trace drift, actual event {events}")
            state = output(recovery)
            validate(event, action, results, state, scenario)
            encoding = check_encoding(check_dir, scenario, *control) if control else None
            return events, results, state, encoding
        except (RuntimeError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
            message = f"{exc}, API results {results}"
            if failures:
                shutil.copytree(case, failures / case.name)
                message += f", retained in {case.name}"
            raise RuntimeError(message) from exc


def packed_pages(seed, blocks, objects):
    data = (seed / "image.sqlite").read_bytes()
    offsets = {}
    for table, page in (("blocks", blocks), ("objects", objects)):
        if not page and table == "objects":
            continue
        off = (page - 1) * 4096
        leaf = data[off:off + 4096]
        # SQLite table leaf, eight live cells. Confirm that the first record
        # is stored at the page end and that zeroing its suffix changes bytes.
        require(len(leaf) == 4096 and leaf[0] == 13 and int.from_bytes(leaf[3:5], "big") == 8,
                f"{table} records are not packed onto one leaf")
        cells = [int.from_bytes(leaf[i:i + 2], "big") for i in range(8, 24, 2)]
        require(cells[0] == max(cells) and any(leaf[-16:]), f"{table} page has no exposed neighbor")
        offsets[table] = off
    return offsets


def recovery_seed(binary, seed):
    sizes = list(map(int, output(run(binary, seed, "stage", "recovery"), 85).split()))
    wal = (seed / "image.sqlite-wal").read_bytes()
    require(len(sizes) == 3 and 0 < sizes[0] < sizes[1] < sizes[2] == len(wal),
            f"expected two WAL commits and an uncommitted spill, observed sizes {sizes}")
    require(int.from_bytes(wal[8:12], "big") == 4096, "unexpected WAL page size")
    frame = 4096 + 24
    for n, end in enumerate(sizes):
        require((end - 32) % frame == 0, "fixture has a truncated WAL frame")
        db_size = int.from_bytes(wal[end - frame + 4:end - frame + 8], "big")
        require(bool(db_size) == (n < 2), f"unexpected WAL commit marker in stage {n + 1}")
    return sizes


def profile(binary, policy, shared, mode, details, engine, scenario, failures):
    seed = binary.parent / f"seed-{policy}-{shared}-{scenario}"
    seed.mkdir(mode=0o700)
    fixture = output(run(binary, seed, "seed", policy, shared, scenario)).split()
    sqlite, vfs, actual, revision, blocks, objects = fixture
    require(engine == actual, f"expected {engine} engine, got {actual}")
    wal = seed / "image.sqlite-wal"
    require(not wal.exists() or wal.stat().st_size == 0, "seed still has an uncheckpointed WAL")
    pages = packed_pages(seed, int(blocks), int(objects)) if scenario != "base" and policy else {}
    sizes = recovery_seed(binary, seed) if scenario == "recovery" else []
    events, _, _, encoding = replay(binary, seed, scenario, failures=failures, control=(policy, shared))
    observed = {(e.file, e.call) for e in events}
    required = {(kind, call) for kind in ("db", "wal") for call in FAULTS}
    if scenario == "recovery":
        required.discard(("wal", "xWrite"))  # This trial only replays pre-existing commits.
    require(required <= observed, f"missing VFS coverage {sorted(required - observed)}")
    targets = select(events, mode)
    if scenario == "packed":
        for table, offset in pages.items():
            reads = [e for e in events if e.phase == "write" and e.file == "db" and e.call == "xRead"
                     and e.offset == offset and e.length_or_flags == 4096]
            require(reads, f"no cold {table} leaf read during partial overwrite")
            if reads[0] not in targets:
                targets.append(reads[0])
    if scenario == "recovery":
        # Cover both commit markers and the last uncommitted frame, even in
        # quick mode. Exclude normal fetches of a page without its WAL header.
        for end in sizes:
            frames = [e for e in events if e.phase == "open" and e.file == "wal" and e.call == "xRead"
                      and e.offset <= end - 4120 and e.offset + e.length_or_flags >= end]
            require(frames, f"missing WAL recovery read at frame ending at {end}")
            if frames[0] not in targets:
                targets.append(frames[0])
    summary = {
        "codec": CODECS[policy], "shared": bool(shared), "sqlite": sqlite, "native_vfs": vfs,
        "revision": revision, "scenario": scenario, "control_encoding": encoding,
        "control_calls": len(events), "target_calls": len(targets),
        "targets": Counter(f"{e.phase}.{e.file}.{e.call}" for e in targets),
        "cases": 0, "passed": 0, "failures": [], "actions": Counter(), "states": Counter(),
        "outcomes": Counter(),
    }
    if pages:
        summary["packed_leaf_offsets"] = pages
    if sizes:
        summary["wal_bytes_after_each_stage"] = sizes
    for event in sorted(targets):
        actions = FAULTS[event.call]
        if scenario != "base" and event.call == "xRead" and event.length_or_flags >= 4096:
            actions += ("tail-read",)
        for action in actions:
            if action in ("short-read", "short-write", "torn-exit") and event.length_or_flags < 2:
                continue
            summary["cases"] += 1
            summary["actions"][action] += 1
            row = dict(event._asdict(), action=action)
            try:
                _, result, state, _ = replay(binary, seed, scenario, event, action, failures)
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                summary["failures"].append(dict(row, error=str(exc)))
                continue
            summary["passed"] += 1
            summary["states"][state] += 1
            outcome = "abrupt" if action in CRASH else "error" if any(result.values()) else "completed"
            summary["outcomes"][outcome] += 1
            if details:
                summary.setdefault("details", []).append(dict(row, results=result, state=state))
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--quick", dest="mode", action="store_const", const="quick",
                      help="first call per phase, file and operation")
    mode.add_argument("--all-offsets", dest="mode", action="store_const", const="all",
                      help="inject at every observed call")
    parser.set_defaults(mode="sampled")
    scenarios = parser.add_mutually_exclusive_group()
    scenarios.add_argument("--extended", action="store_true",
                           help="also exercise packed compressed rows and interrupted WAL recovery")
    scenarios.add_argument("--scenario", choices=PHASES, default="base", help="test one scenario")
    parser.add_argument("--all-configs", action="store_true",
                        help="all host policies, direct and shared (LZMesh and LZRaven require macOS 27+)")
    parser.add_argument("--details", action="store_true", help="include successful case records")
    parser.add_argument("--keep-failures", action="store_true", help="save failed temporary cases")
    args = parser.parse_args()
    engine = os.environ.get("SMARTDISK_ENGINE", "blood")
    if engine not in ("blood", "rust"):
        parser.error("SMARTDISK_ENGINE must be blood or rust")
    report = dict(schema=1, engine=engine, mode=args.mode, profiles=[], errors=[])
    scenarios = tuple(PHASES) if args.extended else (args.scenario,)
    os.umask(0o077)
    failures = Path(tempfile.mkdtemp(prefix="smartdisk-iofault-failures-")) if args.keep_failures else None
    with tempfile.TemporaryDirectory(prefix="smartdisk-iofault-") as tmp:
        binary = build(Path(tmp).resolve(), engine)
        count = int(output(run(binary, binary.parent, "policy-count")))
        configs = configurations(scenarios, args.all_configs, count)
        report["available_codecs"] = CODECS[:count]
        for scenario, policy, shared in configs:
            try:
                report["profiles"].append(profile(binary, policy, shared, args.mode, args.details,
                                                  engine, scenario, failures))
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                report["errors"].append(dict(scenario=scenario, codec=CODECS[policy],
                                             shared=bool(shared), error=str(exc)))
    if failures:
        if any(failures.iterdir()):
            report["retained_failures"] = str(failures)
        else:
            failures.rmdir()
    report["cases"] = sum(p["cases"] for p in report["profiles"])
    report["passed"] = sum(p["passed"] for p in report["profiles"])
    report["failed"] = report["cases"] - report["passed"]
    report["ok"] = not report["errors"] and bool(report["cases"]) and report["failed"] == 0
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
