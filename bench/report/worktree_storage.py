"""Validate and summarize independent, serial Otto compilations on a single volume."""
from math import isfinite
import re
from statistics import median
import apfs_cost


GIB = 1024**3
LABELS = {"native": "Native APFS", "blood": "Blood", "rust": "Rust"}
META = ("revision", "system", "machine", "rustc", "jobs", "incremental", "trees")
PROFILE = ("codec", "block_bytes", "capacity_bytes", "shared_blocks")
COUNTERS = ("user_cpu_us", "system_cpu_us", "peak_rss_bytes", "reads", "writes",
            "read_bytes", "written_bytes", "syncs", "commits", "errors")
COMMANDS = ("cold", "warm", "reopen-reuse")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def integer(value, minimum=0):
    return type(value) is int and value >= minimum


def duration(value, zero=False):
    return type(value) in (int, float) and isfinite(value) and (value >= 0 if zero else value > 0)


def metadata(run):
    require(type(run["schema"]) is int and run["schema"] == 1 and run["layout"] == "worktrees"
            and all(run[k] is True for k in ("verified", "objcopy_checked", "manifest_equal", "shared_registry")),
            "incomplete checkout verification")
    require(integer(run["trees"], 1) and run["trees"] <= 16 and integer(run["jobs"], 1)
            and run["jobs"] <= 4 and type(run["incremental"]) is bool and
            re.fullmatch("[0-9a-f]{40}", run["revision"]) and re.fullmatch("[0-9.]+", run["system"])
            and re.fullmatch(r"[a-zA-Z0-9_+-]+", run["machine"])
            and re.fullmatch(r"rustc [A-Za-z0-9.+-]+( \([A-Za-z0-9 .+-]+\))?", run["rustc"]),
            "invalid checkout metadata")
    require(run.get("signatures_checked") is (run["machine"] == "arm64"),
            "missing or incompatible checkout signature checks")
    cfg = run["config"]
    if cfg is None:
        return "native"
    require(cfg["id"] == "builds" and cfg["engine"] in ("blood", "rust")
            and re.fullmatch("[0-9a-f]{64}", cfg["engine_build"])
            and cfg["codec"] in ("lzbitmap", "lz4", "lzfse", "lzmesh", "lzraven", "raw")
            and integer(cfg["block_bytes"]) and cfg["block_bytes"] in (4096, 8192, 16384, 32768, 65536, 131072)
            and integer(cfg["capacity_bytes"], 1) and cfg["capacity_bytes"] % GIB == 0
            and 12 * run["trees"] + 4 <= cfg["capacity_bytes"] // GIB <= 4096
            and type(cfg["shared_blocks"]) is bool, "invalid checkout storage settings")
    return cfg["engine"]


def schedule(n, mounted):
    if mounted:
        yield "create", None
        yield "mount", None
    yield "before", 0
    for i in range(1, n + 1):
        for phase in ("cold", "warm", "built"):
            yield phase, i
    yield "readback", None
    if mounted:
        for phase in ("eject", "verify", "remount"):
            yield phase, None
    yield "reread", None
    for phase in ("reopen-exec", "reopen-reuse"):
        for i in range(1, n + 1):
            yield phase, i
    yield "reopened", n
    if mounted:
        yield "last_eject", None
        yield "last_verify", None


def sharing(row, cfg):
    raw = row["sharing"]
    keys = ("slots", "objects", "stored_bytes", "unshared_bytes")
    require(all(integer(raw[k], 1) for k in keys), "invalid sharing counters")
    slots, objects, stored, unshared = (raw[k] for k in keys)
    block = cfg["block_bytes"]
    repeats, saved = slots - objects, unshared - stored
    require(objects <= slots <= cfg["capacity_bytes"] // block and objects <= stored <= objects * block
            and repeats <= saved <= repeats * min(stored, block)
            and (objects != 1 or unshared == stored * slots)
            and (cfg["shared_blocks"] or repeats == 0), "inconsistent sharing counters")
    return dict(**{k: raw[k] for k in keys}, duplicates=repeats, saved_bytes=saved,
                saved_pct=100 * saved / unshared)


def helper_cpu(start, end):
    return sum(end[k] - start[k] for k in ("user_cpu_us", "system_cpu_us")) / 1e6


