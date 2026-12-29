"""Verify and compare live mappings of the same payload on APFS and SmartDisk."""
from math import isclose
import re
from statistics import median


ENGINES = ("blood", "rust")
CODECS = {"lzbitmap": ("LZBITMAP", 64), "lzmesh": ("LZMesh", 128), "lzraven": ("LZRaven", 128)}
STAGES = ("mapped", "random", "full", "repeat", "random_repeat", "closed")
SCAN_STAGES = ("mapped", "full", "closed")
RANDOM = ("random", "random_repeat")
SCANS = ("full", "repeat")
OFFLINE = "prepared_offline_bytes after_eject_physical_bytes final_offline_bytes"
CPU = "user_cpu_us system_cpu_us"
COUNTERS = "reads writes read_bytes written_bytes syncs commits errors " + CPU
CAPACITY = 12 << 30
MIB = 1 << 20


def require(ok, message):
    if not ok:
        raise ValueError(message)


def fields(row, required, optional=""):
    keys = set(required.split())
    require(type(row) is dict and keys <= row.keys() <= keys.union(optional.split()),
            "missing or unexpected live read evidence")


def integer(value, minimum=0):
    return type(value) is int and minimum <= value < 2**63


def positive(value):
    return type(value) in (int, float) and 0 < value < 2**63


def digest(value):
    return type(value) is str and re.fullmatch("[a-f0-9]{64}", value)


def regions(size):
    # Independently reconstruct the LCG's coverage, including a short final region.
    count = (size + 16383) // 16384
    state = 1729
    chosen = set()
    for _ in range(4096):
        state = (state * 1664525 + 1013904223) & 0xffffffff
        chosen.add(state % count)
    return len(chosen)


def identity(run, archives):
    fields(run, "schema verified engine first_access logical_bytes reader_bytes macos architecture "
                "sample_count region_bytes distinct_regions prepared before_mapping samples "
                "max_open_physical_bytes payload_bytes_per_peak_backing_byte payload_sha256",
           "config independent " + OFFLINE)
    engine, size = run["engine"], run["logical_bytes"]
    require(integer(run["schema"]) and run["schema"] == 1 and run["verified"] is True and
            engine in ("native", *ENGINES) and type(run["macos"]) is str and
            re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", run["macos"]) and run["architecture"] in ("arm64", "x86_64")
            and integer(size, 72) and size <= CAPACITY // 3 and integer(run["reader_bytes"], 72)
            and run["reader_bytes"] <= CAPACITY // 3 and digest(run["payload_sha256"]),
            "invalid or unverified live read trial")
    require(integer(run["sample_count"]) and run["sample_count"] == 4096 and
            integer(run["region_bytes"]) and run["region_bytes"] == 16384 and
            integer(run["distinct_regions"]) and run["distinct_regions"] == regions(size),
            "incorrect random read coverage")
    fields(run["samples"], " ".join(STAGES))
    if engine == "native":
        require(run["first_access"] == "after_reopen" and "config" not in run and
                not set(OFFLINE.split()).intersection(run), "unexpected mounted data on native APFS")
        return (engine, None)
    cfg = run.get("config")
    fields(cfg, "id codec block_bytes capacity_bytes shared_blocks engine engine_build")
    codec = cfg["codec"]
    require(cfg["id"] == "builds" and cfg["shared_blocks"] is True and cfg["engine"] == engine
            and type(codec) is str and codec in CODECS and integer(cfg["block_bytes"])
            and cfg["block_bytes"] == CODECS[codec][1] * 1024 and integer(cfg["capacity_bytes"])
            and cfg["capacity_bytes"] == CAPACITY and cfg["engine_build"] == archives[engine]
            and run["first_access"] == "after_remount", "different live read settings or engine archive")
    require(all(integer(run.get(k), 1) for k in OFFLINE.split()), "missing offline verification")
    return (engine, codec)


