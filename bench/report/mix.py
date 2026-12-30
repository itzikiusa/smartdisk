"""Whole-drive estimates from matched allocation measurements in the report."""
from math import isfinite


GB = 10**9
MAX_BYTES = 2**53 - 1  # Same exact integer range as the interactive version.
STAGES = {"built": "First build", "edited": "After edits and restore", "tested": "After tests",
          "trees": "Independent checkouts"}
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


def checkouts(data):
    """Use one complete, matched run. Never combine different engines' best results."""
    groups = data.get("performance", {}).get("trees", {}).get("groups", [])
    return next((g for g in groups if {"blood", "rust", "native"} <= g["sides"].keys()), None)


def cache_options(data):
    """Use the complete paired placement trials. Each engine has its own native control."""
    pairs = {}
    for trial in data.get("performance", {}).get("commands", []):
        cases = {row["mode"]: row for row in trial["cases"]}
        if "active" not in cases:
            continue
        config = trial["config"]
        cohort = tuple(trial.get(k) for k in ("variant", "edits", "edit_mode", "jobs",
                                               "incremental", "rustc", "strip", "system", "machine"))
        profile = (config["codec"], config["block_bytes"], config["shared_blocks"])
        for mode, title in (("package", "Native binary"), ("active", "Native binary and incremental files")):
            if mode not in cases:
                continue
            schedule = "shared control" if trial.get("shared_control") else trial["edit_order"]
            controls = pairs.setdefault((cohort, profile, tuple(cases), title, schedule), {})
            engine = config["engine"]
            if engine in controls:
                raise ValueError("ambiguous matched cache measurements")
            controls[engine] = dict(host=cases[mode]["edited"]["host_bytes"],
                                    base=cases["native"]["edited"]["host_bytes"])
    placements = {}
    for (_, profile, _, title, order), controls in pairs.items():
        if controls.keys() != {"blood", "rust"}:
            continue
        codec, size, sharing = profile
        label = f'{title} · {order} · {codec.upper()} {size // 1024} KiB'
        if not sharing:
            label += " · sharing off"
        placements[f"placement-{len(placements)}"] = dict(label=label, sides=controls)
    options = dict(placements=placements)
    native = data.get("native_apfs")
    if native:
        # A separate fixed reference. The selector for a mounted configuration
        # cannot change this row. Pool sizes, never choose the best repeat.
        cargo = [case["storage"]["restored"] for case in native["cargo"]]
        go = native["go"]["storage"]["final"]
        options["apfs"] = dict(cargo=dict(host=sum(c["packed_bytes"] for c in cargo),
                                           base=sum(c["native_bytes"] for c in cargo)),
                               go=dict(host=go["packed_bytes"], base=go["native_bytes"]))
    return options


def plan(data, drive=1000, rust=180, go=40, stage="tested", goal=2, go_basis=None):
    """Inputs and returned allocations are decimal GB. Do boundary checks in bytes."""
    drive, rust, go = map(byte_count, (drive, rust, go))
    profile = data.get("go_tools", {})
    options = {"tools": profile.get("cases", {})}
    options.update({f"alternative-{i}": row["cases"] for i, row in enumerate(profile.get("alternatives", []))})
    if go_basis is None:
        go_basis = "tools" if options["tools"] else "fixture"
    extras = data.get("cache_options", {})
    placement = extras.get("placements", {}).get(stage)
    if (not drive or rust + go > drive or (stage not in STAGES and not placement) or goal not in GOALS
            or go_basis != "fixture" and go_basis not in options):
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
    trees = (checkouts(data) or {}).get("sides", {})
    def record(engine, cargo, shared):
        used = native + cargo + shared
        if not isfinite(used) or used <= 0:
            raise ValueError("invalid projected host allocation")
        summary[engine] = dict(cargo=cargo / GB, go=shared / GB, used=used / GB, saved=(drive - used) / GB,
                               ratio=drive / used, meets=used <= limit)

    for engine in ("blood", "rust"):
        if placement:
            row = placement["sides"][engine]
            cargo = project(rust, row["host"], row["base"])
        elif stage == "trees":
            cargo = project(rust, trees.get(engine, {}).get("host_bytes"), trees.get("native", {}).get("host_bytes"))
        else:
            cargo = project(rust, otto.get(engine, {}).get("stages", {}).get(stage, {}).get("physical_bytes"),
                            base.get("apfs_unique_bytes", base.get("stat_allocated_bytes")))
        if go_basis in options:
            tools = options[go_basis]
            shared = project(go, tools.get(engine, {}).get("host"), tools.get("native", {}).get("host"))
        else:
            shared = project(go, cache.get(engine, {}).get("physical_bytes"),
                             cache.get("native", {}).get("allocated_bytes"))
        record(engine, cargo, shared)
    if "apfs" in extras:
        c, g = extras["apfs"]["cargo"], extras["apfs"]["go"]
        record("apfs", project(rust, c["host"], c["base"]), project(go, g["host"], g["base"]))
    return summary


