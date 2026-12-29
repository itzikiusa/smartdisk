"""Validate codec evidence separately from full-store copies and actual compiler runs."""

from collections import defaultdict
from math import isclose, isfinite
from statistics import median
import apfs_cost

MIB = 2 ** 20
ENGINES = ("blood", "rust")
SETTINGS = (("lz4", 64), ("lzbitmap", 64), ("lzbitmap", 128), ("lzfse", 128),
            ("lzmesh", 64), ("lzmesh", 128), ("lzraven", 128))
APPLE = ("lz4", "lzbitmap", "lzfse", "lzmesh", "lzraven")
PROJECT = ("revision", "incremental", "edits", "rustc", "jobs")


def require(value, reason):
    if not value:
        raise ValueError(reason)


def label(codec, kib):
    name = "Zstd " + codec[4:] if codec.startswith("zstd") else codec.upper()
    return name + " · " + ("1 MiB" if kib == 1024 else f"{kib} KiB")


def sample_rows(record):
    model, sample, source = record["model"], record["sample"], record["source"]
    size = sample["logical_bytes"]
    require(record["verified"] and model["scope"] == "payload_only_lower_bound"
            and model["store_metadata_included"] is False and model["digest_bytes_per_compressed_block"] == 32
            and model["layout"] == "concatenated_regular_file_bytes" and model["zero_elision"]
            and model["raw_fallback"] and model["sharing"] == "aligned_nonzero_blocks", "invalid density model")
    require(sample["alignment_bytes"] == MIB and 0 < size <= source["logical_bytes"] and source["files"] > 0
            and ((sample["method"] == "full" and size == source["logical_bytes"]) or
                 (sample["method"] == "stratified_midpoints" and size == sample["windows"] * MIB
                  and size < source["logical_bytes"])), "invalid density sample")
    algorithms = APPLE + (("zstd3", "zstd15") if record.get("zstd_version_number") else ())
    expected = [(name, kib) for kib in (64, 128, 1024) for name in algorithms]
    rows = {}
    for row in record["rows"]:
        codec, kib = key = row["algorithm"], row["block_kib"]
        require(key in expected and key not in rows, "duplicate or unexpected codec sample")
        payload, unique = row["payload_bytes"], row["unique_payload_bytes"]
        require(row["logical_bytes"] == size and row["blocks"] == (size - 1) // (kib * 1024) + 1
                and row["blocks"] == row["zero_blocks"] + row["compressed_blocks"] + row["raw_blocks"]
                and row["digest_bytes"] == 32 * row["compressed_blocks"]
                and payload == row["compressed_stream_bytes"] + row["digest_bytes"] + row["raw_bytes"]
                and 0 < unique == payload - row["dedup_saved_bytes"] <= payload <= size
                and isclose(row["logical_per_payload_byte"], size / payload)
                and isclose(row["logical_per_unique_payload_byte"], size / unique), "incorrect payload accounting")
        item = dict(codec=codec, kib=kib, label=label(*key), payload=size / payload, unique=size / unique,
                    scratch_bytes=row["scratch"]["allocated_bytes"])
        require(item["scratch_bytes"] >= 0, "invalid codec workspace")
        for action in ("encode", "decode"):
            t = row[action]
            require(t["wall_seconds"] > 0 and isfinite(t["cpu_seconds"]) and t["cpu_seconds"] >= 0
                    and isclose(t["mib_per_s"], size / MIB / t["wall_seconds"]), "invalid codec timing")
            item[action] = t["mib_per_s"]
            item[action + "_cpu_ms"] = 1000 * t["cpu_seconds"]
        rows[key] = item
    require(set(rows) == set(expected), "incomplete codec sample grid")
    return [rows[key] for key in expected]


def helper(before, end):
    a, b = before["metrics"], end["metrics"]
    cpu = [b[k] - a[k] for k in ("user_cpu_us", "system_cpu_us")]
    require(not a["errors"] and not b["errors"] and min(cpu) >= 0 and b["peak_rss_bytes"] > 0,
            "invalid helper counters")
    return sum(cpu) / 1e6, b["peak_rss_bytes"]


