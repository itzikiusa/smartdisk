"""Validate and summarize paired large-artifact rewrites from bench/relink."""

from math import isclose
import re
from statistics import median

MIB = 1 << 20
CAPACITY = 12 << 30
HOST = ("logical_bytes", "buffer_bytes", "architecture", "macos")
CPU = "process_user_ms process_system_ms children_user_ms children_system_ms process_peak_rss_bytes"
MOUNT = "checkpoint_ms checkpoint_usage used_bytes metrics breakdown_ns"
IO = ("reads", "writes", "syncs", "commits", "read_bytes", "written_bytes")
REUSE = ("reuse_checks", "reused_blocks")
HEAP = "heap_bytes_allocated heap_bytes_in_use heap_blocks_in_use"
TIMERS = "read_ns write_ns commit_ns save_ns fetch_ns write_fetch_ns encode_ns checkpoint_ns write_commit_ns"
PARTS = "codec_dispatch save write_fetch write_other read commit checkpoint backend"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def fields(row, required, optional=""):
    keys = set(required.split())
    require(type(row) is dict and keys <= row.keys() <= keys.union(optional.split()),
            "missing or unexpected rewrite evidence fields")


def integer(value, minimum=0):
    return type(value) is int and minimum <= value < 2**63


def duration(value):
    return type(value) in (int, float) and 0 <= value < 2**63


def matches(pattern, value):
    return type(value) is str and re.fullmatch(pattern, value)


def title(value):
    require(matches(r"[\w][\w .,+()×%·=–—:/-]{0,99}", value) and value == value.strip()
            and not re.search(r"(?:^|\s)/\w|//|\.\.", value), "invalid tuning title")


def usage(row):
    require(integer(row["process_peak_rss_bytes"], 1) and all(duration(row[k]) for k in CPU.split()[:-1]),
            "invalid rewrite process usage")


def offline(row, config):
    fields(row, "duration_ms physical_bytes usage", "sharing")
    fields(row["usage"], CPU)
    usage(row["usage"])
    require(integer(row["physical_bytes"], 1) and duration(row["duration_ms"]) and row["duration_ms"] > 0,
            "invalid offline verification")
    if "sharing" in row:
        counts = row["sharing"]
        fields(counts, "slots objects stored_bytes unshared_bytes")
        require(all(integer(n, 1) for n in counts.values()), "invalid sharing counters")
        slots, objects = counts["slots"], counts["objects"]
        stored, extra = counts["stored_bytes"], counts["unshared_bytes"] - counts["stored_bytes"]
        block = config["block_bytes"]
        require(objects <= slots <= CAPACITY // block and objects <= stored <= objects * block
                and slots - objects <= extra <= (slots - objects) * block
                and (config["shared_blocks"] or objects == slots), "inconsistent sharing counters")


def helper(row, timed, previous_peak):
    m = row["metrics"]
    keys = "errors peak_rss_bytes cpu_ms user_cpu_us system_cpu_us " + " ".join(IO)
    if any(key in m for key in REUSE):
        keys += " " + " ".join(REUSE)
    fields(m, keys + (" " + TIMERS if timed else ""), HEAP)
    require(all(integer(value) for k, value in m.items() if k != "cpu_ms") and m["errors"] == 0
            and m["peak_rss_bytes"] >= previous_peak and m["written_bytes"] >= m["writes"] > 0
            and m["read_bytes"] >= m["reads"] and (m["reads"] == 0) == (m["read_bytes"] == 0)
            and m.get("heap_bytes_in_use", 0) <= m.get("heap_bytes_allocated", 2**63)
            and m.get("reused_blocks", 0) <= m.get("reuse_checks", 0)
            and duration(m["cpu_ms"]) and m["cpu_ms"] == (m["user_cpu_us"] + m["system_cpu_us"]) / 1000,
            "invalid rewrite helper counters")
    parts = row["breakdown_ns"]
    if not timed:
        require(parts is None, "timing breakdown without timers")
        return
    fields(parts, PARTS)
    # Independent reconstruction from the raw deltas catches double-counted
    # write-side callbacks and commits nested inside a write.
    expected = dict(codec_dispatch=m["encode_ns"] - m["save_ns"] - m["write_fetch_ns"],
                    save=m["save_ns"], write_fetch=m["write_fetch_ns"],
                    write_other=m["write_ns"] - m["encode_ns"] - m["write_commit_ns"],
                    commit=m["commit_ns"], read=m["read_ns"], checkpoint=m["checkpoint_ns"],
                    backend=m["read_ns"] + m["write_ns"] + m["commit_ns"] - m["write_commit_ns"] + m["checkpoint_ns"])
    require(all(integer(n) for n in parts.values()) and parts == expected and m["write_ns"] > 0
            and (not m["commits"] or m["commit_ns"] > 0) and (not m["reads"] or m["read_ns"] > 0)
            and m["write_commit_ns"] <= m["commit_ns"]
            and 0 <= m["fetch_ns"] - m["write_fetch_ns"] <= m["read_ns"], "inconsistent rewrite timing breakdown")


