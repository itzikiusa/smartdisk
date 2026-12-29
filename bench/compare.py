#!/usr/bin/env python3
"""Compare APFS, Rust and Blood on the same device, one job at a time."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import sqlite3
import sys
import tempfile
import time
from contextlib import contextmanager
from statistics import median
from types import SimpleNamespace

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "builds"), str(HERE / "data")]
import run as builds
from fixtures import registry_for, toolchain
import benchmark as data
from test_mounted import Tool, remove_verified_scratch, sharing
from workloads import make_workload, require

ENGINE = ("blood", "rust")
SIDES = ("native", *ENGINE)
WORKLOADS = ("rust", "go", *data.WORKLOADS)
# Each side occurs equally often in each position in every three rounds.
ORDERS = (SIDES, ("rust", "native", "blood"), ("blood", "rust", "native"),
          ("native", "rust", "blood"), ("blood", "native", "rust"), ("rust", "blood", "native"))


def elapsed_ms(start):
    return (time.perf_counter_ns() - start) / 1e6


def metric_delta(initial, final):
    require(initial.keys() == final.keys(), "incompatible metrics")
    # In-use heap can legitimately shrink. A count of live allocations is
    # different from the total number of calls to the allocator.
    gauges = {"peak_rss_bytes", "heap_bytes_in_use", "heap_blocks_in_use", "heap_bytes_allocated"}
    result = {k: final[k] if k in gauges else final[k] - initial[k] for k in initial}
    require(all(v >= 0 for v in result.values()), "helper metrics regressed")
    require(result["errors"] == 0, "volume reported I/O errors")
    result["cpu_ms"] = (result["user_cpu_us"] + result["system_cpu_us"]) / 1000
    return result


class Trial:
    """Every trial owns both a private directory and a brand-new backing image."""
    def __init__(self, args, root, side, task):
        self.side = side
        self.store = root / "image"
        self.root = root
        self.host = root / "native"
        self.host.mkdir()
        self.profile = "builds" if task in ("go", "rust") else (
            "development" if task == "development" else "databases")
        self.options = []
        if args.codec:
            self.options.extend(["--codec", args.codec])
        if args.block_kib:
            self.options.extend(["--block-kib", str(args.block_kib)])
        if args.dedup is not None:
            self.options.extend(["--dedup", args.dedup])
        self.shared = (args.dedup == "on" if args.dedup is not None else self.profile == "builds")
        self.tool = None if side == "native" else Tool(getattr(args, side), root)
        self.path = self.host if not self.tool else self.store / "Volume"
        self.stats = {}
        self.points = []

    def call(self, action, *arguments):
        online = action in ("mount", "checkpoint")
        start = time.perf_counter_ns()
        status = self.tool.check(action, self.store, self.profile, online, *arguments)
        require(status["engine"] == self.side and not status["verification_required"] and
                not status["cleanup_pending"], "wrong engine or unclean volume")
        if online:
            require(status["metrics"]["errors"] == 0 and not status.get("storage_error"),
                    "helper reported a storage fault")
        if action == "create":
            require(status["shared_blocks"] is self.shared, "incorrect deduplication setting")
            self.stats.update(engine_build=status["engine_build"], block_bytes=status["block_bytes"],
                              codec=status["codec"], shared_blocks=status["shared_blocks"])
        require(self.stats["engine_build"] == status["engine_build"], "archive changed")
        if action != "checkpoint":
            self.stats[action + "_ms"] = elapsed_ms(start)
        return status

    def measure(self, path):
        require(path.parent == self.path, "unexpected workload directory")
        start = time.perf_counter_ns()
        status = self.call("checkpoint")
        self.points.append(dict(physical_bytes=status["physical_bytes"], used_bytes=status["used_bytes"],
                                metrics=status["metrics"],
                                checkpoint_ms=elapsed_ms(start)))
        return status["physical_bytes"]

    @contextmanager
    def mounted(self):
        if not self.tool:
            yield
            return
        self.call("create", self.profile, "2", *self.options)
        self.call("mount")
        try:
            yield
            require(len(self.points) >= 2, "missing checkpoint measurements")
            self.stats["metrics"] = metric_delta(self.points[0]["metrics"], self.points[-1]["metrics"])
            self.stats["checkpoints"] = self.points
        finally:
            self.call("eject")
        verified = self.call("verify")
        if "sharing" in verified:
            self.stats["sharing"] = sharing(verified)


def one(args, side, task, tools, registry, plan):
    require(shutil.disk_usage(args.scratch).free > 8 * 1024**3, "insufficient space for paired benchmark")
    root = Path(tempfile.mkdtemp(dir=args.scratch, prefix="smartdisk-pair-")).resolve()
    st = root.lstat()
    trial = Trial(args, root, side, task)
    try:
        with trial.mounted():
            hook = trial.measure if trial.tool else None
            device = trial.path.stat().st_dev
            require((device == st.st_dev) == (side == "native"), "unexpected candidate device")
            if plan is None:
                options = SimpleNamespace(**vars(args))
                options.baseline = trial.host
                options.candidate = trial.path
                options.usage_command = hook
                result = builds.run_side(options, task, tools, "candidate", registry, device,
                                         retain_outputs=trial.tool is not None)
            else:
                result = data.sample(trial.path, plan, hook, device)
                require(result["verified"], result.get("error", "workload failed"))
        result.update(trial.stats)
        remove_verified_scratch(root, (st.st_dev, st.st_ino))
        return result
    except BaseException:
        print("Retained failed trial", root, file=sys.stderr, flush=True)
        raise


def summarize(rows, is_build):
    summary = {}
    for side in SIDES:
        trials = [row[side] for row in rows]
        result = {}
        if is_build:
            result["timings_ms"] = {
                name: median(x["edit_and_build_ms"] for t in trials for x in t["samples"][name])
                for name in builds.PHASES}
            result["compiler_cpu_ms"] = {
                name: median(x["compiler_user_ms"] + x["compiler_system_ms"]
                             for t in trials for x in t["samples"][name]) for name in builds.PHASES}
            sizes = [t["two_checkouts"] for t in trials]
            allocated = "stat_allocated_bytes"
        else:
            result["timings_ms"] = {k: median(t["timings_ms"][k] for t in trials)
                                    for k in trials[0]["timings_ms"]}
            sizes = trials
            allocated = "file_blocks_bytes"
        result["logical_bytes"] = median(t["logical_bytes"] for t in sizes)
        result["allocated_bytes"] = median(t[allocated] for t in sizes)
        if side != "native":
            result["helper"] = {k: median(t["metrics"][k] for t in trials) for k in trials[0]["metrics"]}
            result["max_peak_rss_bytes"] = max(t["metrics"]["peak_rss_bytes"] for t in trials)
            result["physical_bytes"] = median(t["checkpoints"][-1]["physical_bytes"] for t in trials)
            result["used_bytes"] = median(t["checkpoints"][-1]["used_bytes"] for t in trials)
            result["inner_apfs_ratio"] = result["used_bytes"] / result["physical_bytes"]
            result["apfs_ratio"] = summary["native"]["allocated_bytes"] / result["physical_bytes"]
            result["logical_ratio"] = result["logical_bytes"] / result["physical_bytes"]
            result["overhead_pct"] = {k: 100 * (ms / summary["native"]["timings_ms"][k] - 1)
                                      for k, ms in result["timings_ms"].items()
                                      if summary["native"]["timings_ms"][k] > 0}
            def phase_ms(t, phase):
                if is_build:
                    return median(x["edit_and_build_ms"] for x in t["samples"][phase])
                return t["timings_ms"][phase]

            result["paired_overhead_pct"] = {
                phase: median(100 * (phase_ms(row[side], phase) / phase_ms(row["native"], phase) - 1)
                              for row in rows) for phase in result["timings_ms"]
                if all(phase_ms(row["native"], phase) > 0 for row in rows)}
        summary[side] = result
    return summary


def run(args):
    versions = {}
    report = dict(schema=1, system=platform.mac_ver()[0], machine=platform.machine(), sqlite=sqlite3.sqlite_version,
                  rounds=args.rounds, edits=args.edits, jobs=args.jobs, seed=args.seed, placement=args.placement,
                  fixtures={p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                            for p in sorted(builds.FIXTURES.iterdir()) if p.is_file()},
                  versions=versions, workloads={})
    for task in args.workloads:
        compiler = task in ("rust", "go")
        if compiler:
            report["retained_outputs"] = True
        tools = toolchain(task, versions) if compiler else {}
        plan = None if compiler else make_workload(task, args.seed, False)
        rows = []
        with registry_for(args, task, tools) as registry:
            for index in range(args.rounds):
                order = ORDERS[index % len(ORDERS)]
                row = {"order": order}
                for side in order:
                    print(task, index + 1, side, file=sys.stderr, flush=True)
                    row[side] = one(args, side, task, tools, registry, plan)
                for field in ("codec", "block_bytes", "shared_blocks"):
                    require(row["blood"][field] == row["rust"][field], "mismatched settings")
                require(row["blood"]["engine_build"] != row["rust"]["engine_build"], "identical builds")
                if not compiler:
                    require(len({row[s]["logical_bytes"] for s in SIDES}) == 1, "mismatched fixture")
                rows.append(row)
        report["workloads"][task] = dict(samples=rows, summary=summarize(rows, compiler))
    report["verified"] = True
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for engine in ENGINE:
        parser.add_argument("--" + engine, type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--jobs", type=int, choices=range(1, 7), default=4)
    parser.add_argument("--rounds", type=int, default=6)
    parser.add_argument("--edits", type=int, default=6)
    parser.add_argument("--seed", type=int, default=1729)
    parser.add_argument("--codec", choices=("lzbitmap", "lz4", "lzfse", "lzmesh", "lzraven", "raw"))
    parser.add_argument("--block-kib", type=int, choices=(4, 8, 16, 32, 64, 128))
    parser.add_argument("--dedup", choices=("on", "off"), help="override only identical block sharing")
    parser.add_argument("--workloads", default=",".join(WORKLOADS))
    parser.set_defaults(placement="runner", git_worktrees=True, rust_profile="medium", sync_volume=False)
    args = parser.parse_args()
    args.workloads = args.workloads.split(",")
    if (min(args.rounds, args.edits) < 1 or not set(args.workloads).issubset(WORKLOADS) or
            len(set(args.workloads)) != len(args.workloads)):
        parser.error("Choose distinct workloads and positive rounds and edits")
    args.scratch = args.scratch.resolve(strict=True)
    args.baseline = args.scratch
    args.rust = args.rust.resolve(strict=True)
    args.blood = args.blood.resolve(strict=True)
    if sys.platform != "darwin" or args.blood.samefile(args.rust) or not args.scratch.is_dir():
        parser.error("Requires macOS, different executables and a local scratch directory")
    os.umask(0o077)
    print(json.dumps(run(args), indent=2, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