def mounted_rows(runs, source, rows, engines):
    settings = {(r["codec"], r["kib"]): {k: r[k] for k in ("label", "codec", "kib", "payload")}
                for r in rows if (r["codec"], r["kib"]) in SETTINGS}
    capacities = set()
    original = None
    for run in runs:
        inventory = run.get("original_allocation", {})
        require("apfs_unique_bytes" in inventory and inventory["stat_allocated_bytes"] == source["allocated_bytes"]
                and (original is None or inventory == original), "inconsistent original APFS allocation")
        original = inventory
        native = apfs_cost.host(dict(inventory, files=source["files"]))
        cfg = run["config"]
        side = cfg["engine"]
        key = cfg["codec"], cfg["block_bytes"] // 1024
        require(run["verified"] and run["copies_requested"] == len(run["copies"]) == 1
                and not run["churn_requested"] and run["limit_mib"] is None and run["source"] == source,
                "incomparable corpus for density test")
        require(cfg == run["reader"] and cfg["id"] == "builds" and cfg["shared_blocks"]
                and cfg["block_bytes"] % 1024 == 0 and key in settings and side in ENGINES
                and side not in settings[key], "duplicate or unexpected mounted codec setting")
        require(engines.setdefault(side, cfg["engine_build"]) == cfg["engine_build"], "mixed engine builds")
        capacities.add(cfg["capacity_bytes"])
        copy = run["copies"][0]
        checkpoint = copy["checkpoint"]
        reread = run["remount_readback"]
        for stage in (run["native"]["byte_comparison"], checkpoint, copy["readback"],
                      run["first_eject"], reread, run["final"]):
            require(all(stage[k] == source[k] for k in ("files", "logical_bytes")), "incomplete corpus readback")
        physical = checkpoint["physical_bytes"]
        write = copy["stream_and_checkpoint_seconds"]
        require(copy["number"] == checkpoint["live_copies"] == 1 and physical > 0
                and isclose(write, copy["stream"]["seconds"] + checkpoint["seconds"])
                and min(copy["stream"]["seconds"], checkpoint["seconds"], reread["seconds"]) > 0,
                "invalid mounted copy")
        write_cpu, write_peak = helper(run["initial_mount"], checkpoint)
        read_cpu, read_peak = helper(run["first_remount"], run["after_readback"])
        settings[key][side] = dict(physical_bytes=physical, ratio=source["logical_bytes"] / physical,
                                   original_ratio=native / physical,
                                   write_s=write, read_s=reread["seconds"], cpu_s=write_cpu + read_cpu,
                                   peak_bytes=max(write_peak, read_peak))
    require(len(capacities) == 1 and all(e in settings[key] for key in SETTINGS for e in ENGINES),
            "missing mounted codec setting or different volume capacities")
    return [settings[key] for key in SETTINGS], original


def active_rows(runs, engines):
    groups = defaultdict(list)
    plan = None
    for run in runs:
        cfg = run["config"]
        side, codec, kib = cfg["engine"], cfg["codec"], cfg["block_bytes"] // 1024
        require(run["verified"] and run["objcopy_checked"] and "layout" not in run
                and side in engines and engines[side] == cfg["engine_build"] and cfg["shared_blocks"]
                and codec in ("lzmesh", "lzraven") and cfg["block_bytes"] in (65536, 131072),
                "invalid active codec trial")
        stages = defaultdict(list)
        for s in run["samples"]:
            require(not s.get("metrics", {}).get("errors") and "native_bytes" not in s, "invalid active storage")
            stages[s["phase"]].append(s)
        phases = {"cold": 1, "edit": run["edits"], "warm": run["edits"], "unchanged": 3,
                  "restore": 1, "core-tests": 1}
        require(all(len(stages[k]) == count and all(m["verified"] and m["seconds"] > 0 for m in stages[k])
                    for k, count in phases.items()), "incomplete active build timings")
        require(all(len(stages[k]) == 1 for k in ("before", "tested", "readback", "reread")),
                "missing active build snapshots")
        read, reread = stages["readback"][0], stages["reread"][0]
        require(read["files"] > 0 and read["sha256"] and
                all(read[k] == reread[k] for k in ("files", "logical_bytes", "sha256")), "active readback mismatch")
        trial = {k: run[k] for k in (*PROJECT, "system", "machine")}
        trial["tests"] = stages["core-tests"][0]["tests_passed"]
        require(trial["tests"] > 0 and (plan is None or trial == plan), "inconsistent active build settings")
        plan = trial
        tested = stages["tested"][0]
        cpu, peak = helper(stages["before"][0], tested)
        require(tested["physical_bytes"] > 0, "missing active store size")
        groups[side, codec, kib].append(dict(physical_bytes=tested["physical_bytes"], cpu_ms=cpu * 1000,
                                            peak_bytes=peak, cold_ms=stages["cold"][0]["seconds"] * 1000,
                                            edits=[m["seconds"] * 1000 for m in stages["edit"]]))
    rows = []
    for (side, codec, kib), group in sorted(groups.items()):
        item = {k: median(t[k] for t in group) for k in ("physical_bytes", "cpu_ms", "peak_bytes", "cold_ms")}
        rows.append(dict(item, engine=side, label=label(codec, kib), trials=len(group),
                         edit_ms=median(ms for t in group for ms in t["edits"])))
    return rows, plan