def validate(run):
    fields(run, "schema verified engine config edits logical_bytes architecture macos buffer_bytes "
                "timing_counters initial_physical_bytes samples readback remount_readback first_verify final_verify",
           "source_sha256")
    engine, cfg, timed = run["engine"], run["config"], run["timing_counters"]
    size, edits, samples = run["logical_bytes"], run["edits"], run["samples"]
    previous = run["initial_physical_bytes"]
    require(integer(run["schema"]) and run["schema"] == 1 and run["verified"] is True
            and integer(size, 72) and size <= CAPACITY // 3 and integer(run["buffer_bytes"]) and run["buffer_bytes"] == MIB
            and matches(r"[0-9]{2}(?:\.[0-9]+)*", run["macos"]) and int(run["macos"][:2]) >= 26
            and run["architecture"] in ("arm64", "x86_64")
            and integer(edits, 1) and edits <= 255 and type(samples) is list and len(samples) == edits + 1
            and integer(previous), "unverified or incomplete rewrite trial")
    mounted = engine != "native"
    if mounted:
        fields(cfg, "engine engine_build id codec shared_blocks capacity_bytes block_bytes")
        require(engine in ("rust", "blood") and cfg["engine"] == engine and matches("[a-f0-9]{64}", cfg["engine_build"])
                and cfg["id"] == "builds" and type(cfg["shared_blocks"]) is bool and type(timed) is bool
                and integer(cfg["capacity_bytes"]) and cfg["capacity_bytes"] == CAPACITY and previous > 0
                and integer(cfg["block_bytes"]) and cfg["block_bytes"] in (4096, 8192, 16384, 32768, 65536, 131072)
                and cfg["codec"] in ("lz4", "lzbitmap", "lzfse", "lzmesh", "lzraven", "raw")
                and (int(run["macos"][:2]) >= 27 or cfg["codec"] not in ("lzmesh", "lzraven")),
                "invalid rewrite volume settings")
        for key in ("first_verify", "final_verify"):
            offline(run[key], cfg)
        require(("sharing" in run["first_verify"]) == ("sharing" in run["final_verify"]), "partial sharing evidence")
    else:
        require(previous == 0 and all(run[k] is None for k in
                ("config", "first_verify", "final_verify", "remount_readback", "timing_counters")),
                "mounted data in native control")
    for key in ("readback", "remount_readback") if mounted else ("readback",):
        check = run[key]
        fields(check, "verified compared_bytes")
        require(check["verified"] is True and integer(check["compared_bytes"]) and check["compared_bytes"] == size,
                "incomplete rewrite byte comparison")

    peak = 1
    for i, row in enumerate(samples):
        fields(row, "generation allocated_bytes growth_bytes physical_bytes write_ms fsync_ms replace_ms wall_ms "
                    + CPU + " " + MOUNT)
        usage(row)
        phases = [row[k] for k in ("write_ms", "fsync_ms", "replace_ms")]
        require(integer(row["generation"]) and row["generation"] == i
                and all(duration(ms) for ms in [*phases, row["wall_ms"]]) and row["wall_ms"] > 0
                and isclose(sum(phases), row["wall_ms"], abs_tol=1e-9, rel_tol=1e-12),
                "invalid generation or publication timer")
        require(integer(row["physical_bytes"], 1) and integer(row["allocated_bytes"], 1)
                and type(row["growth_bytes"]) is int and row["physical_bytes"] - previous == row["growth_bytes"],
                "inconsistent backing store growth")
        previous = row["physical_bytes"]
        if mounted:
            require(integer(row["used_bytes"], 1) and row["used_bytes"] <= CAPACITY
                    and duration(row["checkpoint_ms"]) and row["checkpoint_ms"] > 0, "invalid rewrite checkpoint")
            fields(row["checkpoint_usage"], CPU)
            usage(row["checkpoint_usage"])
            helper(row, timed, peak)
            require(row["metrics"].keys() == samples[0]["metrics"].keys(), "helper counters changed during trial")
            peak = row["metrics"]["peak_rss_bytes"]
        else:
            require(previous == row["allocated_bytes"] and all(row[k] is None for k in MOUNT.split()),
                    "invalid native rewrite sample")


