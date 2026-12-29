"""Validate and summarize one-time APFS copies independently of the mounted engines."""
from math import isclose
from statistics import median

from apfs_cost import host
from tuning import duration, integer, matches, require

SIDES = ("native", "packed")
CARGO_STAGES = ("cold", "ready", "edited", "restored")
GO_STAGES = ("source", "before", "after", "final")
GO_PACKAGES = ["std", "cmd/go", "cmd/gofmt", "cmd/compile", "cmd/link"]
MIB = 2**20


def _settings(record, system):
    require(integer(record["schema"]) and record["schema"] == 1 and record["verified"] is True
            and matches(r"[0-9]+(?:\.[0-9]+){1,2}", record[system])
            and record["machine"] in ("arm64", "x86_64")
            and integer(record["jobs"], 1) and record["jobs"] <= 4, "invalid native APFS trial")


def _inventory(row):
    require(integer(row["logical_bytes"], 1) and integer(row["files"], 1)
            and row["apfs_clone_tracking"] is True and host(row) > 0
            and integer(row["compressed_files"]) and row["compressed_files"] <= row["files"]
            and integer(row["compressed_logical_bytes"])
            and row["compressed_logical_bytes"] <= row["logical_bytes"]
            and integer(row["compressed_allocated_bytes"])
            and row["compressed_allocated_bytes"] <= row["stat_allocated_bytes"]
            and bool(row["compressed_files"]) == bool(row["compressed_logical_bytes"]),
            "inconsistent APFS inventory")


def _command(row, cargo=False):
    if cargo:
        wall, user, system = row["seconds"], row["user_seconds"], row["system_seconds"]
        rss, scale = row["peak_rss_bytes"], 1000
    else:
        wall, user, system = row["wall_ms"], row["user_ms"], row["system_ms"]
        rss, scale = row["child_peak_rss_bytes"], 1
    require(duration(wall) and wall > 0 and duration(user) and duration(system)
            and integer(rss, 1), "invalid APFS command cost")
    return dict(wall_ms=scale * wall, cpu_ms=scale * (user + system), peak_rss_bytes=rss)


def _summary(rows):
    # Wall and CPU are typical command costs. Memory is the highest child peak.
    return {k: (max if k == "peak_rss_bytes" else median)(r[k] for r in rows) for k in rows[0]}


def _compare(native, packed):
    require(len(native) == len(packed) > 0, "unmatched APFS timings")
    pairs = [(a["wall_ms"], b["wall_ms"]) for a, b in zip(native, packed)]
    return dict(pairs=len(pairs), native=_summary(native), packed=_summary(packed),
                delta_ms=median(b - a for a, b in pairs),
                delta_pct=median(100 * (b / a - 1) for a, b in pairs),
                within_5pct=sum(b <= 1.05 * a for a, b in pairs))


def _space(rounds, stages):
    result = {}
    for stage in stages:
        pairs = [(r["native"][stage]["apfs_unique_bytes"], r["packed"][stage]["apfs_unique_bytes"])
                 for r in rounds]
        result[stage] = dict(native_bytes=median(a for a, b in pairs), packed_bytes=median(b for a, b in pairs),
                             ratio=median(a / b for a, b in pairs), saved_bytes=median(a - b for a, b in pairs),
                             compressed_files=median(r["packed"][stage]["compressed_files"] for r in rounds))
    return result


