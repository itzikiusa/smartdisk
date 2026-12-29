"""Matched read prefetch and decompression variants on the mapped executable."""
from statistics import median

from live_read import CODECS, fields, identity, integer, measurements, require


def variant(case):
    fields(case, "lanes kib ahead runs")
    lanes, kib, ahead = (case[k] for k in ("lanes", "kib", "ahead"))
    require(all(integer(n) for n in (lanes, kib, ahead)), "invalid read settings")
    if not lanes:
        require(not kib and not ahead, "invalid native read label")
        return "Native APFS"
    require(lanes in (1, 4) and kib in (128, 256, 512, 1024) and ahead in (0, 1, 2, 4),
            "unexpected read settings")
    label = "serial" if lanes == 1 else "4 lanes"
    return f"{kib} KiB · {ahead} ahead · {label}"


def summarize(label, stats, traffic):
    def middle(key, metric):
        return median(s[key][metric] for s in stats)

    row = dict(label=label, scattered_ms=middle("random", "wall_ms"),
               p95_us=middle("random", "p95_ns") / 1000, full_ms=middle("full", "wall_ms"),
               repeat_ms=middle("repeat", "wall_ms"), peak_disk_bytes=middle("space", "peak"))
    if traffic:
        row.update(read_bytes=median(traffic), helper_cpu_ms=middle("total", "helper_cpu_ms"),
                   peak_rss_bytes=middle("total", "helper_peak_bytes"))
    if "independent" in stats[0]:
        row["independent_ms"] = middle("independent", "wall_ms")
    return row


def collect(raw, archives, rewrite):
    seen, series = set(), []
    reader_sizes = {}
    for group in raw:
        fields(group, "codec cases", "independent")
        codec = group["codec"]
        separate = group.get("independent", False)
        require(type(separate) is bool and codec in CODECS and (codec, separate) not in seen
                and len(group["cases"]) >= 2, "invalid read group")
        seen.add((codec, separate))
        rows, labels = [], set()
        count = len(group["cases"][0]["runs"])
        require(count > 0, "no read trials")
        for i, case in enumerate(group["cases"]):
            label = variant(case)
            mounted = i > 0
            require(bool(case["lanes"]) == mounted and label not in labels and len(case["runs"]) == count,
                    "duplicated or unbalanced read group")
            labels.add(label)
            stats, traffic = [], []
            for run in case["runs"]:
                require(("independent" in run) == separate, "wrong read probe version")
                reader_size = reader_sizes.setdefault(separate, run["reader_bytes"])
                expected = ("rust", codec) if mounted else ("native", None)
                require(identity(run, archives) == expected and run["reader_bytes"] == reader_size
                        and all(run[k] == rewrite[k] for k in ("architecture", "macos", "logical_bytes"))
                        and run["payload_sha256"] == rewrite["artifact_sha256"], "mismatched read trial")
                stats.append(measurements(run, mounted))
                if mounted:
                    traffic.append(run["samples"]["random"]["helper"]["read_bytes"])
            rows.append(summarize(label, stats, traffic))
        name, block = CODECS[codec]
        label = f"{name} {block} KiB" + (" · repeat with separate scan" if separate else "")
        series.append(dict(name=label, cases=rows, trials=count))
    return series


def markdown(data):
    if not data.get("read_tuning"):
        return
    yield "## Read size, read-ahead and parallel decoding\n"
    yield ("These Rust helper experiments use the same executable as the rewrite trial. The first pass touches "
           "4,096 scattered regions of 16 KiB after remount, then scans the entire file twice. Native APFS "
           "reopens the file. Host caches may remain warm. The helper can request additional virtual disk "
           "bytes for metadata and read-ahead. Its CPU and peak resident memory cover the mixed read trial. "
           "The separate scan, where shown, runs before random reads on a fresh remount.\n")
    for group in data["read_tuning"]:
        yield f'**{group["name"]}** · Medians of {group["trials"]} trials for each setting.\n'
        yield "| Requested transfer, read-ahead count, decoder | Scattered | p95 per touch | Virtual reads during scattered pass | Scan | Repeat | Separate scan | Helper CPU | Helper peak RSS |"
        yield "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
        for c in group["cases"]:
            reads = f'{c["read_bytes"]/1e6:.0f} MB' if "read_bytes" in c else "—"
            cpu = f'{c["helper_cpu_ms"]:.1f} ms' if "helper_cpu_ms" in c else "—"
            separate = f'{c["independent_ms"]:.1f} ms' if "independent_ms" in c else "—"
            rss = f'{c["peak_rss_bytes"]/2**20:.1f} MiB' if "peak_rss_bytes" in c else "—"
            yield (f'| {c["label"]} | {c["scattered_ms"]:.2f} ms | {c["p95_us"]:.2f} µs | {reads} | '
                   f'{c["full_ms"]:.1f} ms | {c["repeat_ms"]:.1f} ms | {separate} | {cpu} | {rss} |')
        yield ""