def summarize(case):
    runs = case["runs"]
    first = runs[0]
    mounted = first["engine"] != "native"
    edits = [row for r in runs for row in r["samples"][1:]]
    seeds = [r["samples"][0]["wall_ms"] for r in runs]
    times = [row["wall_ms"] for row in edits]
    last = [r["samples"][-1]["physical_bytes"] for r in runs]
    result = dict(id=case["id"], label=case["label"], engine=first["engine"], config=first["config"],
                  trials=len(runs), edit_samples=len(edits), seed_ms=median(seeds), seed_range_ms=[min(seeds), max(seeds)],
                  edit_ms=median(times), edit_range_ms=[min(times), max(times)], last_checkpoint_mb=median(last) / 1e6,
                  final_mb=median(last) / 1e6, checkpoint_ms=None, checkpoint_range_ms=None, helper_cpu_ms=None,
                  peak_rss_mib=None, io=None, backend_ms=None)
    for key in ("write_ms", "fsync_ms", "replace_ms"):
        result[key] = median(row[key] for row in edits)
    if mounted:
        checks = [row["checkpoint_ms"] for row in edits]
        reuse = ["reuse_checks" in row["metrics"] for row in edits]
        require(all(reuse) or not any(reuse), "different reuse counters within a case")
        if all(reuse):
            require(first["config"]["shared_blocks"] or all(row["metrics"]["reuse_checks"] == 0 for row in edits),
                    "reuse on an unshared volume")
        result.update(checkpoint_ms=median(checks), checkpoint_range_ms=[min(checks), max(checks)],
                      helper_cpu_ms=median(row["metrics"]["cpu_ms"] for row in edits),
                      peak_rss_mib=median(r["samples"][-1]["metrics"]["peak_rss_bytes"] for r in runs) / MIB,
                      final_mb=median(r["final_verify"]["physical_bytes"] for r in runs) / 1e6,
                      io={k: median(row["metrics"][k] for row in edits) for k in IO + (REUSE if all(reuse) else ())})
        if first["timing_counters"]:
            result["backend_ms"] = {k: median(row["breakdown_ns"][k] for row in edits) / 1e6 for k in PARTS.split()}
    return result