def helper(rows, cfg):
    """CPU and peak RSS through the last retained build, before the first hash sweep."""
    for phase in ("create", "mount", "before", "built", "eject", "verify", "remount",
                  "reopened", "last_eject", "last_verify"):
        for row in rows[phase]:
            require(integer(row["physical_bytes"], 1) and duration(row["helper_seconds"]),
                    "missing storage measurement")
    first = [*rows["mount"], *rows["before"], *rows["built"]]
    second = [*rows["remount"], *rows["reopened"]]
    for segment in (first, second):
        previous = dict.fromkeys(COUNTERS, 0)
        for row in segment:
            current = row["metrics"]
            require(integer(row["used_bytes"]) and row["used_bytes"] <= cfg["capacity_bytes"]
                    and all(integer(v) for v in current.values()) and current["errors"] == 0
                    and current["peak_rss_bytes"] > 0 and all(current[k] >= previous[k] for k in COUNTERS),
                    "helper error or regressing counters")
            previous = current
    start, end = rows["before"][0]["metrics"], first[-1]["metrics"]
    return dict(cpu_seconds=helper_cpu(start, end), peak_rss_bytes=end["peak_rss_bytes"],
                checkpoint_seconds=sum(r["helper_seconds"] for r in rows["built"]))


def summarize(run):
    n, cfg = run["trees"], run["config"]
    mounted = cfg is not None
    samples = run["samples"]
    plan = list(schedule(n, mounted))
    require(isinstance(samples, list) and len(samples) == len(plan), "incomplete checkout samples")
    rows = {}
    for row, (phase, tree) in zip(samples, plan):
        require(row["phase"] == phase and row.get("tree") == tree and (tree is None or integer(row["tree"]))
                and row.get("verified", True) is True and not row.get("storage_error")
                and not row.get("errors"), "unexpected checkout stage")
        if not mounted:
            require(not any(k in row for k in ("physical_bytes", "metrics", "sharing", "helper_seconds")),
                    "native checkout has mounted measurements")
        rows.setdefault(phase, []).append(row)

    for i in range(n):
        cold = rows["cold"][i]
        for phase in (*COMMANDS, "reopen-exec"):
            row = rows[phase][i]
            require(row["verified"] is True and row["tag"] == f"edit-{i+1}"
                    and integer(row["binary_bytes"], 1) and row["binary_bytes"] == cold["binary_bytes"],
                    "unverified checkout executable")
            if phase == "reopen-exec":
                continue
            warm = phase != "cold"
            require(duration(row["seconds"]) and all(duration(row[k], True) for k in ("user_seconds", "system_seconds"))
                    and row["fresh"] is warm and integer(row["artifacts"], 1)
                    and row["artifacts"] == cold["artifacts"] and integer(row["fresh_artifacts"])
                    and row["fresh_artifacts"] <= row["artifacts"]
                    and (row["fresh_artifacts"] == row["artifacts"]) == warm, "invalid compiler timing or cache status")

    fields = ("files", "logical_bytes", "stat_allocated_bytes")
    snapshots = [*rows["before"], *rows["built"], *rows["reopened"]]
    for row in [*snapshots, *rows["readback"], *rows["reread"]]:
        require(duration(row["seconds"]) and all(integer(row[k]) for k in fields)
                and (all(row[k] == 0 for k in fields) if row["phase"] == "before" else all(row[k] for k in fields)),
                "invalid checkout inventory")
    for row in snapshots:
        require(integer(row["host_bytes"]) and row["host_bytes"] ==
                (row["physical_bytes"] if mounted else apfs_cost.host(row)),
                "host consumption must include the complete retained output")
    for previous, current in zip(snapshots, rows["built"]):
        require(all(current[k] > previous[k] for k in fields), "missing cumulative checkout output")
    last = rows["built"][-1]
    require(rows["reread"][0]["verified"] is True and all(
        rows[phase][0][k] == last[k] for phase in ("readback", "reread") for k in ("logical_bytes", "files")),
        "checkout manifest totals changed")

    counts = None
    reads = [rows[phase][0] for phase in ("readback", "reread")]
    if any("earlier_matches" in r for r in reads):
        counts = reads[0]["earlier_matches"]
        require(isinstance(counts, list) and len(counts) == n, "incomplete checkout match counts")
        for part in reads:
            values = part["earlier_matches"]
            require(isinstance(values, list) and values == counts, "checkout matches changed after reopen")
            for i, match in enumerate(values):
                prev = snapshots[i]
                point = rows["built"][i]
                require(isinstance(match, dict) and set(match) == {"files", "bytes"}
                        and integer(match["files"]) and integer(match["bytes"])
                        and match["files"] <= point["files"] - prev["files"]
                        and match["files"] <= match["bytes"] <= point["logical_bytes"] - prev["logical_bytes"]
                        and bool(match["files"]) == bool(match["bytes"]) and (i or match["files"] == 0),
                        "invalid checkout match counts")
    helper_totals = helper(rows, cfg) if mounted else None
    points = []
    matched_files = matched_bytes = 0
    for i, point in enumerate(rows["built"]):
        detail = {k: point[k] for k in ("tree", *fields, "host_bytes")}
        if "apfs_unique_bytes" in point:
            detail.update({k: point[k] for k in apfs_cost.FIELDS})
        if counts:
            matched_files += counts[i]["files"]
            matched_bytes += counts[i]["bytes"]
            detail.update(matched_files=matched_files, matched_bytes=matched_bytes)
        detail.update(cold_seconds=rows["cold"][i]["seconds"], warm_seconds=rows["warm"][i]["seconds"],
                      reopen_seconds=rows["reopen-reuse"][i]["seconds"])
        for phase, label in (("cold", "cold"), ("warm", "warm"), ("reopen-reuse", "reopen")):
            timing = rows[phase][i]
            detail[label + "_cpu_seconds"] = timing["user_seconds"] + timing["system_seconds"]
        if mounted:
            # One checkpoint brackets both builds. Do not attribute all the
            # helper's CPU to either command or mix in the second mount.
            detail["helper_cpu_seconds"] = helper_cpu(snapshots[i]["metrics"], point["metrics"])
            detail["helper_peak_rss_bytes"] = point["metrics"]["peak_rss_bytes"]
        points.append(detail)
    commands = [sample for phase in COMMANDS for sample in rows[phase]]
    result = dict(points=points, engine_build=cfg["engine_build"] if mounted else None,
                  host_bytes=last["host_bytes"], logical_bytes=last["logical_bytes"],
                  cargo_seconds=sum(r["seconds"] for r in commands),
                  cargo_cpu_seconds=sum(r["user_seconds"] + r["system_seconds"] for r in commands),
                  helper=helper_totals,
                  sharing=sharing(rows["verify"][0], cfg) if mounted else None,
                  last_sharing=sharing(rows["last_verify"][0], cfg) if mounted else None)
    for key in ("cold_seconds", "warm_seconds", "reopen_seconds"):
        result[key] = median(p[key] for p in points)
    return result