def check_helper(point, initial=None, previous=0):
    require(positive(point["checkpoint_ms"]) and integer(point["used_bytes"])
            and point["used_bytes"] <= CAPACITY, "invalid mounted checkpoint")
    stats = point["helper"]
    fields(stats, COUNTERS + " peak_rss_bytes peak_rss_growth_bytes",
           "heap_bytes_allocated heap_bytes_in_use heap_blocks_in_use")
    require(all(integer(v) for v in stats.values()) and stats["errors"] == 0 and
            stats.get("heap_bytes_in_use", 0) <= stats.get("heap_bytes_allocated", 2**63),
            "invalid live read helper metrics")
    peak = stats["peak_rss_bytes"]
    if initial is None:
        require(not any(stats[k] for k in COUNTERS.split()), "nonzero starting helper counters")
        initial = peak
    require(peak >= previous and peak > 0 and peak - initial == stats["peak_rss_growth_bytes"],
            "inconsistent helper peak RSS")
    return peak


def reader_values(raw, stage, size, previous):
    extra = " p50_ns p95_ns" if stage in RANDOM else " mib_per_s" if stage in SCANS else ""
    fields(raw, CPU + " peak_rss_bytes wall_ns" + extra)
    ns, rss = raw["wall_ns"], raw["peak_rss_bytes"]
    require(all(integer(v) for k, v in raw.items() if k != "mib_per_s") and rss >= previous and rss > 0
            and (ns > 0 or stage in ("mapped", "closed")), "invalid reader measurements")
    result = dict(wall_ms=ns / 1e6, reader_cpu_ms=(raw["user_cpu_us"] + raw["system_cpu_us"]) / 1000,
                  reader_peak_bytes=rss)
    if stage in RANDOM:
        require(raw["p50_ns"] <= raw["p95_ns"] <= ns, "invalid live read latency distribution")
        result.update(p50_ns=raw["p50_ns"], p95_ns=raw["p95_ns"])
    elif stage in SCANS:
        speed = size / MIB * 1e9 / ns
        require(positive(raw["mib_per_s"]) and isclose(raw["mib_per_s"], speed, rel_tol=1e-12),
                "incorrect live read throughput")
        result["mib_per_s"] = speed
    return result


def measurements(run, mounted, *, scan_only=False):
    order = SCAN_STAGES if scan_only else STAGES
    keys = "physical_bytes" + (" helper used_bytes checkpoint_ms" if mounted else "")
    space, stages = {}, {}
    for name in (("before_mapping",) if scan_only else ("prepared", "before_mapping")):
        point = run[name]
        fields(point, keys)
        require(integer(point["physical_bytes"], 1), "missing host allocation")
        space[name] = point["physical_bytes"]
        if mounted:
            initial = previous = check_helper(point)
    reader_peak = 0
    for stage in order:
        point = run["samples"][stage]
        fields(point, keys + " reader growth_bytes")
        host = point["physical_bytes"]
        require(integer(host, 1) and type(point["growth_bytes"]) is int
                and point["growth_bytes"] == host - space["before_mapping"], "invalid live allocation delta")
        space[stage] = host
        record = reader_values(point["reader"], stage, run["logical_bytes"], reader_peak)
        reader_peak = record["reader_peak_bytes"]
        if mounted:
            previous = check_helper(point, initial, previous)
            h = point["helper"]
            record.update(helper_cpu_ms=(h["user_cpu_us"] + h["system_cpu_us"]) / 1000,
                          helper_peak_bytes=previous, helper_growth_bytes=h["peak_rss_growth_bytes"])
        stages[stage] = record
    # Take the maximum inside each trial before taking any cross-trial median.
    peak = max(space[s] for s in order[:-1])
    ratio = run["payload_bytes_per_peak_backing_byte"]
    require(integer(run["max_open_physical_bytes"]) and peak == run["max_open_physical_bytes"]
            and positive(ratio) and isclose(ratio, run["logical_bytes"] / peak, rel_tol=1e-12),
            "inconsistent peak open allocation")
    space.update(peak=peak, growth=peak - space["before_mapping"])
    total = dict(reader_cpu_ms=sum(s["reader_cpu_ms"] for s in stages.values()), reader_peak_bytes=reader_peak)
    if mounted:
        if not scan_only:
            space["ejected"] = run["after_eject_physical_bytes"]
        total.update(helper_cpu_ms=sum(s["helper_cpu_ms"] for s in stages.values()),
                     helper_peak_bytes=previous, helper_growth_bytes=previous - initial)
    if not scan_only and "independent" in run:
        trial = run["independent"]
        fields(trial, "before_mapping samples max_open_physical_bytes payload_bytes_per_peak_backing_byte")
        fields(trial["samples"], " ".join(SCAN_STAGES))
        separate = measurements(dict(trial, logical_bytes=run["logical_bytes"]), mounted, scan_only=True)
        stages["independent"] = dict(separate["full"], peak_disk_bytes=separate["space"]["peak"])
    return dict(space=space, total=total, **stages)


