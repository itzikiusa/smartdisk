"""Validate interleaved Otto evidence and retain only mapped, aggregate measurements."""
from collections import defaultdict
from itertools import combinations
from math import isfinite
import re
from statistics import median
import apfs_cost

ORDINARY, SPLIT, DELTA = "ordinary", "native-binary", "delta-link"
LINKS = ("cold", "edit", "restore", "reopen-edit", "reopen-restore")
COMMANDS = ("cold", "unchanged", "edit", "warm", "restore", "core-tests")
PATCH = ("bytes", "old_bytes", "changed_bytes", "block_bytes", "write_calls", "stage_ns", "patch_ns",
         "publish_ns", "clone_ns", "compare_ns", "copy_ns", "verify_ns", "sync_ns", "post_sync_verify_ns")
PEAK = ("native_peak_bytes", "native_peak_allocated_bytes", "native_final_bytes")
TIMERS = ("read_ns", "write_ns", "commit_ns", "save_ns", "fetch_ns", "write_fetch_ns",
          "encode_ns", "checkpoint_ns", "write_commit_ns")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def integer(n, minimum=0):
    return type(n) is int and n >= minimum


def seconds(n, zero=False):
    return type(n) in (float, int) and isfinite(n) and (n >= 0 if zero else n > 0)


def cpu(row):
    return row["user_seconds"] + row["system_seconds"]


def checked_time(row):
    # The optional launchers return only after a separate output check.
    # Add it per sample before any pairing or aggregation.
    return row["seconds"] + (row["wrapper_verify_seconds"] if "generation" in row else 0)


