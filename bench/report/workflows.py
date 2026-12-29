"""Measure from process launch through return, including all automatic checks."""
from statistics import median
import re

import apfs_cost
from paired_builds import helper, integer, require, seconds

NAMES = {"native": "Native APFS", "volume": "Whole build", "units": "Native package",
         "native-final": "Native executable", "compressed-final": "Changed ranges"}
STAGES = ("cold", "unchanged", "edit", "warm", "restore")
MOUNT = ("create", "mount", "eject", "verify", "remount", "last_eject", "last_verify")


def check_schedule(record, names):
    def permutation(i):
        n = len(names)
        offsets = [0] + [x for k in range(1, n) for x in (k, -k)]
        row = [names[(x + i) % n] for x in offsets[:n]]
        return row[::-1] if n % 2 and (i // n) % 2 else row

    count = record["edits"]
    expected = [("cold", None, names)] + [("unchanged", None, permutation(i)) for i in range(1, 4)]
    expected += [(phase, f"edit-{i}", permutation(i)) for i in range(count) for phase in ("edit", "warm")]
    expected += [("restore", None, permutation(count))]
    require([(r["phase"], r["tag"], r["order"]) for r in record["schedule"]] == expected,
            "unmatched workflow commands")
    return expected


def inventory(row, mode, *, digests=False):
    values = row["inventory"]
    keys = {"cache", "native"} if mode in ("units", "native-final") else {"cache"}
    require(set(values) == keys, "incomplete storage roots")
    for entry in values.values():
        require(integer(entry["files"], 1) and integer(entry["logical_bytes"], 1)
                and entry["apfs_clone_tracking"] is True and apfs_cost.host(entry) > 0,
                "missing native APFS output size")
        if digests:
            require(re.fullmatch(r"[a-f0-9]{64}", entry["sha256"]), "missing manifest")
    if digests:
        return {k: (s["files"], s["logical_bytes"], s["sha256"]) for k, s in values.items()}
    cache = row["physical_bytes"] if mode != "native" else apfs_cost.host(values["cache"])
    native = apfs_cost.host(values["native"]) if "native" in values else 0
    require(integer(cache, 1) and row["host_bytes"] == native + cache, "incorrect host allocation")
    return dict(host_bytes=cache + native, native_bytes=native, cache_bytes=cache)


def case(mode, trial, schedule, build, archives):
    rows = trial["samples"]
    names = [row["phase"] for row in rows]
    mounted = mode != "native"
    wrapped = mode not in ("native", "volume")
    cfg = trial["config"]
    require(bool(cfg) == mounted and all(not r.get("metrics", {}).get("errors") for r in rows),
            "invalid workflow storage")
    if mounted:
        require(cfg["engine_build"] == archives[cfg["engine"]] and cfg["engine"] in ("blood", "rust")
                and cfg["codec"] in ("lzbitmap", "lzmesh", "lz4", "lzfse", "lzraven", "raw")
                and cfg["block_bytes"] in (4096, 8192, 16384, 32768, 65536, 131072)
                and type(cfg["shared_blocks"]) is bool and build.setdefault("config", cfg) == cfg,
                "different workflow policies or engines")
    expected = (list(MOUNT[:2]) if mounted else []) + (["init"] if wrapped else [])
    for phase, _, _ in schedule:
        expected.append(phase)
        if phase in ("cold", "restore"):
            expected.append("built" if phase == "cold" else "edited")
    expected += ["readback"] + (list(MOUNT[2:5]) if mounted else []) + ["reread", "unchanged"]
    expected += list(MOUNT[5:]) if mounted else []
    require(names == expected, "incomplete workflow trial")
    by_name = {r["phase"]: r for r in rows}
    before = inventory(by_name["readback"], mode, digests=True)
    after = inventory(by_name["reread"], mode, digests=True)
    require(before == after and by_name["reread"]["verified"] is True and
            sum(v[0] for v in before.values()) == by_name["reread"]["files"], "changed output on remount")
    seq = [r for r in rows if r["phase"] in STAGES]
    binary = 0
    for index, ((phase, tag, _), row) in enumerate(zip(schedule + [("unchanged", None, None)], seq)):
        fresh = phase in ("unchanged", "warm")
        require(row["phase"] == phase and row["verified"] is True and row["tag"] == tag and row["fresh"] is fresh
                and row.get("reopened", False) is (index == len(schedule)) and seconds(row["seconds"])
                and all(seconds(row[k], zero=True) for k in ("user_seconds", "system_seconds"))
                and integer(row["binary_bytes"], 1) and (phase == "edit" and mounted) == ("helper" in row),
                "invalid workflow build")
        if fresh:
            require(row["strip"] is None and row["binary_bytes"] == binary, "changed fresh output")
        else:
            binary = row["binary_bytes"]
            require(row["strip"] in ("symbols", "debuginfo", "none")
                    and build.setdefault("strip", row["strip"]) == row["strip"], "different stripping policy")
        require(("external_check_s" in row) == (mode == "units")
                and ("included_check_s" in row) == (mode in ("native-final", "compressed-final")),
                "incorrect verification timing")
        if "external_check_s" in row:
            require(seconds(row["external_check_s"]), "invalid comparison duration")
        if wrapped:
            require(0 < row["cargo_seconds"] <= row["launcher_seconds"] <= row["seconds"]
                    and 0 <= row.get("included_check_s", 0) <= row["launcher_seconds"] - row["cargo_seconds"],
                    "invalid launcher budget")
    edits = [r for r in seq if r["phase"] == "edit"]
    warm = [r for r in seq if r["phase"] == "warm"]
    def middle(key):
        return median(r[key] for r in edits)
    result = dict(mode=mode, name=NAMES[mode], built=inventory(by_name["built"], mode),
                  edited=inventory(by_name["edited"], mode), cold_s=seq[0]["seconds"],
                  edit_s=middle("seconds"), warm_s=median(r["seconds"] for r in warm),
                  after_reopen_s=seq[-1]["seconds"], binary_bytes=middle("binary_bytes"),
                  cpu_s=median(r["user_seconds"] + r["system_seconds"] for r in edits),
                  cargo_s=middle("cargo_seconds") if wrapped else None,
                  overhead_s=median(r["seconds"] - r["cargo_seconds"] - r.get("included_check_s", 0)
                                    for r in edits) if wrapped else None,
                  external_s=middle("external_check_s") if mode == "units" else None,
                  included_s=middle("included_check_s") if "included_check_s" in edits[0] else None,
                  helper=helper(edits) if mounted else None)
    return result, edits


def collect(items, project, archives):
    output = []
    for raw in items:
        require(raw["verified"] is True and raw["schema"] == 1
                and all(raw[k] == project[k] for k in ("revision", "jobs", "incremental"))
                and integer(raw["edits"], 1) and raw["edits"] <= 20 and raw["edit_mode"] in ("tag", "varied")
                and type(raw["keep_debug_info"]) is bool and re.fullmatch(r"rustc [\w .()+-]+", raw["rustc"]),
                "invalid workflow settings")
        modes = raw["schedule"][0]["order"]
        require(modes[0] == "native" and 2 <= len(modes) == len(set(modes))
                and set(modes) == set(raw["trials"]) <= NAMES.keys(), "invalid workflow modes")
        schedule = check_schedule(raw, modes)
        info = {k: raw[k] for k in ("edits", "edit_mode", "jobs", "rustc")}
        cases = []
        for mode in modes:
            result, samples = case(mode, raw["trials"][mode], schedule, info, archives)
            cases.append(result)
            if mode == "native":
                reference = [s["seconds"] for s in samples]
                baseline = result["edited"]["host_bytes"]
            result["ratio"] = baseline / result["edited"]["host_bytes"]
            for prefix, extra in (("", False), ("checked_", True)):
                times = [s["seconds"] + (s.get("external_check_s", 0) if extra else 0) for s in samples]
                changes = [100 * (b / a - 1) for a, b in zip(reference, times)]
                result[prefix + "edit_s"] = median(times)
                result[prefix + "delta_pct"] = median(changes)
                result[prefix + "low_pct"] = min(changes)
                result[prefix + "high_pct"] = max(changes)
                result[prefix + "within"] = sum(b <= a * 1.05 for a, b in zip(reference, times))
        require(not raw["keep_debug_info"] or info["strip"] == "none", "ignored strip configuration")
        output.append(dict(info, cases=cases))
    return output


def markdown(data):
    if not data.get("commands"):
        return
    yield "## Time from launching the command until it returns\n"
    yield ("Each command includes startup and all automatic verification. The last column counts the whole "
           "compressed store plus any native package or executable after restoring the source. "
           "These runs omit the later test build. Each held a separate target and private registry.\n")
    for group in data["commands"]:
        cfg = group["config"]
        yield (f'**{cfg["engine"].capitalize()} · {cfg["codec"].upper()} {cfg["block_bytes"]//1024} KiB** '
               f'with {group["rustc"].split()[1]}, {group["edits"]} {group["edit_mode"]} edits, '
               f'{group["jobs"]} jobs and strip mode {group["strip"]}.\n')
        yield "| Placement | Clean | Edit | vs native | Within 5% | Unchanged | Edit + optional check | Cache + native GB | Gain |"
        yield "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
        for c in group["cases"]:
            count = "—" if c["mode"] == "native" else f'{c["within"]}/{group["edits"]}'
            s = c["edited"]
            yield (f'| {c["name"]} | {c["cold_s"]:.1f} s | {c["edit_s"]:.3f} s | {c["delta_pct"]:+.1f}% '
                   f'| {count} | {c["warm_s"]:.3f} s | {c["checked_edit_s"]:.3f} s | '
                   f'{s["cache_bytes"]/1e9:.2f} + {s["native_bytes"]/1e9:.2f} | {c["ratio"]:.2f}× |')
        yield ""
        yield "| Placement | Observed change range | Cargo | Automatic check | Other launcher time | Command CPU | Helper CPU | Helper peak RSS |"
        yield "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
        def seconds_cell(n):
            return f"{n:.3f} s" if n is not None else "—"
        for c in group["cases"]:
            h = c["helper"]
            bounds = "—" if c["mode"] == "native" else f'{c["low_pct"]:+.1f}% to {c["high_pct"]:+.1f}%'
            peak = f'{h["peak_rss_bytes"]/2**20:.1f} MiB' if h else "—"
            yield (f'| {c["name"]} | {bounds} | {seconds_cell(c["cargo_s"])} | {seconds_cell(c["included_s"])} '
                   f'| {seconds_cell(c["overhead_s"])} | {seconds_cell(c["cpu_s"])} '
                   f'| {seconds_cell(h["cpu_s"] if h else None)} | {peak} |')
        yield ""
    yield ("The range covers the fastest and slowest relative changes for matched commands. Cargo and "
           "launcher costs are timed separately only for managed placements. Command CPU includes children. "
           "Helper counters include the closing checkpoint. Peak RSS is a process high-water mark.\n")
    yield ("Native package leaves the selected package and final target on native storage. Its optional "
           "verification compares both executable copies after each command. All runs execute the expected "
           "binary, compare inventories after remount or native reopen, then require a fresh Cargo hit. "
           "These independent benchmark checks are outside the command.\n")