def collect(runs, archives):
    require(type(archives) is dict and all(digest(archives.get(k)) for k in ENGINES)
            and archives["blood"] != archives["rust"], "invalid engine archives")
    require(type(runs) is list and runs, "missing live read trials")
    groups = {("native", None): []}
    groups.update({(engine, codec): [] for codec in CODECS for engine in ENGINES})
    match = ("logical_bytes", "reader_bytes", "payload_sha256", "macos", "architecture")
    separate = "independent" in runs[0]
    for run in runs:
        key = identity(run, archives)
        require(("independent" in run) == separate, "missing independent sequential read")
        require(all(run[k] == runs[0][k] for k in match), "different input, reader size or host")
        groups[key].append(measurements(run, key[1] is not None))
    require(all(groups.values()), "missing native control or live read configuration")
    rows = []
    for (engine, codec), trials in groups.items():
        data = {stage: {k: median(t[stage][k] for t in trials) for k in fields}
                for stage, fields in trials[0].items()}
        label = "Native APFS" if not codec else f"{engine.capitalize()} · {CODECS[codec][0]} {CODECS[codec][1]} KiB"
        rows.append(dict(engine=engine, codec=codec, label=label, trials=len(trials), **data))
    for row in rows:
        row["native_per_peak"] = rows[0]["space"]["peak"] / row["space"]["peak"]
        for stage in RANDOM + SCANS + (("independent",) if separate else ()):
            row[stage]["vs_native_pct"] = 100 * (row[stage]["wall_ms"] / rows[0][stage]["wall_ms"] - 1)
    info = {key: runs[0][key] for key in ("logical_bytes", "reader_bytes", "distinct_regions", "sample_count",
                                         "region_bytes", "architecture", "macos")}
    codecs = {key: f"{name} · {kib} KiB" for key, (name, kib) in CODECS.items()}
    return dict(**info, rows=rows, codecs=codecs, content_matched=True, independent_scan=separate)