def storage_comparison(result, native):
    baseline = native["host_bytes"]
    saved = baseline - result["host_bytes"]
    result.update(native_per_host=baseline / result["host_bytes"], saved_bytes=saved,
                  saved_pct=100 * saved / baseline)


def collect(raw):
    """Keep only verified numeric results, known labels and comparable project settings."""
    groups = []
    names = set()
    try:
        require(isinstance(raw["groups"], list) and raw["groups"], "no checkout comparisons")
        for group in raw["groups"]:
            name, runs = group["name"], group["runs"]
            require(re.fullmatch(r"[\w .+()·,–%-]{1,96}", name) and name.strip() and name not in names,
                    "invalid or duplicate checkout group name")
            names.add(name)
            require(isinstance(runs, list) and 2 <= len(runs) <= 3, "need native and mounted checkouts")
            sides, meta, profile = {}, None, None
            for run in runs:
                side = metadata(run)
                require(side not in sides, "duplicate checkout side")
                current = {k: run[k] for k in META}
                require(meta is None or meta == current, "checkout source, toolchain or settings differ")
                meta = current
                if side != "native":
                    current = {k: run["config"][k] for k in PROFILE}
                    require(profile is None or profile == current, "different checkout storage profiles")
                    profile = current
                sides[side] = summarize(run)
            require("native" in sides and profile, "missing native or mounted checkout data")
            native = sides["native"]
            for side in sides.values():
                storage_comparison(side, native)
                hits = dict(cold=0, warm=0, reopen=0)
                elapsed = reference = 0
                for point, base in zip(side["points"], native["points"]):
                    storage_comparison(point, base)
                    for phase in hits:
                        key = phase + "_seconds"
                        hits[phase] += int(point[key] <= base[key] * 1.05)
                        elapsed += point[key]
                        reference += base[key]
                    point.update(within_5pct=hits.copy(), total_seconds=elapsed,
                                 total_delta_pct=100 * (elapsed / reference - 1))
                for phase in ("cargo", "cold", "warm", "reopen"):
                    key = phase + "_seconds"
                    side[phase + "_delta_pct"] = 100 * (side[key] / native[key] - 1)
            groups.append(dict(name=name, sides={k: sides[k] for k in LABELS if k in sides}, **meta, **profile))
    except (AttributeError, KeyError, IndexError, OverflowError, TypeError) as exc:
        raise ValueError("incomplete checkout evidence") from exc
    return dict(groups=groups)