def settings(record, names):
    keys = ("revision", "rustc", "system", "machine", "jobs", "edits", "incremental", "keep_debug_info")
    s = {k: record[k] for k in keys}
    s["edit_mode"] = record.get("edit_mode", "tag")
    require(record["verified"] is True and record["objcopy_checked"] is True
            and re.fullmatch("[a-f0-9]{40}", s["revision"]) and re.fullmatch(r"rustc [\w .()+-]+", s["rustc"])
            and re.fullmatch(r"[0-9.]+", s["system"]) and re.fullmatch(r"[\w-]+", s["machine"])
            and integer(s["jobs"], 1) and s["jobs"] <= 4 and integer(s["edits"], 1) and s["edits"] <= 20
            and type(s["incremental"]) is type(s["keep_debug_info"]) is bool
            and s["edit_mode"] in ("tag", "synthetic-code-size"), "invalid paired project settings")
    n = len(names)
    require(2 <= n <= 15 and names[0] == "native" and set(names) == set(record["trials"])
            and len({k.lower() for k in names}) == n
            and all(re.fullmatch("[A-Za-z][A-Za-z0-9_-]{0,31}", k) for k in names), "invalid paired labels")
    # JSON object keys can be sorted. Use the recorded cold order for the design.
    def order(i):
        offsets = [0] + [d for j in range(1, n) for d in (j, -j)]
        row = [names[(i + d) % n] for d in offsets[:n]]
        return row[::-1] if n % 2 and (i // n) % 2 else row

    expected = [("cold", None, names)] + [("unchanged", None, order(i)) for i in range(1, 4)]
    expected += [(p, f"edit-{i}", order(i)) for i in range(s["edits"]) for p in ("edit", "warm")]
    expected += [("restore", None, order(s["edits"])), ("core-tests", None, order(s["edits"] + 1))]
    require([(r["phase"], r["tag"], r["order"]) for r in record["schedule"]] == expected,
            "unmatched paired schedule")
    return s


def check_metrics(m):
    require(all(integer(m[k]) for k in ("errors", "user_cpu_us", "system_cpu_us", "written_bytes"))
            and m["errors"] == 0 and integer(m["peak_rss_bytes"], 1), "invalid helper metrics")


def helper(rows):
    samples = [r["helper"] for r in rows]
    metrics = [h["metrics"] for h in samples]
    parts = [h["parts_ns"] for h in samples]
    for h, m, p in zip(samples, metrics, parts):
        check_metrics(m)
        require(seconds(h["checkpoint_seconds"]) and integer(h["physical_bytes"], 1)
                and m["cpu_ms"] == (m["user_cpu_us"] + m["system_cpu_us"]) / 1000, "invalid helper cost")
        if p is None:
            require(not any(k in m for k in TIMERS), "missing timing breakdown")
            continue
        require(all(integer(m[k]) for k in TIMERS) and m["write_commit_ns"] <= m["commit_ns"]
                and 0 <= m["fetch_ns"] - m["write_fetch_ns"] <= m["read_ns"], "invalid helper timing")
        expected = dict(codec_dispatch=m["encode_ns"] - m["save_ns"] - m["write_fetch_ns"],
                        save=m["save_ns"], write_fetch=m["write_fetch_ns"],
                        write_other=m["write_ns"] - m["encode_ns"] - m["write_commit_ns"],
                        read=m["read_ns"], commit=m["commit_ns"], checkpoint=m["checkpoint_ns"])
        require(min(expected.values()) >= 0 and p == dict(expected, backend=sum(expected.values())),
                "helper timing double count")
    require(all((p is None) == (parts[0] is None) for p in parts), "incomplete timing series")
    return dict(cpu_s=median(m["cpu_ms"] for m in metrics) / 1000,
                peak_rss_bytes=max(m["peak_rss_bytes"] for m in metrics),
                written_bytes=median(m["written_bytes"] for m in metrics),
                checkpoint_s=median(h["checkpoint_seconds"] for h in samples),
                parts_ns={k: median(p[k] for p in parts) for k in parts[0]} if parts[0] else None)


def storage(trial, stages, layout, mounted):
    result = {}
    for phase in ("before", "built", "edited", "tested"):
        row = stages[phase][0]
        cache = row["physical_bytes"] if mounted else apfs_cost.host(row)
        native = row.get("native_bytes", 0)
        minimum = int(phase != "before")
        require(integer(cache, minimum) and integer(row["logical_bytes"], minimum)
                and integer(row["files"], minimum) and integer(native)
                and ("combined_bytes" in row) == ("native_bytes" in row) == (layout == SPLIT),
                "missing or misclassified storage")
        if layout == SPLIT:
            apfs_cost.check_split(row)
            require(native >= minimum and integer(row["native_logical"], minimum) and cache + native == row["combined_bytes"],
                    "incomplete native executable cost")
        host = cache + native
        logical = row["logical_bytes"] + row.get("native_logical", 0)
        if minimum:
            summary = trial["summary"]["storage"][phase]
            require(host == summary["host_bytes"] and logical == summary["logical_bytes"]
                    and summary["logical_per_host"] == logical / host, "incorrect allocation summary")
        result[phase] = dict(host_bytes=host, logical_bytes=logical, cache_bytes=cache, native_bytes=native)
    return result


def publication(trial, rows):
    links = [r for r in rows if r["phase"] in LINKS]
    previous = 0
    for row in links:
        d = row["delta"]
        require(all(integer(d[k]) for k in PATCH + PEAK) and d["verified"] is True and d["block_bytes"] > 0
                and d["post_sync_verify_ns"] > 0
                and d["cloned"] is bool(previous) and d["old_bytes"] == previous
                and d["bytes"] == row.get("binary_bytes", d["bytes"]) > 0
                and d["changed_bytes"] <= d["bytes"] and (previous or d["changed_bytes"] == d["bytes"])
                and d["native_peak_bytes"] >= d["bytes"] and d["native_final_bytes"] == 0,
                "invalid clone publication")
        previous = d["bytes"]
    peak = {k: max(r["delta"][k] for r in links) for k in PEAK}
    require(all(peak[k] == trial[k] for k in PEAK)
            and all(r["native_scratch_bytes"] == 0 for r in rows
                    if r["phase"] in ("before", "built", "edited", "tested", "reopened")), "invalid scratch gauge")
    edits = [r["delta"] for r in links if r["phase"] == "edit"]
    values = {k: median(d[k] for d in edits) for k in PATCH}
    return dict(values, **peak, changed_fraction=median(d["changed_bytes"] / d["bytes"] for d in edits))


def check_commands(rows, layout, s):
    generation = index = 0
    binary = inode = None
    for r in rows:
        p = r["phase"]
        if p not in COMMANDS and not p.startswith("reopen-"):
            continue
        require(r["verified"] is True and seconds(r["seconds"]), "invalid command result")
        if p in COMMANDS:
            require(all(seconds(r[k], zero=True) for k in ("user_seconds", "system_seconds")), "invalid Cargo CPU")
        else:
            require(r["fresh"] is (p in ("reopen-reuse", "reopen-warm")), "wrong post-remount reuse")
            if p == "reopen-reuse":
                require(seconds(r["before_wrapper_verify_seconds"]), "missing remount verification")
        if p in ("edit", "warm", "reopen-edit", "reopen-warm"):
            require(r["tag"] == f"edit-{index}", "wrong edit tag")
            if p in ("edit", "warm"):
                arms = (8, 256, 32, 512, 64, 128)[index % 6] + index // 6
                require(r.get("synthetic_arms") == (arms if s["edit_mode"] == "synthetic-code-size" else None),
                        "wrong source edit mode")
            index += int(p in ("warm", "reopen-warm"))
        if p in LINKS:
            generation += 1
            inode = r.get("same_inode")
            if p in COMMANDS:
                binary = r["binary_bytes"]
                require(integer(binary, 1) and r["strip"] in ("none", "debuginfo", "symbols")
                        and s.setdefault("strip", r["strip"]) == r["strip"]
                        and (not s["keep_debug_info"] or r["strip"] == "none"), "mismatched executable settings")
            else:
                binary = r["delta"]["bytes"]
        elif p == "core-tests":
            require(integer(r["tests_passed"], 1) and s.setdefault("tests_passed", r["tests_passed"]) == r["tests_passed"],
                    "inconsistent core suite")
        elif p in COMMANDS:
            require(r["binary_bytes"] == binary, "unchanged binary size changed")
        require(("generation" in r) == (layout != ORDINARY) and ("delta" in r) == (layout == DELTA and p in LINKS),
                "wrong publication layout")
        if layout != ORDINARY:
            require(integer(r["generation"], 1) and r["generation"] == generation and type(inode) is bool
                    and r["same_inode"] is inode
                    and seconds(r["wrapper_verify_seconds"]), "invalid executable generation")
        if layout == DELTA and ("public_bytes" in r or not inode):
            require(r["public_bytes"] == (0 if inode else binary) and integer(r["public_allocated_bytes"])
                    and (not inode or not r["public_allocated_bytes"]), "wrong public copy measurement")


def case(name, trial, s):
    layout, cfg = trial.get("layout", ORDINARY), trial["config"]
    mounted = cfg is not None
    require(trial["verified"] is True and layout in (ORDINARY, SPLIT, DELTA)
            and (name == "native") == (not mounted and layout == ORDINARY), "missing ordinary native control")
    if mounted:
        require(cfg["engine"] in ("rust", "blood") and re.fullmatch("[a-f0-9]{64}", cfg["engine_build"])
                and cfg["codec"] in ("lzbitmap", "lz4", "lzfse", "lzmesh", "lzraven", "raw")
                and cfg["block_bytes"] in (4096, 8192, 16384, 32768, 65536, 131072)
                and type(cfg["shared_blocks"]) is bool
                and all(s.setdefault(k, cfg[k]) == cfg[k] for k in ("codec", "block_bytes", "shared_blocks")),
                "unmatched storage configuration")
    rows = trial["samples"]
    phases = ["before", "cold", "built"] + ["unchanged"]*3 + ["edit", "warm"]*s["edits"]
    phases += ["restore", "edited", "core-tests", "tested", "readback"]
    if mounted:
        probes = ["reopen-reuse"] if layout != ORDINARY else []
        if layout == DELTA:
            probes += ["reopen-edit", "reopen-warm", "reopen-restore"]
        phases = ["create", "mount"] + phases + ["eject", "verify", "remount"] + probes
        phases += ["reread", "reopened", "last_eject", "last_verify"]
    require([r["phase"] for r in rows] == phases, "missing or reordered trial stage")
    stages = defaultdict(list)
    for r in rows:
        stages[r["phase"]].append(r)
        require(r.get("verified", True) is True and not any(r.get(k) for k in
                ("storage_error", "errors", "cleanup_pending", "verification_required")),
                "failed paired stage")
        if "metrics" in r:
            check_metrics(r["metrics"])
    check_commands(rows, layout, s)
    read = stages["readback"][0]
    require(seconds(read["seconds"]) and all(read[k] == stages["tested"][0][k] for k in ("files", "logical_bytes"))
            and (layout == DELTA or re.fullmatch("[a-f0-9]{64}", read["sha256"])), "invalid readback")
    if mounted:
        for p in ("create", "mount", "before", "built", "edited", "tested", "eject", "verify",
                  "remount", "reopened", "last_eject", "last_verify"):
            r = stages[p][0]
            require(seconds(r["helper_seconds"]) and integer(r["physical_bytes"], 1), "invalid volume checkpoint")
        for sequence in (("mount", "before", "built", "edited", "tested"), ("remount", "reopened")):
            gauges = [stages[p][0]["metrics"] for p in sequence]
            require(all(a[k] <= b[k] for a, b in zip(gauges, gauges[1:])
                        for k in ("peak_rss_bytes", "written_bytes", "user_cpu_us", "system_cpu_us")),
                    "helper counters regressed")
        reread = stages["reread"][0]
        require(seconds(reread["seconds"]) and all(read.get(k) == reread.get(k)
                for k in ("files", "logical_bytes", "sha256")), "remount readback mismatch")
    edits, warm = stages["edit"], stages["warm"]
    for p in COMMANDS:
        m = trial["summary"][p]
        require(m["count"] == len(stages[p]) and m["median_seconds"] == median(r["seconds"] for r in stages[p])
                and m["median_cpu_seconds"] == median(cpu(r) for r in stages[p]), "incorrect timing summary")
    require(all(("helper" in r) == mounted for r in edits), "incorrect helper attribution")
    result = dict(label=name, layout=layout, engine=cfg["engine"] if mounted else "native",
                  engine_build=cfg["engine_build"] if mounted else None, storage=storage(trial, stages, layout, mounted),
                  edit_s=median(r["seconds"] for r in edits), warm_s=median(r["seconds"] for r in warm),
                  checked_edit_s=median(checked_time(r) for r in edits),
                  checked_warm_s=median(checked_time(r) for r in warm),
                  cpu_s=median(cpu(r) for r in edits), binary_bytes=median(r["binary_bytes"] for r in edits),
                  helper=helper(edits) if mounted else None, readback_s=read["seconds"],
                  reread_s=reread["seconds"] if mounted else None,
                  wrapper_verify_s=median(r["wrapper_verify_seconds"] for r in edits) if layout != ORDINARY else None,
                  delta=publication(trial, rows) if layout == DELTA else None)
    if layout != ORDINARY:
        result["same_inode_edits"] = sum(r["same_inode"] for r in edits)
        if "public_bytes" in edits[0]:
            for field in ("public_bytes", "public_allocated_bytes"):
                result[field] = median(r[field] for r in edits)
        if mounted:
            probe = stages["reopen-reuse"][0]
            result["reuse_s"] = probe["seconds"]
            result["reuse_checks_s"] = probe["before_wrapper_verify_seconds"] + probe["wrapper_verify_seconds"]
    summary = trial["summary"]["edit"]
    require(result["binary_bytes"] == summary["median_binary_bytes"]
            and result["wrapper_verify_s"] == summary.get("median_wrapper_verify_seconds"), "invalid edit summary")
    if mounted:
        h = result["helper"]
        require(h["written_bytes"] == summary["median_metrics"]["written_bytes"]
                and h["cpu_s"] == summary["median_metrics"]["cpu_ms"] / 1000
                and h["parts_ns"] == summary.get("median_parts_ns")
                and h["peak_rss_bytes"] == summary["max_peak_rss_bytes"], "invalid helper summary")
    return result, edits


def group(item):
    record = item["record"]
    names = record["schedule"][0]["order"]
    s = settings(record, names)
    cases, edits = {}, {}
    for name in names:
        cases[name], edits[name] = case(name, record["trials"][name], s)
    comparisons = record["comparisons"]
    expected = list(combinations(names, 2))
    require([(c["baseline"], c["candidate"]) for c in comparisons] == expected, "missing paired comparisons")
    for c, (a, b) in zip(comparisons, expected):
        require(len(c["edits"]) == s["edits"], "incomplete pairs")
        for row, x, y in zip(c["edits"], edits[a], edits[b]):
            require(row["tag"] == x["tag"] == y["tag"] and row["baseline_seconds"] == x["seconds"]
                    and row["candidate_seconds"] == y["seconds"]
                    and row["delta_seconds"] == y["seconds"] - x["seconds"]
                    and row["delta_percent"] == 100 * (y["seconds"] / x["seconds"] - 1)
                    and row["delta_cpu_seconds"] == cpu(y) - cpu(x)
                    and row["delta_binary_bytes"] == y["binary_bytes"] - x["binary_bytes"], "incorrect edit pair")
        for key in ("delta_seconds", "delta_percent", "delta_cpu_seconds", "delta_binary_bytes"):
            require(c["median_" + key] == median(row[key] for row in c["edits"]), "incorrect paired median")
        for phase in ("built", "edited", "tested"):
            left, right = (cases[k]["storage"][phase]["host_bytes"] for k in (a, b))
            pair = c["storage"][phase]
            require(pair["delta_host_bytes"] == right - left and pair["baseline_per_candidate"] == left / right,
                    "incorrect storage comparison")
    for name, row in cases.items():
        for prefix, clock in (("", lambda r: r["seconds"]), ("checked_", checked_time)):
            times = [(clock(x), clock(y)) for x, y in zip(edits["native"], edits[name])]
            row[prefix + "delta_s"] = median(b - a for a, b in times)
            row[prefix + "delta_pct"] = median(100 * (b / a - 1) for a, b in times)
            row[prefix + "within_5pct"] = sum(b <= 1.05 * a for a, b in times)
        for phase, cost in row["storage"].items():
            base = cases["native"]["storage"][phase]["host_bytes"]
            cost["ratio"] = base / cost["host_bytes"] if phase != "before" else None
    return dict(id=item["id"], label=item["label"], settings=s, cases=list(cases.values()))


def collect(raw):
    """Keep groups independent, even when the same engine archive serves several builds."""
    try:
        items = raw["runs"]
        require(items and len({r["id"] for r in items}) == len(items)
                and all(re.fullmatch(r"[\w.-]{1,64}", r["id"])
                        and re.fullmatch(r"[\w .()+,:=×%·–—/&-]{1,96}", r["label"])
                        and not r["label"].startswith("/") and "//" not in r["label"] for r in items),
                "invalid paired run labels")
        return dict(runs=[group(item) for item in items])
    except (KeyError, IndexError, TypeError, ArithmeticError) as exc:
        raise ValueError("malformed paired evidence") from exc


def markdown(data):
    lines = ["## Matched Otto edits", "",
             "Each edit ran once per case in rotating order. Changes are medians of same-edit differences "
             "against ordinary APFS. The 5% column counts builds at most 5% slower, including faster builds. "
             "Space compares host bytes after tests and includes any separate native executable.", ""]
    for run in data["paired"]["runs"]:
        s = run["settings"]
        mode = "Synthetic code size edits" if s["edit_mode"] == "synthetic-code-size" else "Tag-only edits"
        policy = (f'{s["codec"].upper()}, {s["block_bytes"] // 1024} KiB, '
                  f'dedup {"on" if s["shared_blocks"] else "off"}' if "codec" in s else "APFS only")
        lines.extend([f'### {run["label"]}', "",
                      f'{mode}. {s["jobs"]} jobs, incremental {"on" if s["incremental"] else "off"}, '
                      f'strip mode {s["strip"]}. {policy}. {s["tests_passed"]} core tests passed per case.', "",
                      "| Case | Layout | Cargo edit | Edit incl. checks | vs APFS | Within 5% | Warm incl. checks | Host GB | Space |",
                      "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"])
        for c in run["cases"]:
            cost = c["storage"]["tested"]
            layout = {ORDINARY: "Regular", SPLIT: "Split", DELTA: "Delta"}[c["layout"]]
            change = "—" if c["label"] == "native" else f'{c["checked_delta_s"]:+.3f} s ({c["checked_delta_pct"]:+.1f}%)'
            count = "—" if c["label"] == "native" else f'{c["checked_within_5pct"]}/{s["edits"]}'
            lines.append(f'| `{c["label"]}` | {layout} | {c["edit_s"]:.3f} s | {c["checked_edit_s"]:.3f} s | '
                         f'{change} | {count} | {c["checked_warm_s"]:.3f} s | '
                         f'{cost["host_bytes"] / 1e9:.2f} | {cost["ratio"]:.2f}× |')
        lines.append("")
        for c in run["cases"]:
            if c["delta"]:
                d = c["delta"]
                lines.extend([f'`{c["label"]}` changed a median {d["changed_fraction"]:.2%} of the binary. '
                              f'Patching took {d["patch_ns"]/1e9:.3f} s and the additional comparison against '
                              f'the native file after sync took {d["post_sync_verify_ns"]/1e9:.3f} s. '
                              'Both times are included in Cargo.', ""])
    return lines + ["The 5% comparison adds the launcher's separate output verification to each Cargo time. "
                    "It excludes starting the launcher, mount checks, benchmark probes, checkpoints and whole-tree "
                    "readback. Split keeps the binary on APFS. Delta uses temporary "
                    "native staging and verifies the patched clone inside Cargo. Scratch peaks are sampled. "
                    "Background activity and warm caches can affect these short runs. Synthetic edits can shift "
                    "binary layout differently from everyday changes.", ""]
