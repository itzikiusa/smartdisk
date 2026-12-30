"""Measure from process launch through return, including all automatic checks."""
from statistics import median
import re

import apfs_cost
from tuning import title
from paired_builds import check_metrics, helper, integer, require, seconds

NAMES = {"native": "Native APFS", "volume": "Whole build", "units": "Package (Python)",
         "package": "Package (built-in)", "active": "Package + incremental cache",
         "native-final": "Native executable", "compressed-final": "Changed ranges"}
BUILTIN = ("package", "active")
COMPARED = ("units", *BUILTIN)
STAGES = ("cold", "unchanged", "edit", "warm", "restore")
MOUNT = ("create", "mount", "eject", "verify", "remount", "last_eject", "last_verify")
PATCH_FIELDS = {"native_peak_bytes", "changed_bytes", "patch_seconds"}


def check_schedule(record, names):
    def permutation(i):
        n = len(names)
        offsets = [0] + [x for k in range(1, n) for x in (k, -k)]
        row = [names[(x + i) % n] for x in offsets[:n]]
        return row[::-1] if n % 2 and (i // n) % 2 else row

    count = record["edits"]
    expected = [("cold", None, names)] + [("unchanged", None, permutation(i)) for i in range(1, 4)]
    order = record.get("edit_order", "interleaved")
    require(order in ("consecutive", "interleaved"), "unknown editing order")
    if order == "consecutive":
        expected += [(phase, f"edit-{i}", [mode]) for mode in names
                     for i in range(count) for phase in ("edit", "warm")]
    else:
        expected += [(phase, f"edit-{i}", permutation(i)) for i in range(count) for phase in ("edit", "warm")]
    expected += [("restore", None, permutation(count))]
    require([(r["phase"], r["tag"], r["order"]) for r in record["schedule"]] == expected,
            "unmatched workflow commands")
    return expected


def inventory(row, mode, *, digests=False):
    values = row["inventory"]
    keys = {"cache", "native"} if mode in ("native-final", *COMPARED) else {"cache"}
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
    wrapped = mode not in ("native", "volume", *BUILTIN)
    cfg = trial["config"]
    require(bool(cfg) == mounted and all(not r.get("metrics", {}).get("errors")
            and not r.get("storage_error") and not r.get("verification_required")
            and not r.get("cleanup_pending") for r in rows),
            "invalid workflow storage")
    if mounted:
        require(cfg["engine"] in ("blood", "rust") and cfg["engine_build"] == archives[cfg["engine"]]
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
    init = by_name.get("init", {}).get("seconds")
    if wrapped:
        require(seconds(init) and all(seconds(by_name["init"].get(k), zero=True)
                                      for k in ("user_seconds", "system_seconds")), "invalid launcher setup")
    if mounted:
        for phase in ("mount", "built", "edited", "remount"):
            require(isinstance(by_name[phase].get("metrics"), dict), "missing checkpoint metrics")
            check_metrics(by_name[phase]["metrics"])
    before = inventory(by_name["readback"], mode, digests=True)
    after = inventory(by_name["reread"], mode, digests=True)
    restored = by_name["edited"]["inventory"]
    require(before == after and by_name["reread"]["verified"] is True and
            set(restored) == set(before) and all(v[:2] == (restored[k]["files"], restored[k]["logical_bytes"])
                                                 for k, v in before.items()) and
            sum(v[0] for v in before.values()) == by_name["reread"]["files"] and
            by_name["reread"].get("binary_bytes") == by_name["restore"]["binary_bytes"], "changed output on remount")
    seq = [r for r in rows if r["phase"] in STAGES]
    # Early command captures predate the scratch counters. Require complete
    # publications once any counter appears, leaving older peaks unknown.
    measured_patch = any(PATCH_FIELDS.intersection(r) for r in seq)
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
        require(("external_check_s" in row) == (mode in COMPARED)
                and ("included_check_s" in row) == (mode in ("native-final", "compressed-final"))
                and row.get("builtin_verified", False) is (mode in BUILTIN),
                "incorrect verification timing")
        require(("incremental_files_bytes" in row) == (mode == "active"), "missing incremental verification")
        if mode == "active":
            require(build["incremental"] and integer(row["incremental_files_bytes"], 1)
                    and (not fresh or row["incremental_files_bytes"] == seq[index - 1]["incremental_files_bytes"]),
                    "invalid native compiler cache")
            if phase in ("cold", "restore"):
                snap = by_name["built" if phase == "cold" else "edited"]["inventory"]["native"]
                require(snap["logical_bytes"] >= row["binary_bytes"] + row["incremental_files_bytes"],
                        "compiler files missing from storage totals")
        if "external_check_s" in row:
            require(seconds(row["external_check_s"]), "invalid comparison duration")
        if wrapped:
            check = row.get("included_check_s", 0)
            require(seconds(row["cargo_seconds"]) and seconds(row["launcher_seconds"])
                    and seconds(check, zero=mode == "units")
                    and row["cargo_seconds"] <= row["launcher_seconds"] <= row["seconds"]
                    and check <= row["launcher_seconds"] - row["cargo_seconds"],
                    "invalid launcher budget")
        publishing = measured_patch and mode == "compressed-final" and not fresh
        require(PATCH_FIELDS.intersection(row) == (PATCH_FIELDS if publishing else set()),
                "incomplete or misplaced scratch counters")
        if publishing:
            require(integer(row["native_peak_bytes"], binary) and integer(row["changed_bytes"])
                    and row["changed_bytes"] <= binary and (phase != "cold" or row["changed_bytes"] == binary)
                    and seconds(row["patch_seconds"]) and row["patch_seconds"] <= row["cargo_seconds"],
                    "invalid scratch counters")
    edits = [r for r in seq if r["phase"] == "edit"]
    warm = [r for r in seq if r["phase"] == "warm"]
    resource = helper(edits) if mounted else None
    if mounted:
        reads = [row["helper"]["metrics"].get("read_bytes") for row in edits]
        require(all(integer(n) for n in reads), "missing edit read volume")
        resource.update(read_bytes=median(reads), min_read_bytes=min(reads), max_read_bytes=max(reads))
        # Preserve the pairing. The biggest read and the longest wall time
        # need not be the same command, especially on a busy machine.
        resource["per_edit"] = [
            dict(read_bytes=h["metrics"]["read_bytes"], written_bytes=h["metrics"]["written_bytes"],
                 read_ns=h["parts_ns"]["read"] if h["parts_ns"] is not None else None,
                 cpu_ms=h["metrics"]["cpu_ms"])
            for h in (r["helper"] for r in edits)
        ]
    def middle(key):
        return median(r[key] for r in edits)
    result = dict(mode=mode, name=NAMES[mode], built=inventory(by_name["built"], mode),
                  edited=inventory(by_name["edited"], mode), init_s=init,
                  first_build_s=seq[0]["seconds"], cold_s=seq[0]["seconds"] + (init or 0),
                  edit_s=middle("seconds"), warm_s=median(r["seconds"] for r in warm),
                  warm_times=[r["seconds"] for r in warm],
                  after_reopen_s=seq[-1]["seconds"], binary_bytes=middle("binary_bytes"),
                  cpu_s=median(r["user_seconds"] + r["system_seconds"] for r in edits),
                  cargo_s=middle("cargo_seconds") if wrapped else None,
                  overhead_s=median(r["seconds"] - r["cargo_seconds"] - r.get("included_check_s", 0)
                                    for r in edits) if wrapped else None,
                  external_s=middle("external_check_s") if mode in COMPARED else None,
                  included_s=middle("included_check_s") if "included_check_s" in edits[0] else None,
                  builtin_verified=mode in BUILTIN,
                  incremental_files_bytes=middle("incremental_files_bytes") if mode == "active" else None,
                  native_peak_bytes=max(r["native_peak_bytes"] for r in seq if not r["fresh"]) if measured_patch else None,
                  changed_bytes=middle("changed_bytes") if measured_patch else None,
                  patch_s=middle("patch_seconds") if measured_patch else None,
                  helper=resource)
    return result, edits


def comparisons(items, project):
    """Validate every participant before presenting a control alongside each placement."""
    for raw in items:
        require(raw["verified"] is True and integer(raw["schema"], 1) and raw["schema"] in (1, 2)
                and all(raw[k] == project[k] for k in ("revision", "jobs", "incremental"))
                and integer(raw["jobs"], 1) and raw["jobs"] <= 4 and type(raw["incremental"]) is bool
                and integer(raw["edits"], 1) and raw["edits"] <= 20 and raw["edit_mode"] in ("tag", "varied")
                and type(raw["keep_debug_info"]) is bool and re.fullmatch(r"rustc [\w .()+-]+", raw["rustc"]),
                "invalid workflow settings")
        if raw["schema"] == 1:
            modes = raw["schedule"][0]["order"]
            require(modes[0] == "native" and 2 <= len(modes) == len(set(modes))
                    and set(modes) == set(raw["trials"]) <= NAMES.keys()
                    and "helpers" not in raw, "invalid workflow modes")
            yield raw, {name: name for name in modes}, check_schedule(raw, modes), {}
            continue
        names = ["native", "rust-lzmesh", "blood-lzmesh", "blood-lzbitmap", "rust-lzbitmap"]
        helpers = raw.get("helpers", {})
        require(raw.get("edit_order") == "interleaved" and raw["edits"] in (10, 20) and raw["incremental"]
                and set(raw["trials"]) == set(names) and "helper_sha256" not in raw
                and set(helpers) == {"rust", "blood"} and helpers["rust"] != helpers["blood"]
                and all(isinstance(h, str) and re.fullmatch("[a-f0-9]{64}", h) for h in helpers.values()),
                "invalid shared control trial")
        # Check the original five-way schedule, including the other three
        # participants. A projected two-way order would not be balanced.
        schedule = check_schedule(raw, names)
        for name in names[1:]:
            cfg = raw["trials"][name]["config"]
            engine, codec = name.split("-")
            require(cfg and cfg["engine"] == engine and cfg["codec"] == codec
                    and cfg["block_bytes"] == 131072 and cfg["shared_blocks"] is True,
                    "incorrect shared control profile")
            yield raw, {"native": "native", name: "active"}, schedule, dict(
                shared_control=True, helper_sha256=helpers[engine])


def collect(items, project, archives):
    output = []
    for raw, modes, schedule, metadata in comparisons(items, project):
        info = {k: raw[k] for k in ("edits", "edit_mode", "jobs", "incremental", "rustc")}
        info.update(metadata)
        info["edit_order"] = raw.get("edit_order", "interleaved")
        if "variant" in raw:
            title(raw["variant"])
            info["variant"] = raw["variant"]
        if "helper_sha256" in raw:
            require(re.fullmatch("[a-f0-9]{64}", raw["helper_sha256"]), "invalid workflow helper digest")
            info["helper_sha256"] = raw["helper_sha256"]
        for key in ("machine", "system"):
            if key in raw:
                require(re.fullmatch(r"[\w.-]+", raw[key]), "invalid workflow system metadata")
                info[key] = raw[key]
        cases = []
        for label, mode in modes.items():
            sequence = [step for step in schedule if label in step[2]]
            result, samples = case(mode, raw["trials"][label], sequence, info, archives)
            cases.append(result)
            if mode == "native":
                reference = [s["seconds"] for s in samples]
                baseline = result["edited"]["host_bytes"]
                native_total = sum(reference) + sum(result["warm_times"])
            result["ratio"] = baseline / result["edited"]["host_bytes"]
            for prefix, extra in (("", False), ("checked_", True)):
                times = [s["seconds"] + (s.get("external_check_s", 0) if extra else 0) for s in samples]
                changes = [100 * (b / a - 1) for a, b in zip(reference, times)]
                total = sum(times) + sum(result["warm_times"])
                result[prefix + "edit_times"] = times
                result[prefix + "total_s"] = total
                result[prefix + "total_pct"] = 100 * (total / native_total - 1)
                result[prefix + "edit_s"] = median(times)
                result[prefix + "delta_pct"] = median(changes)
                result[prefix + "changes_pct"] = changes
                result[prefix + "extra_s"] = median(b - a for a, b in zip(reference, times))
                result[prefix + "low_pct"] = min(changes)
                result[prefix + "high_pct"] = max(changes)
                result[prefix + "within"] = sum(b <= a * 1.05 for a, b in zip(reference, times))
        require(not raw["keep_debug_info"] or info["strip"] == "none", "ignored strip configuration")
        output.append(dict(info, cases=cases))
    return output


def helper_identity(trial, tools):
    """An engine archive can be shared by helpers with different I/O and launcher code."""
    expected = tools[trial["config"]["engine"]].get("executable_sha256", {}).get("smartdisk-volume")
    if expected is None or "helper_sha256" not in trial:
        return "Helper unconfirmed"
    require(isinstance(expected, str) and re.fullmatch("[0-9a-f]{64}", expected), "invalid app helper digest")
    return "App helper" if trial["helper_sha256"] == expected else "Different helper"


def markdown(data):
    if not data.get("commands"):
        return
    yield "## Time from launching the command until it returns\n"
    yield ("Command time includes startup and automatic checks. First use adds any one-time launcher "
           "initialization to the first build. Mounting and preparing the source are separate. "
           "The gain compares retained host space after restoring the source, before building tests. "
           "Each placement had a separate target and private registry.\n")
    yield ("**App helper** means the command used the same executable as the measured app, checked by "
           "SHA-256. Other trials can use different scheduling, launch or storage code even with the same "
           "block engine. Python launchers and changed-range publication remain experiments.\n")
    shared = [g for g in data["commands"] if g.get("shared_control")]
    for offset in range(0, len(shared), 4):
        group = shared[offset:offset+4]
        yield "### One set of edits across both engines and codecs\n"
        yield (f'These four placements use the same {group[0]["edits"]} edits and the same native commands. '
               "Each participant takes every position equally often. The native row is counted once. "
               "Each compressed placement leaves the active package and its incremental files on native APFS. "
               "Total wait includes one unchanged build per edit. Space includes all retained output. "
               "The detailed trials below repeat the same control for comparison.\n")
        yield "| Engine | Codec at 128 KiB | Total wait | vs native | Edits within 5% | Command CPU per edit | Helper CPU per edit | Host GB | Gain |"
        yield "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
        for i, trial in enumerate(group):
            for row in trial["cases"][int(i > 0):]:
                native = row["mode"] == "native"
                engine = "Native APFS" if native else trial["config"]["engine"].capitalize()
                codec = "—" if native else trial["config"]["codec"]
                delta = "—" if native else f'{row["total_pct"]:+.1f}%'
                count = "—" if native else f'{row["within"]}/{trial["edits"]}'
                helper_time = "—" if native else f'{row["helper"]["cpu_s"]:.2f} s'
                yield (f'| {engine} | {codec} | {row["total_s"]:.2f} s | {delta} | {count} | '
                       f'{row["cpu_s"]:.2f} s | {helper_time} | {row["edited"]["host_bytes"]/1e9:.2f} | '
                       f'{row["ratio"]:.2f}× |')
        yield ""
        yield "CPU figures are medians across edits. Helper counters extend to each checkpoint.\n"
    for index, group in enumerate(data["commands"], 1):
        cfg = group["config"]
        label = group.get("helper_identity", "Helper unconfirmed") + " · "
        if "variant" in group:
            label += group["variant"] + " · "
        yield (f'**Trial {index} · {label}{cfg["engine"].capitalize()} · {cfg["codec"].upper()} {cfg["block_bytes"]//1024} KiB '
               f'· dedup {"on" if cfg["shared_blocks"] else "off"}** '
               f'with {group["rustc"].split()[1]}, {group["edits"]} {group["edit_mode"]} edits '
               f'({group["edit_order"]}), '
               f'{group["jobs"]} jobs, incremental {"on" if group["incremental"] else "off"} '
               f'and strip mode {group["strip"]}.\n')
        if "helper_sha256" in group:
            yield f'Volume helper SHA-256 `{group["helper_sha256"]}`\n'
        yield "| Placement | First use | Edit | vs native | Within 5% | Unchanged | Edit + optional check | Store + native GB | Gain |"
        yield "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
        for c in group["cases"]:
            count = "—" if c["mode"] == "native" else f'{c["within"]}/{group["edits"]}'
            s = c["edited"]
            native = s["host_bytes"] if c["mode"] == "native" else s["native_bytes"]
            yield (f'| {c["name"]} | {c["cold_s"]:.1f} s | {c["edit_s"]:.3f} s | {c["delta_pct"]:+.1f}% '
                   f'| {count} | {c["warm_s"]:.3f} s | {c["checked_edit_s"]:.3f} s | '
                   f'{(s["host_bytes"] - native)/1e9:.2f} + {native/1e9:.2f} | {c["ratio"]:.2f}× |')
        yield ""
        yield "| Placement | Sum of edits and cache hits | Total vs native | Slowest edit | Slowest hit |"
        yield "| --- | ---: | ---: | ---: | ---: |"
        for c in group["cases"]:
            yield (f'| {c["name"]} | {c["total_s"]:.3f} s | {c["total_pct"]:+.1f}% '
                   f'| {max(c["edit_times"]):.3f} s | {max(c["warm_times"]):.3f} s |')
        yield ""
        yield "The slowest edit for each placement, with its matching control and helper counters."
        yield ""
        yield "| Placement | Edit | Wait | Same edit on APFS | Helper reads | Helper writes | Reading | Helper CPU |"
        yield "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
        for c in group["cases"][1:]:
            values = c["edit_times"]
            index = values.index(max(values))
            h = c["helper"]["per_edit"][index]
            reading = "—" if h["read_ns"] is None else f'{h["read_ns"]/1e9:.3f} s'
            yield (f'| {c["name"]} | {index+1} | {values[index]:.3f} s '
                   f'| {group["cases"][0]["edit_times"][index]:.3f} s | {h["read_bytes"]/1e6:.1f} MB '
                   f'| {h["written_bytes"]/1e6:.1f} MB | {reading} | {h["cpu_ms"]/1000:.3f} s |')
        yield ""
        yield "| Placement | Launcher init | First command | Edit change range | Cargo | Automatic check | Other launcher time | Command CPU | Helper CPU | Helper peak RSS |"
        yield "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
        def seconds_cell(n):
            return f"{n:.3f} s" if n is not None else "—"
        for c in group["cases"]:
            h = c["helper"]
            bounds = "—" if c["mode"] == "native" else f'{c["low_pct"]:+.1f}% to {c["high_pct"]:+.1f}%'
            peak = f'{h["peak_rss_bytes"]/2**20:.1f} MiB' if h else "—"
            automatic = "Included" if c["builtin_verified"] else seconds_cell(c["included_s"])
            yield (f'| {c["name"]} | {seconds_cell(c["init_s"])} | {seconds_cell(c["first_build_s"])} '
                   f'| {bounds} | {seconds_cell(c["cargo_s"])} | {automatic} '
                   f'| {seconds_cell(c["overhead_s"])} | {seconds_cell(c["cpu_s"])} '
                   f'| {seconds_cell(h["cpu_s"] if h else None)} | {peak} |')
        yield ""
        yield "| Placement | Reads per edit | Read range | Writes per edit | Read time | Encoding | Commit | Checkpoint |"
        yield "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
        for c in group["cases"]:
            h = c["helper"]
            if not h:
                continue
            times = h["parts_ns"]
            cells = " | ".join(seconds_cell(times[k] / 1e9 if times else None)
                               for k in ("read", "codec_dispatch", "commit", "checkpoint"))
            yield (f'| {c["name"]} | {h["read_bytes"]/1e6:.0f} MB | '
                   f'{h["min_read_bytes"]/1e6:.0f}–{h["max_read_bytes"]/1e6:.0f} MB | '
                   f'{h["written_bytes"]/1e6:.0f} MB | {cells} |')
        yield ""
        for c in group["cases"]:
            if c["mode"] == "active":
                yield (f'The native dependency graph and query cache totaled {c["incremental_files_bytes"]/1e6:.2f} MB '
                       'by logical size on the median edit. Their allocation is included in native storage.\n')
            if c["mode"] != "compressed-final":
                continue
            if c["native_peak_bytes"] is None:
                yield ("Changed ranges used temporary native space. This capture lacks scratch and patch measurements.\n")
            else:
                yield (f'Changed ranges staged a sampled peak of {c["native_peak_bytes"]/1e9:.2f} GB of native '
                       f'files by logical size across all builds. Median edit writes to the clone were '
                       f'{c["changed_bytes"]/1e6:.2f} MB. The median patch took {c["patch_s"]:.3f} s within Cargo.\n')
    yield ("Interleaved trials rotate the order on each edit. Consecutive trials finish all edits in one "
           "checkout before switching, starting on native APFS. These reflect sustained use but are more "
           "sensitive to changing system load. Percentages compare matched edits. The range covers the "
           "smallest and largest changes. Session totals add all edit commands and their unchanged follow-ups, "
           "so a single long wait counts in full. These totals exclude the first build, separate probes, "
           "optional checks and source restoration. "
           "Command CPU includes children. Helper counters also cover independent probes through the closing "
           "checkpoint. The I/O table shows medians of selected helper operations at the virtual disk, "
           "including read-ahead. Those operations can overlap compiler work. Peak RSS covers the helper "
           "lifetime through the edits.\n")
    yield ("Package modes retain the target and selected package on native storage. The incremental option "
           "also keeps the selected binary’s compiler cache there. The built-in command "
           "checks output identities and verifies APFS clone identity or byte equality before returning. "
           "The optional edit check adds a direct byte comparison for the built-in mode or a separate Python "
           "launcher invocation with a digest and comparison. Resource measurements stay fixed. "
           "All runs execute the expected binary, compare inventories after reopening and require a fresh Cargo hit.\n")