def _pack(row, source, ready, cargo=False):
    keys = ("source_bytes", "packed_bytes", "logical_bytes", "files")
    require(row["verified"] is True and all(integer(row[k], 1) for k in keys)
            and integer(row["cloned_files"]) and row["cloned_files"] <= row["files"]
            and integer(row["compressed_files"], 1) and integer(row["compressed_logical_bytes"], 1)
            and row["compressed_files"] <= row["files"]
            and 0 <= row["compressed_files"] + row["cloned_files"] - row["files"] <= source["compressed_files"]
            and row["compressed_logical_bytes"] <= row["logical_bytes"]
            and all(duration(row[k]) and row[k] > 0 for k in ("copy_wall_ms", "verify_wall_ms"))
            and all(source[k] == ready[k] for k in ("files", "logical_bytes"))
            and row["compressed_files"] == ready["compressed_files"]
            and row["compressed_logical_bytes"] == ready["compressed_logical_bytes"],
            "invalid verified APFS copy")
    cost = _command(row)
    require(isclose(row["copy_wall_ms"] + row["verify_wall_ms"], cost["wall_ms"]), "invalid APFS copy timing")
    # Cargo copies only intermediates. A clone may span the cache and target,
    # so the difference in combined allocations need not equal the copy delta.
    for measured, expected in ((row["source_bytes"], source["apfs_unique_bytes"]),
                               (row["packed_bytes"], ready["apfs_unique_bytes"]),
                               (row["logical_bytes"], ready["logical_bytes"]),
                               (row["files"], ready["files"])):
        require(measured <= expected if cargo else measured == expected, "mismatched APFS copy scope")
    return dict(cost, **{k: row[k] for k in (*keys, "compressed_files", "copy_wall_ms", "verify_wall_ms")})


def _schedule(edits, order):
    def sides(i):
        return list(SIDES[::-1] if i % 2 else SIDES)

    yield "cold", None, sides(0)
    for i in range(3):
        yield "unchanged", None, sides(i + 1)
    if order == "consecutive":
        for side in SIDES:
            for i in range(edits):
                for phase in ("edit", "warm"):
                    yield phase, f"edit-{i}", [side]
    else:
        for i in range(edits):
            for phase in ("edit", "warm"):
                yield phase, f"edit-{i}", sides(i)
    yield "restore", None, sides(edits)


def _check_summary(actual, expected):
    for k, value in expected.items():
        if k in ("peak_rss_bytes", "within_5pct"):
            valid = integer(actual[k]) and actual[k] == value
        else:
            valid = type(actual[k]) in (float, int) and isclose(actual[k], value, abs_tol=1e-9)
        require(valid, "inconsistent native Cargo summary")


def _cargo_trial(trial, schedule, side, strip):
    samples, stages = trial["samples"], trial["storage"]
    expected = [(p, t) for p, t, order in schedule if side in order]
    require(trial["verified"] is True and [(r["phase"], r["tag"]) for r in samples] == expected
            and set(stages) == set(CARGO_STAGES), "incomplete native Cargo trial")
    phases = {}
    for i, r in enumerate(samples):
        phase = r["phase"]
        fresh = phase in ("unchanged", "warm")
        require(r["verified"] is True and r["fresh"] is fresh and integer(r["binary_bytes"], 1)
                and r["strip"] == (None if fresh else strip)
                and integer(r["artifacts"], 1) and integer(r["fresh_artifacts"])
                and r["fresh_artifacts"] <= r["artifacts"]
                and (r["fresh_artifacts"] == r["artifacts"]) == fresh
                and type(r["artifacts_matched"]) is bool and (not fresh or r["artifacts_matched"])
                and (phase != "cold" or not r["artifacts_matched"]),
                "unverified native Cargo build or reuse")
        if fresh:
            previous = samples[i - 1]
            require(r["binary_bytes"] == previous["binary_bytes"] and r["artifacts"] == previous["artifacts"],
                    "unexpected native Cargo reuse")
        phases.setdefault(phase, []).append(_command(r, cargo=True))
    phases["first"] = phases.pop("unchanged")[:1]
    edit = _summary(phases["edit"])
    _check_summary(trial["summary"], dict(cold_s=phases["cold"][0]["wall_ms"] / 1000,
                   first_unchanged_s=phases["first"][0]["wall_ms"] / 1000,
                   edit_s=edit["wall_ms"] / 1000, warm_s=_summary(phases["warm"])["wall_ms"] / 1000,
                   cpu_s=edit["cpu_ms"] / 1000, peak_rss_bytes=edit["peak_rss_bytes"]))
    for stage, sample in zip(CARGO_STAGES, (samples[0], samples[0], samples[-2], samples[-1])):
        _inventory(stages[stage])
        require(stages[stage]["logical_bytes"] >= sample["binary_bytes"], "missing executable in APFS total")
    require(all(stages["cold"][k] == stages["ready"][k] for k in ("files", "logical_bytes")),
            "changed native Cargo inventory at publication")
    return phases


