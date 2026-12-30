"""Compare frozen copies of one private build, including checkpoint and process measurements."""
import hashlib
from io import StringIO
import math
import re

from measured import MIB, read, require, table
import attribute
import barriers
import timeline

TRIALS = (
    ("frozenBase", "Control 1", "instrumented", False),
    ("frozenHint", "Read ahead", "instrumented", True),
    ("frozenDirect", "Decode directly", "instrumented-direct", False),
    ("frozenEnd", "Control 2", "instrumented", False),
)
CHECKPOINT = (
    ("frozenWal", "Larger WAL", "instrumented-wal", False),
    ("frozenWalEnd", "Control 3", "instrumented", False),
)
REPEATS = (
    ("frozenAB1", "1 · Original", "instrumented", False),
    ("frozenAB2", "2 · Larger", "instrumented-wal", False),
    ("frozenBA1", "3 · Larger", "instrumented-wal", False),
    ("frozenBA2", "4 · Original", "instrumented", False),
)
PHASES = ("reopened", "edit-0", "warm-0", "edit-1", "warm-1", "restore", "restored")
MEASURE = ("edit-0", "edit-1", "restore")
NAMES = ("First edit", "Next edit", "Restore")


def sec(ns):
    return f"{ns / 1e9:.3f}"


def validate_capture(raw, profile, waits, archive, helper, hinted):
    config = dict(engine="rust", engine_build=archive, codec="lzbitmap", block_bytes=65536, shared_blocks=True)
    require(raw["frozen"] is True and raw["verified"] is True and profile["verified"] is True
            and profile["reconciled"] is True and waits["verified"] is True
            and raw["config"] == profile["config"] == config and raw["helper"] == profile["helper"] == helper
            and re.fullmatch("[a-f0-9]{64}", raw["seed_digest"]) and raw["cargo"] == "1.100.0",
            "different frozen capture, helper, archive or cache settings")
    require(tuple(row["phase"] for row in raw["phases"]) == tuple(row["phase"] for row in waits["phases"])
            == PHASES and tuple(row["phase"] for row in profile["results"]) == MEASURE,
            "incomplete capture schedule")
    previous_end, peak = 0, 0
    for row, costs in zip(raw["phases"], waits["phases"]):
        m = row["metrics"]
        t = costs["totals"]
        a = row["advice"]
        require(row["verified"] is True and not m["errors"] and row["helper_peak"] >= peak
                and row["helper_peak"] > 0 and row["host_bytes"] > 0
                and previous_end <= row["checkpoint_start"] <= row["total_start"] <= row["start"]
                < row["end"] <= row["checkpoint_end"]
                and math.isclose(row["seconds"], (row["end"] - row["start"]) / 1e9)
                and math.isclose(row["total_seconds"], (row["end"] - row["total_start"]) / 1e9)
                and t["commits"] == m["commits"] and t["dirty_bytes"] == m["written_bytes"]
                and 0 <= t["sync_ns"] <= t["commit_ns"] <= m["commit_ns"],
                "invalid time or counter totals")
        previous_end, peak = row["checkpoint_end"], row["helper_peak"]
        if hinted and row["phase"] == "edit-0":
            require(isinstance(a, dict) and not a["errors"]
                    and 0 < a["advised_bytes"] <= a["issued_bytes"] <= 2**30
                    and a["issued_bytes"] == a["budget_bytes"] == 2**30 and a["hints"] == a["ranges"]
                    and 0 < a["files"] <= a["ranges"] and
                    0 < a["elapsed_ns"] <= row["start"] - row["total_start"], "read hints were incomplete")
        else:
            require(a is None and row["total_start"] == row["start"], "unexpected hint cost")
        if row["phase"] not in MEASURE:
            require(row["strip"] is None, "compiler option changed during unchanged build")
        else:
            analysis = profile["results"][MEASURE.index(row["phase"])]
            coverage = analysis["times"]
            require(row["strip"] == "debuginfo" and analysis["metrics"] == m and analysis["advice"] == a
                    and analysis["candidates"] == 1320 and analysis["total_seconds"] == row["total_seconds"]
                    and coverage["phase_ns"] == row["end"] - row["start"]
                    and coverage["sampled_ns"] >= coverage["phase_ns"] * 0.95
                    and coverage["max_gap_ns"] <= 100_000_000 and t["commits"] > 0
                    and t["syncs"] > 0 and t["dirty_bytes"] > 0,
                    "incomplete process coverage, replay or write trace")


