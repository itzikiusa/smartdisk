#!/usr/bin/env python3
"""Paired, local-only compiler workload on two existing writable directories."""

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
import platform
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from statistics import median

sys.dont_write_bytecode = True
from fixtures import FIXTURES, checkout, make_volume_barrier, registry_for, toolchain
sys.path.append(str(Path(__file__).resolve().parents[1] / "real"))
from apfs_usage import Allocation

SIDES = ("baseline", "candidate")
PHASES = ("cold", "edit", "unchanged", "switch_new", "switch_back")


def measure_tree(root):
    seen = set()
    files_count = logical = links = 0
    allocation = Allocation()

    def fail(error):
        raise error

    for base, _, files in os.walk(root, onerror=fail):
        for name in files:
            path = os.path.join(base, name)
            entry = os.lstat(path)
            if not stat.S_ISREG(entry.st_mode):
                continue
            if entry.st_nlink > 1:
                identity = (entry.st_dev, entry.st_ino)
                if identity in seen:
                    links += 1
                    continue
                seen.add(identity)
            files_count += 1
            logical += entry.st_size
            allocation.visit(path, entry)
    return dict(files=files_count, logical_bytes=logical, additional_hard_links=links, **allocation.fields())


def backend_bytes(command, root):
    if callable(command):
        return command(root)
    argv = [part.replace("{path}", str(root)) for part in shlex.split(command)]
    answer = json.loads(subprocess.check_output(argv, text=True))
    value = answer.get("physical_bytes") if isinstance(answer, dict) else answer
    if type(value) is not int or value < 0:
        raise ValueError("usage command must return a nonnegative integer or JSON physical_bytes")
    return value


def run_side(args, language, tools, side, registry, device, *, retain_outputs=False):
    if getattr(args, side).stat().st_dev != device:
        raise RuntimeError(f"{side} filesystem changed before fixture creation")
    with ExitStack() as stack:
        def scratch(parent, prefix):
            return Path(stack.enter_context(tempfile.TemporaryDirectory(dir=parent, prefix=prefix)))

        # A disposable mounted comparison owns the enclosing volume and
        # measures block reuse at offline Verify. Keep the files until then.
        # Standalone runs continue to clean up only their scratch directory.
        parent = getattr(args, side)
        root = (Path(tempfile.mkdtemp(dir=parent, prefix="smartdisk-build-")) if retain_outputs
                else scratch(parent, "smartdisk-build-"))
        # Walk the common measured root exactly once per checkpoint. This avoids
        # double counting a shared Go cache or hard links between Cargo directories.
        outputs = None if args.placement == "workspace" else root
        workspace = scratch(args.baseline, "smartdisk-sources-") if outputs else root
        barrier = make_volume_barrier(device) if args.sync_volume else None
        if barrier:
            barrier(root)
        usage = args.usage_command if side == "candidate" else None
        initial = backend_bytes(usage, root) if usage else None

        def footprint():
            if root.stat().st_dev != device:
                raise RuntimeError(f"{side} filesystem changed during the workload")
            sizes = measure_tree(root)
            if usage:
                size = backend_bytes(usage, root)
                sizes.update(backend_start_bytes=initial, backend_end_bytes=size, backend_delta_bytes=size - initial)
            return sizes

        first = checkout(workspace, "checkout-a", language, tools, args, registry, "A00000", outputs)
        samples = {phase: [] for phase in PHASES}
        if barrier:
            barrier(first.outputs)  # Exclude fixture setup from the timed flush.
        samples["cold"].append(first.build(barrier=barrier))
        for i in range(args.edits):
            samples["edit"].append(first.build("A%05d" % (i + 1), barrier=barrier))
            samples["unchanged"].append(first.build(barrier=barrier))
        single = footprint()
        second = checkout(workspace, "checkout-b", language, tools, args, registry, "B00000", outputs)
        if barrier:
            barrier(second.outputs)
        samples["switch_new"].append(second.build(barrier=barrier))
        samples["switch_back"].append(first.build(barrier=barrier))
        return dict(samples=samples, one_checkout=single, two_checkouts=footprint())


def timing_summary(rounds, phase, metric):
    by_side = {side: [sample[metric] for pair in rounds for sample in pair[side]["samples"][phase]]
               for side in SIDES}
    baseline, candidate = map(median, (by_side["baseline"], by_side["candidate"]))
    delta = 100 * (candidate / baseline - 1)
    paired = median(100 * (b / a - 1) for a, b in zip(by_side["baseline"], by_side["candidate"]))
    return dict(samples_per_side=len(by_side["baseline"]), baseline_ms=baseline,
                candidate_ms=candidate, median_delta_percent=delta,
                median_paired_delta_percent=paired, within_5_percent=candidate * 100 <= baseline * 105)