def markdown(data):
    group = checkouts(data)
    basis = ("Go standard library and tools cache" if data.get("go_tools", {}).get("cases")
             else "shared Go cache fixture")
    scenarios = [(70, "tested"), (150, "tested"), (180, "built"), (180, "edited"), (180, "tested")]
    placements = data.get("cache_options", {}).get("placements", {})
    labels = {**STAGES, **{k: row["label"] for k, row in placements.items()}}
    scenarios.extend((180, key) for key in placements)
    sharing = "Each single-checkout estimate assumes no extra sharing across checkouts."
    if group:
        scenarios.extend((n, "trees") for n in (70, 150, 180))
        sharing += (f' Independent checkout estimates retain the measured sharing across {group["trees"]} '
                    "builds of one revision with distinct tags. Different revisions can share less.")
    lines = [
        "## How much could a full 1 TB drive save?", "",
        "These are estimates for a full 1,000 GB drive. Each row includes 40 GB of Go cache and the "
        "listed Rust build outputs, measured in native APFS allocation. All other files keep their original "
        "size. Each estimate scales the measured host allocation per native byte from the full Otto build "
        f"and the separate {basis}. The Go measurement stays fixed across Rust stages.", "",
        "| Rust outputs | Otto stage | Engine | Unchanged | Total used | Saved | Drive ratio |",
        "| ---: | --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for rust, stage in scenarios:
        result = plan(data, rust=rust, stage=stage)
        for engine in ("blood", "rust"):
            row = result[engine]
            lines.append(f'| {rust} GB | {labels[stage]} | {engine.capitalize()} | {result["native"]:.0f} GB '
                         f'| {row["used"]:,.2f} GB | {row["saved"]:,.2f} GB | {row["ratio"]:.3f}× |')
    default = plan(data)
    if placements:
        sharing += (" Native binary rows include the files kept on the host and the compressed volume "
                    "after edits and restoration. Each uses its own matched control.")
    if "apfs" in default:
        lines += ["", "### One-time APFS compression", "",
                  "This alternative uses the combined Cargo allocations after restoring the source across all "
                  "one-time trials, plus the median Go tools cache after readback. It excludes the initial "
                  "uncompressed copies and temporary space. New writes can use ordinary storage.", "",
                  "| Rust inputs | Rust after | Go after | Total used | Saved | Drive ratio |",
                  "| ---: | ---: | ---: | ---: | ---: | ---: |"]
        for rust in (70, 150, 180):
            row = plan(data, rust=rust)["apfs"]
            lines.append(f'| {rust} GB | {row["cargo"]:.2f} GB | {row["go"]:.2f} GB | {row["used"]:.2f} GB '
                         f'| {row["saved"]:.2f} GB | {row["ratio"]:.3f}× |')
    thresholds = [f'{plan(data, goal=goal)["limit"]:g} GB for {goal}×' for goal in GOALS]
    lines += [
        "",
        "The drive ratio divides the original allocation by total projected use. It represents effective "
        "capacity only while the proportions, file contents, sharing and storage overhead stay comparable. "
        f"{sharing} Negative savings mean the data would exceed "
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