def hit_reads(cache, name, phases):
    """Map reads of unchanged builds to the most recent preceding snapshot."""
    warm = max((phases[k] for k in ("warm-0", "warm-1")), key=lambda r: r["metrics"]["read_bytes"])
    for row, snapshot, tag in ((phases["reopened"], "before", "Reopened"),
                               (warm, "edit-" + warm["phase"][-1], "Hit " + str(int(warm["phase"][-1]) + 1))):
        with (cache / "raw/requests.csv").open(encoding="ascii", newline="") as trace, \
                (cache / (snapshot + ".tsv")).open(encoding="utf-8", errors="surrogateescape") as before:
            report = attribute.analyze(trace, before, StringIO(""), row["start"], row["end"])
        reads = report["R"]
        require(report["extents"]["before"] > 0 and not reads["failed_requests"]
                and reads["bytes"] <= row["metrics"]["read_bytes"], "inconsistent unchanged build trace")
        values = [reads["bytes"], *(reads["classes"][k]["bytes"] for k in (".rlib", ".rmeta", ".o")),
                  reads["unknown_bytes"]]
        yield [name, tag, f'{row["seconds"]:.3f}', *[f"{b/1e6:.1f}" for b in values]]


def verified_trial(root, archives, trial):
    key, _, folder, hinted = trial
    cache = root / ("edit-" + key)
    raw = read(cache, "phases")
    profile = read(root, key + "-analysis")
    helper = hashlib.sha256((root / folder / "volume").read_bytes()).hexdigest()
    with (cache / "raw/barriers.csv").open(encoding="ascii", newline="") as f:
        joined = barriers.report(f, raw)
    require(joined == read(root, key + "-barriers"), "barrier data changed")
    validate_capture(raw, profile, joined, archives["rust"], helper, hinted)
    return cache, raw, profile, joined


def exclusions(root, archives):
    """Show elapsed times even when sampling gaps disqualify process attribution."""
    reference = read(root / "edit-frozenBase", "phases")
    rows = []
    for key, label, folder, _ in TRIALS + CHECKPOINT + REPEATS:
        for attempt in sorted(root.glob("invalid-" + key + "-*")):
            require(attempt.is_dir() and not attempt.is_symlink(), "unexpected excluded run")
            cache = attempt / ("edit-" + key)
            raw = read(cache, "phases")
            helper = hashlib.sha256((root / folder / "volume").read_bytes()).hexdigest()
            require(raw["seed_digest"] == reference["seed_digest"] and raw["config"] == reference["config"]
                    and raw["config"]["engine_build"] == archives["rust"] and raw["helper"] == helper
                    and raw["verified"] is True and raw["frozen"] is True and raw["cargo"] == "1.100.0"
                    and tuple(r["phase"] for r in raw["phases"]) == PHASES, "unverified excluded trial")
            with (cache / "raw/barriers.csv").open(encoding="ascii", newline="") as f:
                checks = barriers.report(f, raw)
                require(checks == read(attempt, key + "-barriers"), "barriers changed")
            sync_ns = sum(r["totals"]["sync_ns"] for r in checks["phases"] if r["phase"] in MEASURE)
            gaps, wall, total = [], [], 0
            for row in raw["phases"]:
                name = row["phase"]
                if name not in MEASURE:
                    continue
                with (cache / (name + ".csv")).open() as proc, (cache / "raw/requests.csv").open() as trace:
                    stats = timeline.summarize(proc, trace, row["start"], row["end"])
                require(row["total_start"] <= row["start"] < row["end"] <= row["checkpoint_end"]
                        and not stats["requests"]["errors"], "invalid excluded capture")
                gaps.append(stats["max_gap_ns"])
                wall.append(sec(row["end"] - row["total_start"]))
                total += row["checkpoint_end"] - row["total_start"]
            require(max(gaps) > 100_000_000, "excluded capture met the sampling gap limit")
            rows.append([label, *wall, sec(total), sec(sync_ns), NAMES[gaps.index(max(gaps))],
                         f"{max(gaps)/1e6:.2f}"])
    if not rows:
        return []
    return [table("Which runs were repeated?",
                  ["Setting", "Edit 1 s", "Edit 2 s", "Restore s", "With flush s", "Sync s", "Gap in", "Gap ms"],
                  rows, "These attempts passed file verification. Each had a process sampling gap above the "
                  "100 ms limit, so the profiling comparisons exclude them. Command, checkpoint and sync clocks "
                  "were independent of the sampler. Slow attempts are shown here to make variability visible.")]