def collect(raw):
    """The packager supplies one input digest. Each trial records size and byte checks."""
    fields(raw, "artifact_sha256 groups")
    require(matches("[a-f0-9]{64}", raw["artifact_sha256"]) and type(raw["groups"]) is list and raw["groups"],
            "invalid rewrite input identity or missing groups")
    host, ids, names, groups = None, set(), set(), []
    for group in raw["groups"]:
        fields(group, "name cases")
        title(group["name"])
        require(group["name"] not in names and type(group["cases"]) is list, "duplicate or invalid tuning group")
        names.add(group["name"])
        counts, cases, bound = set(), [], set()
        for case in group["cases"]:
            fields(case, "id label runs")
            title(case["label"])
            require(matches(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", case["id"]) and case["id"] not in ids
                    and type(case["runs"]) is list and case["runs"], "invalid or duplicate tuning case")
            ids.add(case["id"])
            first = case["runs"][0]
            for run in case["runs"]:
                validate(run)
                bound.add("source_sha256" in run)
                if "source_sha256" in run:
                    require(run["source_sha256"] == raw["artifact_sha256"], "different rewrite input digest")
                identity = {k: run[k] for k in HOST}
                host = host or identity
                require(identity == host, "different rewrite input size, buffer or host")
                require(all(run[k] == first[k] for k in ("config", "engine", "timing_counters")),
                        "different settings within a tuning case")
                counts.add((len(case["runs"]), run["edits"]))
            cases.append(summarize(case))
        require(len(bound) == 1, "partial rewrite digest verification")
        require(len(counts) == 1 and {c["engine"] == "native" for c in cases} == {True, False},
                "unbalanced rewrite trials or missing control")
        trials, edits = counts.pop()
        groups.append(dict(name=group["name"], trials=trials, edits_per_trial=edits, cases=cases,
                           verified_input=bound.pop()))
    return dict(artifact_sha256=raw["artifact_sha256"], groups=groups, **host)


def timing(case, name):
    value = case[name + "_ms"]
    if value is None:
        return "—"
    lo, hi = case[name + "_range_ms"]
    bounds = f" ({lo:.1f}–{hi:.1f})" if lo != hi else ""
    return f"{value:.1f}" + bounds


def markdown(data):
    report = data["tuning"]
    lines = [
        "## Replacing a large build artifact", "",
        f'The [rewrite benchmark](../bench/relink/) streams a {report["logical_bytes"] / 1e6:,.2f} MB '
        f'file on macOS {report["macos"]} ({report["architecture"]}). Each edit writes a fresh copy, '
        "changes eight bytes, calls fsync and replaces the previous file. The benchmark runs neither the "
        "compiler nor the copied executable. "
        "Every final file passed a full byte comparison. Mounted trials passed two offline checks and a "
        "second byte comparison after remount.", "",
        "Seed, edit and checkpoint times show the median and any observed range. The seed is the first write. "
        "Edits are pooled across trials. The checkpoint runs after the edit timer stops. Storage shows median "
        "host MB at the last checkpoint and after offline verification. Native APFS shows the live file’s "
        "allocated blocks at the end.", "",
        "Helper CPU, I/O counts and backend times use differences between cumulative counters at successive "
        "checkpoints. These intervals include checkpoint work and can include background I/O. Peak RSS is the "
        "median helper high-water mark through the last checkpoint. Backend times count nested commits once. "
        "Codec and dispatch exclude storage saves and write-side fetches. Individual medians can sum to a "
        "different value from the median total. A dash means the measurement is unavailable.", "",
    ]
    for group in report["groups"]:
        count, edits = group["trials"], group["edits_per_trial"]
        note = ("Each readback verified the input digest." if group["verified_input"] else
                "The run plan supplies the common input digest. These earlier trials checked file length and bytes.")
        lines += [f'### {group["name"]}', "",
                  f"Per case, {count} fresh {'trial' if count == 1 else 'trials'} × {edits} "
                  f"{'edit' if edits == 1 else 'edits'} = {count * edits} timed replacements. {note}", "",
                  "| Case | Storage | Seed ms | Edit ms | Checkpoint ms | Helper CPU ms | Peak RSS MiB | Checkpoint / final MB |",
                  "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
        for case in group["cases"]:
            cfg = case["config"]
            storage, cpu, peak = "Native APFS", "—", "—"
            if cfg:
                dedup = "on" if cfg["shared_blocks"] else "off"
                storage = (f'{case["engine"].capitalize()} {cfg["codec"].upper()} '
                           f'{cfg["block_bytes"] // 1024} KiB, dedup {dedup}')
                cpu, peak = f'{case["helper_cpu_ms"]:.1f}', f'{case["peak_rss_mib"]:.1f}'
            host = f'{case["last_checkpoint_mb"]:.2f}' if cfg else "—"
            cells = [case["label"], storage, timing(case, "seed"), timing(case, "edit"), timing(case, "checkpoint"),
                     cpu, peak, f'{host} / {case["final_mb"]:.2f}']
            lines.append("| " + " | ".join(cells) + " |")
        lines += ["", "Median operation counts and backend time in milliseconds per edit.", "",
                  "| Case | Reads / writes | Syncs / commits | Codec + dispatch | Save | Write fetch | Other write "
                  "| Read | Commit | Checkpoint | Backend |",
                  "| --- |" + " ---: |" * 10]
        for case in group["cases"]:
            io, parts = case["io"], case["backend_ms"]
            if io:
                cells = [case["label"], f'{io["reads"]:g} / {io["writes"]:g}', f'{io["syncs"]:g} / {io["commits"]:g}']
                cells.extend(f"{parts[k]:.2f}" if parts else "—" for k in PARTS.split())
                lines.append("| " + " | ".join(cells) + " |")
        lines.append("")
        for case in group["cases"]:
            io = case["io"]
            if io and "reuse_checks" in io:
                lines.extend([f'{case["label"]} verified a median {io["reused_blocks"]:,g} exact matches per edit '
                              f'and checked {io["reuse_checks"]:,g} candidates. These counts measure avoided '
                              'compression work. Disk savings depend on the final stored references.', ""])
    return lines