def _cargo(record):
    _settings(record, "system")
    edits, mode, order = record["edits"], record["edit_mode"], record["edit_order"]
    require(matches(r"[0-9a-f]{40}", record["revision"]) and matches(r"rustc [\w .()+-]+", record["rustc"])
            and integer(edits, 1) and edits <= 20 and mode in ("tag", "varied")
            and order in ("interleaved", "consecutive")
            and type(record["incremental"]) is type(record["keep_debug_info"]) is bool
            and record["exchange_verified"] is True and record["signatures_checked"] is (record["machine"] == "arm64")
            and set(record["trials"]) == set(SIDES), "invalid native Cargo settings")
    schedule = list(_schedule(edits, order))
    require([(r["phase"], r["tag"], r["order"]) for r in record["schedule"]] == schedule,
            "unmatched native Cargo schedule")
    trials = record["trials"]
    strip = trials["native"]["samples"][0]["strip"]
    require(strip in ("none", "debuginfo", "symbols") and (not record["keep_debug_info"] or strip == "none"),
            "mismatched debug info")
    phases = {s: _cargo_trial(trials[s], schedule, s, strip) for s in SIDES}
    times = {p: _compare(phases["native"][p], phases["packed"][p])
             for p in ("cold", "first", "edit", "warm", "restore")}
    def session(side):
        commands = phases[side]["edit"] + phases[side]["warm"]
        return dict(wall_ms=sum(c["wall_ms"] for c in commands),
                    cpu_ms=sum(c["cpu_ms"] for c in commands),
                    peak_rss_bytes=max(c["peak_rss_bytes"] for c in commands))
    times["session"] = _compare([session("native")], [session("packed")])
    stages = {s: trials[s]["storage"] for s in SIDES}
    require(stages["native"]["cold"] == stages["native"]["ready"], "changed native control at publication")
    pack = _pack(record["pack"], stages["packed"]["cold"], stages["packed"]["ready"], cargo=True)
    ready = stages["packed"]["ready"]
    require(ready["files"] > pack["files"]
            and ready["logical_bytes"] - pack["logical_bytes"] >= trials["packed"]["samples"][0]["binary_bytes"],
            "missing target outside copied Cargo intermediates")
    storage = _space([stages], CARGO_STAGES)
    edit = times["edit"]
    _check_summary(record["comparison"], dict(delta_s=edit["delta_ms"] / 1000, delta_pct=edit["delta_pct"],
                   within_5pct=edit["within_5pct"], ratio=storage["restored"]["ratio"]))
    incremental = "on" if record["incremental"] else "off"
    label = f"Cargo · incremental {incremental} · {mode} edits · {order}"
    return dict(label=label, rounds=1, jobs=record["jobs"], edits=edits, edit_mode=mode, edit_order=order,
                incremental=record["incremental"], strip=strip, pack=pack, times=times, storage=storage)


def _go_changes(row, before, after, copying):
    added = row["added_trace_indexes"]
    updated = row["index_timestamp_updates"]
    fields = ("compressed_flag_changes", "index_timestamp_updates")
    # The only allowed new records are 175-byte Go action indexes for empty
    # linker traces. Existing indexes may change their embedded timestamps.
    require(row["verified"] is True and integer(added) and integer(row["mtime_changes"])
            and all(integer(row[k]) and row[k] <= before["files"] for k in fields)
            and after["files"] - before["files"] == added
            and after["logical_bytes"] - before["logical_bytes"] == 175 * added
            and (after["sha256"] != before["sha256"]) == bool(added or updated)
            and abs(after["compressed_files"] - before["compressed_files"]) <= row["compressed_flag_changes"] + added
            and (not copying or (added == updated == row["mtime_changes"] == 0
                                 and row["compressed_flag_changes"] == after["compressed_files"])),
            "unexplained Go cache change")


def _go_command(row, cold=False):
    require(integer(row["compiles"]) and (row["compiles"] > 100 if cold else row["compiles"] == 0),
            "unexpected Go compile count")
    return _command(row)