def journal_effect(pairs):
    """Report both directions of the timing comparison, always relative to the original."""
    require(len(pairs) == 4 and all(total > 0 and size > 0 for total, size in pairs),
            "journal comparison requires two complete pairs")
    original, larger, larger_first, original_last = pairs
    forward = 100 * (larger[0] / original[0] - 1)
    reverse = 100 * (larger_first[0] / original_last[0] - 1)
    return (f"The larger journal changed total wait by {forward:+.1f}% when tested second "
            f"and {reverse:+.1f}% when tested first. Its highest observed allocation was "
            f"{max(larger[1], larger_first[1])/MIB:.1f} MiB, compared with "
            f"{max(original[1], original_last[1])/MIB:.1f} MiB for the original. "
            "Two pairs cannot establish a reliable speedup. Both apps keep the original setting. ")


def repeat_journal(root, archives, *, completed=len(REPEATS)):
    require(type(completed) is int and 1 <= completed <= len(REPEATS), "incomplete trial sequence")
    reference = read(root / "edit-frozenBase", "phases")
    rows, pairs = [], []
    previous_end = 0
    for trial in REPEATS[:completed]:
        cache, raw, profile, joined = verified_trial(root, archives, trial)
        require(raw["seed_digest"] == reference["seed_digest"], "journal test used a different image")
        require(raw["phases"][0]["checkpoint_start"] >= previous_end,
                "overlapping or out-of-order journal trials")
        previous_end = raw["phases"][-1]["checkpoint_end"]
        phases = {r["phase"]: r for r in raw["phases"]}
        sync_ns = sum(r["totals"]["sync_ns"] for r in joined["phases"] if r["phase"] in MEASURE)
        peak, logical, samples, wait, flush = 0, 0, 0, 0, 0
        for point in profile["results"]:
            name = point["phase"]
            row = phases[name]
            with (cache / (name + ".csv")).open() as proc, (cache / (name + "-journal.csv")).open() as wal:
                jr = timeline.journal(proc, wal, row["start"], row["end"])
            require(jr["samples"] == point["times"]["samples"] and min(jr["logical"], jr["allocated"]) > 0,
                    "journal or process capture incomplete")
            peak = max(peak, jr["allocated"])
            logical = max(logical, jr["logical"])
            samples += jr["samples"]
            wait += row["end"] - row["total_start"]
            flush += row["checkpoint_end"] - row["end"]
        pairs.append((wait + flush, peak))
        rows.append([trial[1], sec(wait), sec(flush), sec(wait + flush), sec(sync_ns),
                     f"{logical/MIB:.1f}", f"{peak/MIB:.1f}", f"{samples:,}"])
    note = ("Each run starts with the same closed image. The automatic checkpoint thresholds are "
            "4,096 and 65,536 pages. Cargo time covers two edits and a restoration. Flush adds sampler "
            "shutdown and the checkpoint after each command. Sync measures storage waits inside COMMIT "
            "and overlaps total time. Journal length and allocation are sampled on process sweeps started "
            "during the command, before the closing checkpoint. The target interval is 10 ms. "
            "Peaks are lower bounds and may occur at different times.")
    if completed < len(REPEATS):
        note = "Only verified runs are shown while the remaining trials finish. " + note
    else:
        note = journal_effect(pairs) + note
    return [table("Repeat check · time and temporary journal space",
                  ["Order", "Cargo s", "Flush s", "Total s", "Sync s", "Size MiB", "Allocated MiB", "Samples"],
                  rows, note)]


