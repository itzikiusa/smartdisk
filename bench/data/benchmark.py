#!/usr/bin/env python3
"""Compare two user-specified roots with isolated source, log and SQLite workloads."""
import argparse
import json
import platform
import shlex
import sqlite3
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from statistics import median

sys.dont_write_bytecode = True
from workloads import make_workload, require

WORKLOADS = ("development", "logs", "wal", "delete")


def backend_bytes(command, path):
    if callable(command):
        return command(path)
    args = [arg.replace("{path}", str(path)) for arg in command]
    finished = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    require(finished.returncode == 0, f"Usage command returned {finished.returncode}")
    value = json.loads(finished.stdout)
    if isinstance(value, dict):
        value = value.get("physical_bytes")
    require(type(value) is int and value >= 0, "Usage command must provide nonnegative physical_bytes")
    return value


def tree_size(directory):
    logical = allocated = files = 0
    for entry in directory.iterdir():
        info = entry.lstat()
        if stat.S_ISDIR(info.st_mode):
            child = tree_size(entry)
            logical += child["logical_bytes"]
            allocated += child["file_blocks_bytes"]
            files += child["files"]
        else:
            require(stat.S_ISREG(info.st_mode), "Unexpected non-file in fresh workload")
            logical += info.st_size
            allocated += info.st_blocks * 512
            files += 1
    return dict(logical_bytes=logical, file_blocks_bytes=allocated, files=files)


def sample(root, run, command, device):
    times = {}
    result = {"verified": False}
    try:
        require(root.stat().st_dev == device, "Filesystem changed before creating a fixture")
        with tempfile.TemporaryDirectory(dir=root, prefix="smartdisk-data-") as folder:
            path = Path(folder)
            if command:
                result["before_bytes"] = backend_bytes(command, path)
            result["checks"] = run(path, times)
            result.update(tree_size(path))
            if command:
                result["after_bytes"] = backend_bytes(command, path)
                result["backend_delta_bytes"] = result["after_bytes"] - result["before_bytes"]
            require(path.stat().st_dev == device, "Filesystem changed during benchmark")
            times["total"] = sum(times.values())
        result["verified"] = True
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    result["timings_ms"] = {key: ns / 1_000_000 for key, ns in times.items()}
    return result


def summarize(pairs, fresh_image=False):
    valid = [pair for pair in pairs if pair["baseline"]["verified"] and pair["candidate"]["verified"]]
    summary = {"verified_pairs": len(valid), "complete": len(valid) == len(pairs)}
    if not valid:
        return summary
    summary["timings"] = {}
    for name in valid[0]["baseline"]["timings_ms"]:
        reference = [p["baseline"]["timings_ms"][name] for p in valid]
        candidate = [p["candidate"]["timings_ms"][name] for p in valid]
        a, b = median(reference), median(candidate)
        summary["timings"][name] = {
            "baseline_median_ms": a, "candidate_median_ms": b,
            "overhead_pct": 100 * (b / a - 1) if a > 0 else None,
            "within_5_percent": b <= 1.05 * a if a > 0 and summary["complete"] else None,
            "median_paired_overhead_pct": median(100 * (y / x - 1) for x, y in zip(reference, candidate))
            if min(reference) > 0 else None,
        }
    for side in ("baseline", "candidate"):
        summary[side] = {
            key: median(p[side][key] for p in valid)
            for key in ("logical_bytes", "file_blocks_bytes")
        }
    if "backend_delta_bytes" in valid[0]["candidate"]:
        deltas = [p["candidate"]["backend_delta_bytes"] for p in valid]
        summary["candidate"]["backend_delta_bytes"] = median(deltas)
        # The image can retain and reuse old blocks even after cleanup. A tiny
        # positive change in allocation can otherwise imply enormous savings.
        first = valid[0]
        physical = first["candidate"]["after_bytes"]
        if fresh_image and summary["complete"] and physical > 0:
            logical = first["candidate"]["logical_bytes"]
            baseline = first["baseline"]["file_blocks_bytes"]
            summary["fresh_image"] = dict(
                round=1, backend_end_bytes=physical, logical_bytes=logical,
                baseline_stat_allocated_bytes=baseline,
                logical_per_backend_byte=logical / physical,
                apfs_allocated_per_backend_byte=baseline / physical)
    return summary


def benchmark(args):
    devices = {key: getattr(args, key).stat().st_dev for key in ("baseline", "candidate")}
    output = {
        "schema": 2, "quick": args.quick, "rounds": args.rounds, "seed": args.seed,
        "fresh_image": args.fresh_image,
        "environment": {
            "os": platform.system(), "release": platform.release(), "machine": platform.machine(),
            "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
            "same_device": devices["baseline"] == devices["candidate"],
            "usage_command": bool(args.usage_command),
        },
        "workloads": {},
    }
    for workload in args.workloads:
        run = make_workload(workload, args.seed, args.quick)
        pairs = []
        for index in range(args.rounds):
            order = ["baseline", "candidate"] if index % 2 == 0 else ["candidate", "baseline"]
            pair = {"round": index + 1, "order": order}
            for side in order:
                hook = args.usage_command if side == "candidate" else None
                pair[side] = sample(getattr(args, side), run, hook, devices[side])
            pairs.append(pair)
        output["workloads"][workload] = {"samples": pairs, "summary": summarize(pairs, args.fresh_image)}
    output["verified"] = all(item["summary"]["complete"] for item in output["workloads"].values())
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True, help="Existing native reference directory")
    parser.add_argument("--candidate", type=Path, required=True, help="Existing mounted directory to evaluate")
    parser.add_argument("--require-distinct-device", action="store_true",
                        help="Reject a missing mount that would compare the same filesystem twice")
    parser.add_argument("--rounds", type=int, default=5, help="Alternating baseline and candidate pairs")
    parser.add_argument("--quick", action="store_true", help="Use small smoke-test fixtures")
    parser.add_argument("--seed", type=int, default=1729)
    parser.add_argument("--workloads", default=",".join(WORKLOADS), help="Comma-separated " + ", ".join(WORKLOADS))
    parser.add_argument("--usage-command", type=shlex.split, help="Candidate byte counter, optional {path} placeholder")
    parser.add_argument("--fresh-image", action="store_true",
                        help="Report first-round ratios using the entire allocation of a dedicated new image")
    parser.add_argument("--output", type=Path, help="Write to a new JSON file instead of standard output")
    args = parser.parse_args()
    args.baseline, args.candidate = args.baseline.absolute(), args.candidate.absolute()
    args.workloads = args.workloads.split(",")
    if not all(folder.is_dir() for folder in (args.baseline, args.candidate)):
        parser.error("Both directories must exist")
    if args.require_distinct_device and args.baseline.stat().st_dev == args.candidate.stat().st_dev:
        parser.error("Both directories are on the same device")
    if args.rounds < 1:
        parser.error("Specify at least one round")
    if not set(args.workloads).issubset(WORKLOADS) or len(set(args.workloads)) != len(args.workloads):
        parser.error("Specify each requested workload once")
    if args.usage_command == []:
        parser.error("Usage command cannot be empty")
    if args.fresh_image and (not args.usage_command or len(args.workloads) != 1):
        parser.error("--fresh-image needs --usage-command and a single workload on a new image")
    if args.output and args.output.exists():
        parser.error("Choose a new output file")
    result = benchmark(args)
    encoded = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        with args.output.open("x", encoding="utf-8") as out:
            out.write(encoded)
    else:
        sys.stdout.write(encoded)
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