def _go_trial(row, version):
    require(row["verified"] is True and row["copy_equal"] is True and row["version"] == version
            and len(row["warm"]) == 3 and len(row["probes"]) == 2, "incomplete native Go trial")
    for stage in GO_STAGES:
        snapshot = row[stage]
        _inventory(snapshot)
        require(snapshot["files"] > 100 and matches(r"[0-9a-f]{64}", snapshot["sha256"])
                and duration(snapshot["seconds"]) and snapshot["seconds"] > 0
                and bool(snapshot["compressed_files"]) == (row["side"] == "packed" and stage != "source"),
                "unverified Go inventory")
    for step, a, b in zip(("copy", "warm", "reopened"), GO_STAGES, GO_STAGES[1:]):
        _go_changes(row["changes"][step], row[a], row[b], step == "copy")
    for probe in row["probes"]:
        require(probe["verified"] is True, "failed Go tool probe")
        for name in ("go", "gofmt"):
            _go_command(probe[name])
    warm = [_go_command(s) for s in row["warm"]]
    return dict(cold=_go_command(row["cold"], cold=True), first=warm[0],
                warm=_summary(warm), reopened=_go_command(row["reopened"]))


def _go(record):
    _settings(record, "os")
    trials = record["trials"]
    require(record["packages"] == GO_PACKAGES and len(trials) in (2, 4, 6), "invalid Go workload")
    version = trials[0][0]["version"]
    require(matches(r"go[0-9]+\.[0-9]+(?:\.[0-9]+)?", version), "invalid Go toolchain")
    rounds, costs, packs = [], [], []
    for i, group in enumerate(trials):
        require(tuple(r["side"] for r in group) == (SIDES[::-1] if i % 2 else SIDES),
                "unbalanced native Go order")
        rows = {r["side"]: r for r in group}
        require(rows["native"]["pack"] is None, "unexpected native Go copy")
        costs.append({s: _go_trial(rows[s], version) for s in SIDES})
        candidate = rows["packed"]
        packs.append(_pack(candidate["pack"], candidate["source"], candidate["before"]))
        rounds.append(rows)
    times = {p: _compare([r["native"][p] for r in costs], [r["packed"][p] for r in costs])
             for p in costs[0]["native"]}
    return dict(label="Go standard library and tools", version=version, jobs=record["jobs"], rounds=len(rounds),
                times=times, pack=_summary(packs), storage=_space(rounds, GO_STAGES))


def collect(cargo_runs, go_run):
    """Keep each Cargo experiment independent. Match Go sides within a round."""
    try:
        require(type(cargo_runs) is list and cargo_runs, "missing native Cargo trial")
        return dict(cargo=[_cargo(row) for row in cargo_runs], go=_go(go_run))
    except (KeyError, TypeError, IndexError, OverflowError) as err:
        raise ValueError("malformed native APFS trial") from err