def markdown(data):
    report = data["live_read"]
    rows = report["rows"]

    def mb(value):
        return f"{value / 1e6:.2f} MB"

    def latency(value):
        return f"{value:.0f} ns" if value < 1000 else f"{value / 1000:,.2f} µs"

    def relative(row, stage):
        return "—" if row["engine"] == "native" else f'{row[stage]["vs_native_pct"]:+.1f}%'

    lines = [
        "## How much space does an open file use?", "",
        f'The [mapping test](../bench/live_read/README.md) copied the same {mb(report["logical_bytes"])} '
        "file and a small executable reader to each destination. The reader mapped the file read-only. "
        "Each trial verified the same SHA-256 digest on both full scans and compared both copies byte for "
        "byte after reopening. SmartDisk used the builds profile with block sharing enabled.", "",
        "| Storage | Trials | Before mapping | Open peak | Peak change | Closed | Ejected | Space ratio |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        s = row["space"]
        eject = mb(s["ejected"]) if "ejected" in s else "—"
        ratio = f'{row["native_per_peak"]:.2f}×' if row["codec"] else "—"
        lines.append(f'| {row["label"]} | {row["trials"]} | {mb(s["before_mapping"])} | {mb(s["peak"])} '
                     f'| {s["growth"]:+,.0f} B | {mb(s["closed"])} | {eject} | {ratio} |')
    lines += [
        "", "Native allocation includes both files. Mounted allocation includes the whole backing store. "
        "Open peak is the highest of five checkpoints in each trial, starting before the first data access. "
        "Peak change compares that value with the same trial’s pre-mapping baseline. Shorter spikes can be "
        "missed. Columns show medians. Space ratio divides the native median open peak by the mounted one.", "",
        "### Random access", "",
        f'Each pass sampled {report["sample_count"]:,} single-byte loads across {report["distinct_regions"]:,} '
        "distinct 16 KiB regions. The repeat used the same offsets after both full scans. Each cell shows the "
        "median of trial values. Per-load p50 and p95 include clock overhead. Total time includes the sample "
        "digest.", "",
        "| Storage | First p50 / p95 | First total | vs APFS | Repeat p50 / p95 | Repeat total | vs APFS |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        cells = [row["label"]]
        for stage in RANDOM:
            r = row[stage]
            cells += [f'{latency(r["p50_ns"])} / {latency(r["p95_ns"])}', f'{r["wall_ms"]:.3f} ms',
                      relative(row, stage)]
        lines.append("| " + " | ".join(cells) + " |")
    lines += [
        "", "Native APFS reopened a recently written file. SmartDisk ejected, verified offline and remounted. "
        "Neither test flushed system or hardware caches. Time changes compare median elapsed times. "
        "The first scan follows the random probes, which can warm some pages.", "",
        "### Sequential reads including SHA-256 verification", "",
        "| Storage | First scan | vs APFS | First MiB/s | Second scan | vs APFS | Second MiB/s |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        cells = [row["label"]]
        for stage in SCANS:
            r = row[stage]
            cells += [f'{r["wall_ms"]:.2f} ms', relative(row, stage), f'{r["mib_per_s"]:,.1f}']
        lines.append("| " + " | ".join(cells) + " |")
    if report["independent_scan"]:
        lines += ["", "### First scan on a separate remount", "",
                  "This scan starts before any random reads. It includes SHA-256 verification. Native APFS "
                  "reopens the copy. System caches may still be warm. These measurements are separate from "
                  "the preceding read sequence and its resource totals.", "",
                  "| Storage | Elapsed | vs APFS | MiB/s | Open peak | Reader CPU | Helper CPU |",
                  "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
        for row in rows:
            r = row["independent"]
            helper = f'{r["helper_cpu_ms"]:.1f} ms' if row["codec"] else "—"
            lines.append(f'| {row["label"]} | {r["wall_ms"]:.2f} ms | {relative(row, "independent")} | '
                         f'{r["mib_per_s"]:,.1f} | {mb(r["peak_disk_bytes"])} | {r["reader_cpu_ms"]:.1f} ms | '
                         f'{helper} |')
    lines += [
        "", "### CPU and resident memory through close in the mixed read trial", "",
        "| Storage | Reader CPU | Reader peak RSS | Helper CPU | Helper peak RSS | Helper peak increase |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        r = row["total"]
        cells = [row["label"], f'{r["reader_cpu_ms"]:.2f} ms', f'{r["reader_peak_bytes"] / MIB:.1f} MiB']
        cells += ([f'{r["helper_cpu_ms"]:.2f} ms', f'{r["helper_peak_bytes"] / MIB:.1f} MiB',
                   f'{r["helper_growth_bytes"] / MIB:.2f} MiB'] if row["codec"] else ["—"] * 3)
        lines.append("| " + " | ".join(cells) + " |")
    return [*lines, "", "Reader CPU sums the timed stages. Helper CPU includes checkpoint activity. Peak RSS "
            "is cumulative for each process and may include file-backed pages from the mapping. Helper peak "
            "increase starts at the pre-mapping checkpoint after remount. System-wide cache and swap use "
            "were outside this test.", ""]