def collect(sample, mounted, active):
    """Keep aggregates only. Individual file names and readback digests stay out of the report."""
    rows = sample_rows(sample)
    engines = {}
    copies, original = mounted_rows(mounted, sample["source"], rows, engines)
    builds, plan = active_rows(active, engines)
    return dict(source={k: sample["source"][k] for k in ("files", "logical_bytes")}, original=original,
                sample={k: sample["sample"][k] for k in ("method", "logical_bytes")},
                macos=sample["macos"], engines=engines, rows=rows, mounted=copies, active=builds, project=plan)


def validate(data):
    density = data["density"]
    require(density["engines"] == {e: data["tools"][e]["archive_sha256"] for e in ENGINES}
            and density["macos"] == data["metadata"]["macos"], "density evidence from another build or OS")
    if density["active"]:
        project = {k: data["project"][k] for k in PROJECT}
        project.update(system=data["metadata"]["macos"], machine=data["metadata"]["machine"])
        project["tests"] = data["workloads"]["otto"]["native"]["tests"]
        require(density["project"] == project, "active codec trials differ from default project")


def build_comparison(data):
    active = data["density"]["active"]
    reference = data["workloads"]["otto"]
    for side in ("native", *ENGINES):
        if side != "native" and not any(item["engine"] == side for item in active):
            continue
        item = reference[side]
        times = item["timings_ms"]
        helper_stats = item.get("helper", {})
        yield dict(label="Native APFS" if side == "native" else side.capitalize() + " · LZBITMAP · 64 KiB",
                   trials=item["trials"], cold_ms=times["cold"], edit_ms=times["edit"],
                   physical_bytes=item["allocated_bytes"] if side == "native" else item["physical_bytes"],
                   cpu_ms=helper_stats.get("cpu_ms"), peak_bytes=helper_stats.get("peak_rss_bytes"))
        for row in active:
            if row["engine"] == side:
                yield dict(row, label=side.capitalize() + " · " + row["label"])