def markdown(data):
    yield "## Native APFS after one compression pass"
    yield ""
    yield ("Both sides build into fresh, ordinary APFS directories. After the first build, one side copies an idle "
           "cache, keeps smaller compressed files and clones the rest. The packer compares every file byte for "
           "byte. Reads use macOS directly. **New writes have no automatic compression.** Apple’s "
           "`ditto(1)` manual describes `--hfsCompression` for installation and backup of system files. "
           "These experiments use disposable test caches only.")
    yield ""
    yield ("Both the original and its replacement occupy space until the original is retired. APFS clones can share "
           "blocks, and staging needs additional room. Active totals exclude the preserved source and temporary "
           "files. They count full APFS data clones once within each inventory and cannot resolve partial sharing. "
           "Gain divides the matched control allocation by the active candidate allocation.")
    yield ""
    yield "### One-time cost outside every build"
    yield ""
    yield "| Cache | Source MB | Copy MB | Copy s | Verify s | Total s | CPU s | ditto peak MiB |"
    yield "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
    cases = [(f"Cargo {i}", case) for i, case in enumerate(data["cargo"], 1)] + [("Go", data["go"])]
    for name, case in cases:
        p = case["pack"]
        yield (f'| {name} | {p["source_bytes"]/1e6:,.1f} | {p["packed_bytes"]/1e6:,.1f} | '
               f'{p["copy_wall_ms"]/1000:.3f} | {p["verify_wall_ms"]/1000:.3f} | {p["wall_ms"]/1000:.3f} | '
               f'{p["cpu_ms"]/1000:.3f} | {p["peak_rss_bytes"]/MIB:,.1f} |')
    yield ""
    yield ("This table covers just the copied directory. Each column has its own median, so rounded values "
           "can differ from the total. Verification includes publishing the copy. CPU includes "
           "the packer and ditto. Peak RSS here covers ditto alone. Additional benchmark readbacks, cache switches "
           "and executable probes fall outside these costs and the timed builds.")
    yield ""
    yield ("Each experiment stands alone. Elapsed and CPU times are medians. Changes use matched pairs, "
           "with positive values indicating slower builds. The 5% column counts pairs at most 5% slower, including "
           "faster runs. Cold builds precede packing on both sides. CPU adds user and system time. Peak RSS is "
           "the largest reported command peak, which cannot measure all concurrent memory or heap allocations. "
           "Each pair of numbers lists the control first and the candidate second.")
    yield ""
    for name, case in cases:
        cargo = "edits" in case
        heading = f'{name} · {case["label"].removeprefix("Cargo · ")}' if cargo else case["label"]
        yield f"### {heading}"
        yield ""
        if cargo:
            yield (f'One Otto run with {case["jobs"]} jobs and {case["edits"]} matched edits. '
                   f'Cargo used `strip={case["strip"]}`. Only intermediates were copied. The active totals include '
                   'the target directory and executable. All three initial unchanged builds and every post-edit '
                   'hit reused every reported artifact. First hit shows the first unchanged build after verification. '
                   'The session sums all edits and their unchanged follow-ups. It excludes packing, the initial '
                   'build, initial cache hits and restoration. Its budget compares the whole session once.')
            steps = [("cold", "Cold"), ("first", "First hit"), ("edit", "Edit"), ("warm", "Post-edit hit"),
                     ("session", "Session total"), ("restore", "Restore source")]
            stages = zip(CARGO_STAGES, ("Cold", "Ready", "After edits", "Restored"))
        else:
            yield (f'{case["rounds"]} alternating pairs with {case["version"]} and {case["jobs"]} jobs built '
                   'the standard library, Go driver, formatter, compiler and linker. Active totals cover the build '
                   'cache alone. Both executable probes ran outside that directory. Each warm result summarizes '
                   'three cache hits per round, including the first hit. The repeat follows a full cache readback '
                   'without flushing the OS cache. All hits and probes compiled zero packages. Checks allow '
                   'timestamp updates and new indexes for empty link traces. Storage and gains use paired medians.')
            steps = [("cold", "Cold"), ("first", "First hit"), ("warm", "Warm"), ("reopened", "After readback")]
            stages = zip(GO_STAGES, ("Cold", "Ready", "After warm hits", "After repeat"))
        yield ""
        yield "| Build | Control s | Candidate s | Change | Within 5% | CPU s | Peak RSS MiB |"
        yield "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"
        for phase, title in steps:
            row = case["times"][phase]
            a, b = row["native"], row["packed"]
            comparison = "— | —" if phase == "cold" else (
                f'{row["delta_pct"]:+.1f}% | {row["within_5pct"]}/{row["pairs"]}')
            yield (f'| {title} | {a["wall_ms"]/1000:.3f} | {b["wall_ms"]/1000:.3f} | {comparison} | '
                   f'{a["cpu_ms"]/1000:.3f} / {b["cpu_ms"]/1000:.3f} | '
                   f'{a["peak_rss_bytes"]/MIB:,.1f} / {b["peak_rss_bytes"]/MIB:,.1f} |')
        yield ""
        yield "| Active files | Control MB | Candidate MB | Saved MB | Gain | Compressed files |"
        yield "| --- | ---: | ---: | ---: | ---: | ---: |"
        for stage, title in stages:
            s = case["storage"][stage]
            savings = "— | —" if stage in ("cold", "source") else (
                f'{s["saved_bytes"]/1e6:,.1f} | {s["ratio"]:.2f}×')
            yield (f'| {title} | {s["native_bytes"]/1e6:,.1f} | {s["packed_bytes"]/1e6:,.1f} | '
                   f'{savings} | {s["compressed_files"]:,g} |')
        yield ""