def markdown(data):
    lines = [
        "## What happens when several Otto builds stay on disk?", "",
        "Each checkout compiled the same commit from empty output directories with its own small source edit. "
        "All earlier builds stayed on one filesystem. The identical-copy test measures a different workload.", "",
        "Each row covers one serial trial. Total Cargo time includes cold builds, immediate repeats and repeats "
        "after reopening. Phase times are medians per checkout. Percentages compare elapsed time with native APFS. "
        "Every repeat reused all compiler artifacts. Full output checks and executable probes ran outside the timers.", ""
    ]
    for group in data["trees"]["groups"]:
        sides = group["sides"]
        engines = [k for k in sides if k != "native"]
        sharing_mode = "on" if group["shared_blocks"] else "off"
        incremental = "on" if group["incremental"] else "off"
        lines += [
            f'### {group["name"]}', "",
            f'{group["trees"]} checkouts · {group["jobs"]} jobs · incremental {incremental} · '
            f'{group["codec"]} · {group["block_bytes"] // 1024} KiB · block sharing {sharing_mode}', "",
            "| Storage | Host GiB | Native / host | Saved GiB | Total Cargo | Cold | Warm | Reopened |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
        for key, side in sides.items():
            def elapsed(phase):
                text = f'{side[phase + "_seconds"]:,.3f} s'
                return text if key == "native" else text + f' ({side[phase + "_delta_pct"]:+.1f}%)'

            times = " | ".join(elapsed(k) for k in ("cargo", "cold", "warm", "reopen"))
            lines.append(f'| {LABELS[key]} | {side["host_bytes"]/GIB:.2f} | {side["native_per_host"]:.2f}× '
                         f'| {side["saved_bytes"]/GIB:.2f} | {times} |')
        lines.extend(["", "The counts compare each command against the same checkout on native APFS. "
                      "A pass takes at most 105% of its control time. The runs were serial. "
                      "Background load and cache state can differ between configurations.", "",
                      "| Storage | Cold within 5% | Warm within 5% | Reopened within 5% | Cargo CPU |",
                      "| --- | ---: | ---: | ---: | ---: |"])
        for key, side in sides.items():
            counts = side["points"][-1]["within_5pct"]
            hits = " | ".join("—" if key == "native" else f'{counts[k]}/{group["trees"]}'
                              for k in ("cold", "warm", "reopen"))
            lines.append(f'| {LABELS[key]} | {hits} | {side["cargo_cpu_seconds"]:,.1f} s |')
        lines.extend(["", "| Retained | Native GiB | " + " | ".join(
            f"{LABELS[k]} GiB | Native / {LABELS[k]}" for k in engines) + " |",
            "| ---: | ---: |" + " ---: | ---: |" * len(engines)])
        for i, point in enumerate(sides["native"]["points"]):
            cells = [f'{point["tree"]}', f'{point["host_bytes"]/GIB:.2f}']
            for k in engines:
                sample = sides[k]["points"][i]
                cells.extend([f'{sample["host_bytes"]/GIB:.2f}', f'{sample["native_per_host"]:.2f}×'])
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")
        lines += [
            "<details>", "<summary>Clean build elapsed and CPU seconds by checkout</summary>", "",
            "Each cell gives elapsed seconds / Cargo process tree CPU seconds. CPU across several cores can exceed "
            "elapsed time. Helper CPU is recorded separately. A long wait can reflect I/O or scheduling delays. "
            "These measurements alone cannot separate them.", "",
            "| Checkout | " + " | ".join(LABELS[k] for k in sides) + " |",
            "| ---: |" + " ---: |" * len(sides),
        ]
        for index in range(group["trees"]):
            values = [row["points"][index] for row in sides.values()]
            costs = (f'{p["cold_seconds"]:.2f} / {p["cold_cpu_seconds"]:.2f}' for p in values)
            lines.append(f"| {index+1} | " + " | ".join(costs) + " |")
        lines += ["", "</details>", ""]
        native = sides["native"]
        final = native["points"][-1]
        if "matched_bytes" in final:
            lines += [
                f'In the native control, {final["matched_files"]:,} nonempty files '
                f'({final["matched_bytes"]/GIB:.2f} GiB, '
                f'{100*final["matched_bytes"]/native["logical_bytes"]:.1f}% of logical output) '
                'matched a whole file from an earlier checkout by size and SHA-256. Each inode counts once. '
                'These matching bytes can overlap with APFS clones and compressed block savings.', ""
            ]
        for k in engines:
            helper, verified = sides[k]["helper"], sides[k]["sharing"]
            lines += [
                f'{LABELS[k]} used {helper["cpu_seconds"]:,.1f} helper CPU seconds through the last build checkpoint '
                f'and peaked at {helper["peak_rss_bytes"]/1024**2:,.1f} MiB RSS. Offline verification counted '
                f'{verified["duplicates"]:,} repeated block references, saving '
                f'{verified["saved_bytes"]/1024**2:,.2f} MiB of encoded payload.', ""
            ]
    lines += [
        "Native storage counts each inode and each fully shared APFS data fork once. Diverged clones can "
        "still share some blocks. Mounted storage includes the whole "
        "backing store after checkpoint. Both exclude sources and the private registry. Payload savings already "
        "contribute to the measured host totals. Different branches or concurrent builds may behave differently.", ""
    ]
    return lines
