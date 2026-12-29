"""Whole-drive estimates from matched allocation measurements in the report."""
from math import isfinite


GB = 10**9
MAX_BYTES = 2**53 - 1  # Same exact integer range as the interactive version.
STAGES = {"built": "First build", "edited": "After edits and restore", "tested": "After tests"}
GOALS = (2, 4, 10, 100)


def byte_count(gb):
    if type(gb) not in (int, float) or not 0 <= gb <= MAX_BYTES / GB:
        raise ValueError("invalid capacity in GB")
    size = round(gb * GB)
    if size > MAX_BYTES or size / GB != gb:
        raise ValueError("capacity must resolve to whole bytes")
    return size


def project(size, host, native):
    if not size:
        return 0
    if not all(type(x) in (int, float) and isfinite(x) and x > 0 for x in (host, native)):
        raise ValueError("missing storage measurement")
    return size * (host / native)


def plan(data, drive=1000, rust=180, go=40, stage="tested", goal=2):
    """Inputs and returned allocations are decimal GB. Do boundary checks in bytes."""
    drive, rust, go = map(byte_count, (drive, rust, go))
    if not drive or rust + go > drive or stage not in STAGES or goal not in GOALS:
        raise ValueError("invalid mix, stage or capacity goal")
    native = drive - rust - go
    limit = drive / goal
    budget = limit - native
    # The untouched fraction stays constant as the mix grows. Equality with
    # the limit would leave no room at all for a nonempty compressed store.
    summary = dict(native=native / GB, fraction=native / drive, cap=drive / native if native else None,
                   limit=limit / GB, required=(rust + go) / budget if budget > 0 else None)
    workloads = data.get("workloads", {})
    otto = workloads.get("otto", {})
    cache = workloads.get("go", {})
    base = otto.get("native", {}).get("stages", {}).get(stage, {})
    for engine in ("blood", "rust"):
        cargo = project(rust, otto.get(engine, {}).get("stages", {}).get(stage, {}).get("physical_bytes"),
                        base.get("apfs_unique_bytes", base.get("stat_allocated_bytes")))
        shared = project(go, cache.get(engine, {}).get("physical_bytes"),
                         cache.get("native", {}).get("allocated_bytes"))
        used = native + cargo + shared
        if not isfinite(used) or used <= 0:
            raise ValueError("invalid projected host allocation")
        summary[engine] = dict(cargo=cargo / GB, go=shared / GB, used=used / GB, saved=(drive - used) / GB,
                               ratio=drive / used, meets=used <= limit)
    return summary


def markdown(data):
    lines = [
        "## How much could a full 1 TB drive save?", "",
        "These are estimates for a full 1,000 GB drive. Each row includes 40 GB of Go cache and the "
        "listed Rust build outputs, measured in native APFS allocation. All other files keep their original "
        "size. Each estimate scales the measured host allocation per native byte from the full Otto build "
        "and the separate shared Go cache fixture. The Go measurement stays fixed across Rust stages.", "",
        "| Rust outputs | Otto stage | Engine | Unchanged | Total used | Saved | Drive ratio |",
        "| ---: | --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for rust, stage in ((70, "tested"), (150, "tested"), (180, "built"), (180, "edited"), (180, "tested")):
        result = plan(data, rust=rust, stage=stage)
        for engine in ("blood", "rust"):
            row = result[engine]
            lines.append(f'| {rust} GB | {STAGES[stage]} | {engine.capitalize()} | {result["native"]:.0f} GB '
                         f'| {row["used"]:,.2f} GB | {row["saved"]:,.2f} GB | {row["ratio"]:.3f}× |')
    default = plan(data)
    thresholds = [f'{plan(data, goal=goal)["limit"]:g} GB for {goal}×' for goal in GOALS]
    lines += [
        "",
        "The drive ratio divides the original allocation by total projected use. It represents effective "
        "capacity only while the proportions, file contents, sharing and storage overhead stay comparable. "
        "The model assumes no extra sharing between worktrees. Negative savings mean the data would exceed "
        "the drive’s capacity. APFS clones, snapshots and free-space reserves can change actual savings.", "",
        f'With 180 GB of Rust builds and 40 GB of Go cache, {default["native"]:.0f} GB stays unchanged. '
        f'Even if both caches approached zero bytes, the drive ratio could only approach {default["cap"]:.3f}×. '
        "No finite compression of those caches alone can double this drive’s capacity.", "",
        "On a full 1 TB drive the unchanged allocation must stay below "
        + ", ".join(thresholds[:-1]) + " or " + thresholds[-1] + ". "
        "For a feasible goal, divide the drive size by the goal, then subtract the unchanged allocation. "
        "Divide the original cache allocation by that remaining space to get the minimum combined cache ratio.", "",
    ]
    return lines