def markdown(data):
    validate(data)
    d = data["density"]
    source, sample = d["source"], d["sample"]
    lines = ["## How much difference does the codec make?", ""]

    def table(columns, rows):
        lines.extend(["| " + " | ".join(columns) + " |", "| --- |" + " ---: |" * (len(columns) - 1)])
        lines.extend("| " + " | ".join(map(str, cells)) + " |" for cells in rows)
        lines.append("")

    def size(n):
        return f"{n / 1e9:.2f} GB"

    rows = d["mounted"]
    original = d["original"]
    base = original["apfs_unique_bytes"]
    best, side = min(((r, e) for r in rows for e in ENGINES), key=lambda pair: pair[0][pair[1]]["physical_bytes"])
    lines += [
        f'One copy of {source["files"]:,} build files contained **{size(source["logical_bytes"])}**. '
        f'The smallest complete store used **{size(best[side]["physical_bytes"])} '
        f'({best[side]["ratio"]:.2f}×)** with {best["label"]} on {side.capitalize()}. '
        f'That amounts to **{best[side]["original_ratio"]:.2f}× against native APFS**.', "",
        f'The original occupied an estimated {size(base)}, counting {original["full_clone_count"]:,} '
        f'additional APFS clones sharing {size(original["full_clone_bytes"])} only once. '
        f'A 4× gain over the original requires {size(base / 4)} or less.', "",
        'Store ratios in parentheses use file lengths. The APFS column compares the original allocation to '
        'the entire [mounted store](../bench/corpus/) at checkpoint. Each setting ran once per engine. '
        'Paired columns show **Blood / Rust**.', ""]
    pairs = []
    for row in rows:
        stores = [f'{size(row[e]["physical_bytes"])} ({row[e]["ratio"]:.2f}×)' for e in ENGINES]
        times = [" / ".join(f"{row[e][k]:.2f}" for e in ENGINES) for k in ("write_s", "read_s", "cpu_s")]
        pairs.append([row["label"], f'{row["payload"]:.2f}×', *stores,
                      " / ".join(f'{row[e]["original_ratio"]:.2f}×' for e in ENGINES), *times,
                      " / ".join(f'{row[e]["peak_bytes"] / MIB:.1f}' for e in ENGINES)])
    table(["Codec · block", "Payload", "Blood store", "Rust store", "vs APFS", "Write s", "Read s", "CPU s", "Peak MiB"], pairs)

    method = "stratified sample" if sample["method"] == "stratified_midpoints" else "full scan"
    lines += [
        'Write includes source reads, hashing and checkpoint. Read includes hashing after remount. '
        'CPU sums helper time through the write and read checkpoints. Peak is the larger helper resident '
        'size across the two mounts. Cache warmth and background activity can affect timings.', "",
        f'Payload models a [codec-only {method}](../bench/density/) of {sample["logical_bytes"] / MIB:,.1f} MiB. '
        'It counts raw fallback, zero holes and 32 bytes per compressed block. It excludes store metadata. '
        'Sampling and actual APFS placement can change the ratio. The runs match on file counts and byte totals. '
        'Content hashes verify each run internally.', "",
        "<details>", "<summary>Codec speeds and experimental settings</summary>", "",
        'Zstd and 1 MiB blocks are experimental and were tested in memory only. Sharing models identical aligned '
        'blocks in the sample. Each codec decoded every block and passed a byte comparison. The timers cover '
        'codec calls. Workspace counts reusable scratch or context allocations, excluding input and output buffers.', ""]
    table(["Codec · block", "Payload", "With sharing", "Encode MiB/s", "Decode MiB/s",
           "Encode CPU ms", "Decode CPU ms", "Workspace KiB"],
          [[r["label"], f'{r["payload"]:.2f}×', f'{r["unique"]:.2f}×',
            *[f"{r[k]:,.1f}" for k in ("encode", "decode", "encode_cpu_ms", "decode_cpu_ms")],
            f'{r["scratch_bytes"] / 1024:,.1f}'] for r in d["rows"]])
    lines += ["</details>", ""]
    if d["active"]:
        native = data["workloads"]["otto"]["native"]["timings_ms"]["edit"]
        lines += ["### Build times with alternate codecs", "",
                  "The same Otto revision, compiler, job count, edits and tests ran on fresh storage. "
                  "Space includes the final test output. Edit changes compare medians with native APFS. "
                  f"Allowing 5% extra time gives a budget of {native * 1.05 / 1000:.2f} s per edit. "
                  "The helper counters cover the entire build through the test checkpoint. "
                  "Trial counts vary, so small differences are uncertain.", ""]
        table(["Storage", "Trials", "Host", "Clean s", "Edit s", "Edit vs APFS", "Helper CPU s", "Peak MiB"],
              [[r["label"], r["trials"], size(r["physical_bytes"]), f'{r["cold_ms"] / 1000:.2f}',
                f'{r["edit_ms"] / 1000:.2f}', f'{100 * (r["edit_ms"] / native - 1):+.1f}%',
                "—" if r["cpu_ms"] is None else f'{r["cpu_ms"] / 1000:.1f}',
                "—" if r["peak_bytes"] is None else f'{r["peak_bytes"] / MIB:.1f}']
               for r in build_comparison(data)])
    else:
        lines += ["These copy and codec timings do not measure the cost of a rebuild.", ""]
    return lines
