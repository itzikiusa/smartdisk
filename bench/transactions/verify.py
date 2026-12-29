#!/usr/bin/env python3
"""Exercise SQLite crash recovery on a new, disposable SmartDisk databases volume."""
import argparse
import json
import os
import sqlite3
import sys
import tempfile
from collections import Counter
from pathlib import Path

import scenarios as sql

# Reuse the mounted probe's process runner and independent mount-table checks.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "data"))
from test_mounted import Tool, check_offline, check_online


class Volume:
    def __init__(self, executable, root):
        self.tool = Tool(executable, root)
        self.store = root / "store"
        self.mount = self.store / "Volume"
        self.attached = False
        self.created = False
        self.checks = 0
        self.mounts = 0

    def command(self, action, *arguments):
        if action == "mount":
            sql.require(self.created, "Refusing to mount an unowned store")
            # A rejected mount can still need normal cleanup through the helper.
            self.attached = True
        data = self.tool.invoke(action, self.store, *arguments)
        sql.require(data["id"] == "databases" and data["capacity_bytes"] == 8 * 1024**3,
                    "Unexpected storage configuration")
        sql.require(Path(data["path"]) == self.store and Path(data["mountpoint"]) == self.mount,
                    "Unexpected volume identity")
        online = action in ("mount", "checkpoint")
        sql.require(data["mounted"] is online and not data.get("cleanup_pending")
                    and not data.get("verification_required"), f"Unexpected state after {action}")
        if online:
            check_online(self.store)
        else:
            check_offline(self.store)
        if action == "create":
            self.created = True
        self.attached = online
        self.checks += int(action == "verify")
        self.mounts += int(action == "mount")
        return data["physical_bytes"]

    def cycle(self):
        self.command("eject")
        self.command("verify")
        self.command("mount")


def exercise(volume, rounds, seed, evidence):
    paths = {mode: volume.mount / (mode + ".sqlite") for mode in sql.MODES}
    counts = {mode: Counter() for mode in sql.MODES}
    cuts = {mode: Counter() for mode in sql.MODES}

    def record(**event):
        evidence.write(json.dumps(dict(seed=seed, **event), sort_keys=True) + "\n")
        evidence.flush()
        os.fsync(evidence.fileno())

    def check(mode, allowed, **details):
        state, checked = sql.verify(paths[mode], mode, seed, allowed)
        counts[mode].update(checked)
        counts[mode]["integrity_checks"] += 1
        record(mode=mode, state=state, **checked, **details)
        return state

    record(event="start", rounds=rounds, sqlite=sqlite3.sqlite_version)
    volume.command("create", "databases", "8")
    volume.command("mount")
    states = {}
    for mode, path in paths.items():
        initial = sql.initialize(path, mode, seed)
        states[mode] = check(mode, (initial,), event="initial")

    for turn in range(rounds):
        for index, cut in enumerate(sql.CUTS, 1):
            revision = turn * len(sql.CUTS) + index
            pending = {}
            for mode, path in paths.items():
                if mode == "delete" and cut.startswith("checkpoint"):
                    continue
                record(event="armed", turn=turn, mode=mode, cut=cut, revision=revision,
                       before=states[mode])
                pending[mode] = sql.interrupt(path, mode, seed, revision, cut, turn)
            # Do not let SQLite perform recovery before the hot sidecars have
            # crossed an actual clean eject, offline block verification and mount.
            remount = turn == 0 and cut in ("prepared", "acknowledged")
            if remount:
                volume.cycle()
            for mode, result in pending.items():
                before = states[mode]
                allowed = sql.allowed_states(before, revision, result)
                after = check(mode, allowed, event="recovered", turn=turn, revision=revision,
                              remounted=remount, **result)
                states[mode] = after
                counts[mode]["client_kills"] += 1
                counts[mode]["recovered_after_remount"] += int(remount)
                counts[mode]["unchanged" if before == after else "advanced"] += 1
                if cut == "commit_race":
                    outcome = "ack" if result["race_ack"] else ("old" if before == after else "new")
                    counts[mode]["commit_race_" + outcome] += 1
                cuts[mode][cut] += 1
        for mode, path in paths.items():
            record(event="writers_starting", mode=mode, turn=turn, before=states[mode])
            expected = sql.concurrent_writes(path, mode, seed, states[mode])
            states[mode] = check(mode, (expected,), event="writers_finished", turn=turn)
            counts[mode]["parallel_writer_commits"] += 2 * sql.WRITES_PER_CLIENT
        volume.command("checkpoint")

    volume.cycle()
    for mode in paths:
        check(mode, (states[mode],), event="final_remount")
    volume.command("eject")
    final_size = volume.command("verify")
    report = dict(verified=True, seed=seed, rounds=rounds, sqlite=sqlite3.sqlite_version,
                  counts=counts, cuts=cuts, mounts=volume.mounts, image_verifications=volume.checks,
                  final_physical_bytes=final_size)
    record(event="finished", report=report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--seed", type=int, default=193)
    args = parser.parse_args()
    if sys.platform != "darwin" or not args.tool.is_file() or not os.access(args.tool, os.X_OK):
        parser.error("Requires macOS and an executable smartdisk-volume helper")
    if not args.scratch.is_dir() or not 1 <= args.rounds <= 10000:
        parser.error("Use an existing scratch directory and 1 to 10000 rounds")
    root = Path(tempfile.mkdtemp(dir=args.scratch.resolve(), prefix="smartdisk-transactions-"))
    print(f"Keeping test evidence in {root}", file=sys.stderr, flush=True)
    volume = Volume(args.tool.resolve(), root)
    with (root / "events.jsonl").open("x", encoding="utf-8") as evidence:
        try:
            report = exercise(volume, args.rounds, args.seed, evidence)
        except (Exception, KeyboardInterrupt) as exc:
            report = dict(verified=False, seed=args.seed, rounds=args.rounds,
                          error=f"{type(exc).__name__}: {exc}", preserved_root=str(root))
            if volume.attached:
                try:
                    volume.command("eject")
                except Exception as cleanup:
                    report["cleanup_error"] = str(cleanup)
            evidence.write(json.dumps(report) + "\n")
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