def compare(root, archives, trials=TRIALS, *, preview=False):
    full = TRIALS + CHECKPOINT
    require(trials in (TRIALS, full) or (preview and trials and trials == full[:len(trials)]),
            "invalid experiment sequence")
    rows, io, waits, complete, tools, hits = [], [], [], [], [], []
    seeds = set()
    info = None
    for trial in trials:
        _, name, _, hinted = trial
        cache, raw, profile, joined = verified_trial(root, archives, trial)
        seeds.add(raw["seed_digest"])
        phases = {r["phase"]: r for r in raw["phases"]}
        hits.extend(hit_reads(cache, name, phases))
        timed = [phases[k] for k in MEASURE]
        commits = {r["phase"]: r for r in joined["phases"]}
        to_flush = [(r["checkpoint_end"] - r["total_start"]) / 1e9 for r in timed]
        totals = [commits[k]["totals"] for k in MEASURE]
        samples = [r["times"] for r in profile["results"][:2]]
        durations = [sec(t["overlap"][k]["active_ns"]) if k in t["overlap"] else "—"
                     for t in samples for k in ("rustc", "ld", "rust-objcopy")]
        tools.append([name, *durations, f'{max(t["max_gap_ns"] for t in samples)/1e6:.2f}'])
        complete.append([name, *[f"{duration:.3f}" for duration in to_flush],
                         f"{sum(to_flush):.3f}", sec(sum(t["sync_ns"] for t in totals)),
                         sec(sum(t["by_file_ns"]["main"] for t in totals)),
                         sec(sum(t["by_file_ns"]["wal"] for t in totals))])
        first = timed[0]
        if hinted:
            advice = first["advice"]
            info = (f'Read ahead issued {advice["hints"]:,} hints across {advice["files"]:,} libraries, '
                    f'covering {advice["advised_bytes"]/MIB:,.1f} MiB. Accepted hints do not guarantee a cache hit.')
        rows.append([name, *[f'{r["total_seconds"]:.3f}' for r in timed],
                     sec(first["start"] - first["total_start"]),
                     f'{sum(phases[k]["seconds"] for k in ("warm-0","warm-1")):.3f}',
                     f'{max(r["helper_peak"] for r in timed)/MIB:,.1f}'])
        for label, row in zip(NAMES, timed):
            m = row["metrics"]
            costs = commits[row["phase"]]
            t = costs["totals"]
            auto = costs["by_source"]["auto"]["commits"]
            sync = costs["by_source"]["sync"]["commits"]
            io.append([name + " · " + label, f'{m["read_bytes"]/1e9:.3f}', f'{m["written_bytes"]/1e9:.3f}',
                       f'{(m["user_cpu_us"] + m["system_cpu_us"])/1e6:.2f}', sec(m["read_ns"]),
                       sec(m["encode_ns"]), sec(m["commit_ns"]), sec(row["checkpoint_end"] - row["end"])])
            waits.append([name + " · " + label, t["commits"], f"{auto} / {sync}", sec(t["commit_ns"]),
                          f'{t["median_ns"]/1e6:.2f}', f'{t["p95_ns"]/1e6:.2f}', t["syncs"],
                          sec(t["by_file_ns"]["wal"]), sec(t["by_file_ns"]["main"])])
    require(len(seeds) == 1, "different frozen inputs")
    if preview:
        info = "Only completed rows are shown. The comparison is still running. " + (info or "")
    else:
        require(info and trials[0][2:] == trials[-1][2:] == ("instrumented", False), "missing controls")
    policy = ""
    if any(rec[0] == "frozenWal" for rec in trials):
        policy = (" The larger WAL experiment triggers automatic checkpoints after 65,536 pages instead of "
                  "4,096. It can use more temporary space. Full synchronization and manual checkpoints remain "
                  "enabled. The original setting is unchanged in both apps.")
    return [
        table("Editing identical copies of a compressed build",
              ["Experiment", "First edit s", "Next edit s", "Restore s", "Hint cost s", "Two hits s", "Peak MiB"],
              rows, "Instrumented Rust helper with all Cargo build outputs on a 64 KiB LZBitmap volume. "
              "Source and registry stayed native. Each run cloned the same closed image. The preserved "
              "seed database had the same digest before and after each run. Each row is one run. "
              "The first edit includes the hint cost where applicable. " + info +
              " Peak is the maximum helper RSS through restoration. These experimental helpers are separate from "
              "the distributed apps. Differences between controls illustrate timing variability. "
              "A run is repeated if any gap between process samples exceeds 100 ms during an edit or restore."),
        table("Wait through the closing checkpoint",
              ["Experiment", "First edit s", "Next edit s", "Restore s", "Total s", "Sync s", "DB s", "WAL s"],
              complete, "Includes any advice, compilation, sampler shutdown and a full checkpoint after each "
              "command. Total covers the two edits and restoration. Sync counts time waiting for storage within "
              "SQLite COMMIT, split between the main database and its write-ahead log. These intervals overlap "
              "the command and checkpoint." + policy),
        table("Where each edit spent time",
              ["Run", "Compiler 1 s", "Linker 1 s", "Strip 1 s", "Compiler 2 s", "Linker 2 s", "Strip 2 s",
               "Max gap ms"], tools,
              "Sampled seconds when the compiler, linker or symbol stripper was the innermost active tool. "
              "These stages include waits. Unobserved time, other processes, starting the read-ahead advisor "
              "and the closing checkpoint are outside these columns. The last column gives the largest "
              "gap between process samples across the two edits."),
        table("Reads when no source changed",
              ["Run", "Build", "Time s", "Read MB", ".rlib MB", ".rmeta MB", ".o MB", "Unknown MB"],
              hits, "After reopening the image and for the unchanged build with more reads through its "
              "closing checkpoint. Ties show the first hit. Columns include only requests starting during "
              "the command. "
              "Only selected file types are shown. Unknown includes unmapped or ambiguous ranges. "
              "These estimates use the preceding file map. Filesystem read ahead can fetch adjacent data "
              "even when the compiler never requests a file."),
        table("What changed in the volume helper",
              ["Run", "Read GB", "Write GB", "CPU s", "Read s", "Encode s", "Commit s", "After exit s"],
              io, "Includes both the command and checkpoint writes. The final column measures from Cargo exit "
              "through sampler exit and the closing checkpoint. These timers overlap and cannot be added. "
              "Encode includes record handling. Commit includes manifest work and SQLite’s transaction."),
        table("How often SQLite waited for storage",
              ["Run", "Commits", "Auto / sync", "COMMIT s", "Median ms", "p95 ms", "Sync calls", "WAL s", "DB s"],
              waits, "Counts only commits with changed data. Automatic batches and explicit syncs are listed "
              "separately. Checkpoint-triggered commits can make the total larger. The last columns measure "
              "disk sync calls inside SQLite COMMIT on the journal and main database. These waits are already "
              "included in COMMIT. Both the original synchronization policy and data verification stay enabled.")
    ] + exclusions(root, archives)