def summarize(rounds, fresh_image=False):
    result = {phase: timing_summary(rounds, phase, "edit_and_build_ms") for phase in PHASES}
    if "sync_ms" in rounds[0]["baseline"]["samples"]["cold"][0]:
        result["with_sync"] = {phase: timing_summary(rounds, phase, "edit_build_sync_ms") for phase in PHASES}
        for phase in PHASES:
            for side in SIDES:
                result["with_sync"][phase][side + "_sync_ms"] = median(
                    sample["sync_ms"] for pair in rounds for sample in pair[side]["samples"][phase])
    for key in ("one_checkout", "two_checkouts"):
        size = {}
        for side in SIDES:
            for field in ("logical_bytes", "stat_allocated_bytes"):
                size[side + "_" + field] = median(r[side][key][field] for r in rounds)
        first = rounds[0]["candidate"][key]
        if "backend_end_bytes" in first:
            for field in ("backend_start_bytes", "backend_end_bytes", "backend_delta_bytes"):
                size["candidate_" + field] = median(r["candidate"][key][field] for r in rounds)
            # Later trials reuse the backing image, even if the fixture and caches are fresh.
            # Only the first pair on a dedicated new image supports a storage ratio.
            if fresh_image and first["backend_end_bytes"] > 0:
                physical = first["backend_end_bytes"]
                native = rounds[0]["baseline"][key]
                baseline = native.get("apfs_unique_bytes", native["stat_allocated_bytes"])
                size["fresh_image"] = dict(
                    round=1, backend_end_bytes=physical, logical_bytes=first["logical_bytes"],
                    baseline_stat_allocated_bytes=native["stat_allocated_bytes"], baseline_apfs_bytes=baseline,
                    logical_per_backend_byte=first["logical_bytes"] / physical,
                    apfs_allocated_per_backend_byte=baseline / physical)
        result[key] = size
    return result


def benchmark(args):
    devices = {side: getattr(args, side).stat().st_dev for side in SIDES}
    data = dict(schema=2, machine=platform.machine(), system=platform.system(), os_version=platform.mac_ver()[0],
                jobs=args.jobs, edits=args.edits, rust_profile=args.rust_profile, git_worktrees=args.git_worktrees,
                sync_volume=args.sync_volume, placement=args.placement, fresh_image=args.fresh_image,
                same_device=devices["baseline"] == devices["candidate"],
                measured_backend=bool(args.usage_command), versions={}, workloads={},
                fixtures={p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                          for p in sorted(FIXTURES.iterdir()) if p.is_file()})
    languages = ("rust", "go") if args.language == "both" else (args.language,)
    for language in languages:
        rounds = []
        try:
            tools = toolchain(language, data["versions"])
            with registry_for(args, language, tools) as registry:
                for i in range(args.rounds):
                    order = SIDES[::-1] if i % 2 else SIDES
                    pair = dict(order=order)
                    rounds.append(pair)
                    for side in order:
                        print(f"{language} {i + 1}/{args.rounds} {side}", file=sys.stderr, flush=True)
                        pair[side] = run_side(args, language, tools, side, registry, devices[side])
            data["workloads"][language] = dict(rounds=rounds, summary=summarize(rounds, args.fresh_image))
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            # Never summarize incomplete pairs.
            data["workloads"][language] = dict(rounds=rounds, error=f"{type(exc).__name__}: {exc}")
            data["verified"] = False
            return data
    data["verified"] = True
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--sync-volume", action="store_true",
                        help="macOS only. Also time a volume-wide WAIT and FULLSYNC after each build")
    parser.add_argument("--require-distinct-device", action="store_true",
                        help="reject an unmounted candidate on the same filesystem as the baseline")
    parser.add_argument("--usage-command", "--measure", help="backend usage command with optional {path}")
    parser.add_argument("--fresh-image", action="store_true",
                        help="dedicated new image, report storage ratios for the first pair using total end bytes")
    parser.add_argument("--language", choices=("rust", "go", "both"), default="both")
    parser.add_argument("--placement", choices=("workspace", "outputs", "runner"), default="workspace",
                        help="workspace moves all files, outputs moves private outputs, runner mirrors VolumeCLI")
    parser.add_argument("--git-worktrees", action="store_true", help="create temporary linked Git worktrees")
    parser.add_argument("--rust-profile", choices=("small", "medium"), default="small",
                        help="medium requires the 28 locked crates in the local sparse cache")
    parser.add_argument("--jobs", type=int, choices=range(1, 9), default=2)
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--edits", type=int, default=5)
    parser.add_argument("--quick", action="store_true", help="smoke test with one pair and one edit")
    parser.add_argument("--output", type=Path, help="write JSON to a new file instead of stdout")
    args = parser.parse_args()
    if args.quick:
        args.rounds = args.edits = 1
    if min(args.rounds, args.edits) < 1:
        parser.error("rounds and edits must be positive")
    if args.output and args.output.exists():
        parser.error("output file already exists")
    for side in SIDES:
        path = getattr(args, side).resolve()
        if not path.is_dir():
            parser.error(f"{side} must be an existing directory")
        setattr(args, side, path)
    if args.sync_volume and sys.platform != "darwin":
        parser.error("--sync-volume requires macOS")
    if args.sync_volume:
        print("Volume-wide sync enabled on both filesystems. Unrelated pending writes may affect results.",
              file=sys.stderr, flush=True)
    if args.require_distinct_device and args.baseline.stat().st_dev == args.candidate.stat().st_dev:
        parser.error("both directories are on the same filesystem")
    if args.fresh_image and (not args.usage_command or args.language == "both"):
        parser.error("--fresh-image needs --usage-command and a single --language rust or --language go")
    if args.usage_command is not None:
        try:
            if not shlex.split(args.usage_command):
                parser.error("usage command cannot be empty")
        except ValueError as exc:
            parser.error(f"invalid usage command: {exc}")
    report = benchmark(args)
    result = json.dumps(report, indent=2, sort_keys=True, allow_nan=False)
    if args.output:
        with args.output.open("x") as output:
            print(result, file=output)
    else:
        print(result)
    return 0 if report["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
