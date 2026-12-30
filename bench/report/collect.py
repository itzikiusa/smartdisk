"""Convert verified JSON artifacts into a small, self-contained comparison."""
import gzip
import json
import re
from itertools import permutations, product
from math import isfinite
from pathlib import Path
from statistics import median
import apfs_cost
import density
import mix
import sharing
import typesweep

ENGINES = ("blood", "rust")
SIDES = ("native", *ENGINES)
ROOT = Path(__file__).resolve().parents[2]


def require(value, reason):
    if not value:
        raise ValueError(reason)


def read(folder, name, lines=False):
    path = folder / name
    text = path.read_text() if path.exists() else gzip.decompress((folder / (name + ".gz")).read_bytes()).decode()
    if lines:
        return [json.loads(line) for line in text.splitlines()]
    return json.loads(text)


def allocator_totals(rows):
    """Count calls separately from bytes. Neither measures retained memory."""
    totals = {}
    for row in rows:
        policy, engine = row["buffers"], row["engine"]
        require(policy in ("reuse", "request") and engine in ENGINES, "invalid allocator group")
        group = totals.setdefault(policy, {}).setdefault(engine, dict(
            cases=0, setup_calls=0, first_calls=0, first_maps=0, warm_calls=0, warm_bytes=0, warm_ops=0))
        group["cases"] += 1
        for name in ("setup", "first", "warm"):
            sample = row[name]
            require(all(type(sample.get(field)) is int and sample[field] >= 0 for field in
                        ("operations", "heap_calls", "requested_bytes", "mmap_calls"))
                    and (sample["operations"] == 1 if name != "warm" else sample["operations"] > 0),
                    "invalid allocator counters")
            group[name + "_calls"] += sample["heap_calls"]
        group["first_maps"] += row["first"]["mmap_calls"]
        group["warm_bytes"] += row["warm"]["requested_bytes"]
        group["warm_ops"] += row["warm"]["operations"]
    return totals


def engine_data(folder, prefix=""):
    start, *rows, end = read(folder, prefix + "engines.jsonl", True)
    require(end["type"] == "summary" and start["type"] == "start" and not end["failures"]
            and len(rows) == start["cases"] == end["cases"], "incomplete engine trials")
    allocations = read(folder, prefix + "allocations.json")
    require(allocations["engine_builds"] == start["engine_builds"], "allocation archive mismatch")
    require(allocations["verified"] and len(allocations["rows"]) == allocations["cases"],
            "incomplete allocation trials")
    cases = {}
    fields = ("mib_s", "cpu_ms", "peak_rss_bytes", "p50_us", "p95_us", "wall_ms")
    for row in rows:
        require(not row["failures"] and len(row["samples"]) == start["rounds"], "invalid engine row")
        require(row["operations"] == start["operations"] and row["seed"] == start["seed"] and
                sorted(p["first"] for p in row["samples"]) == sorted(ENGINES * (start["rounds"] // 2)),
                "unbalanced engine samples")
        key = "/".join([row["buffers"], row["codec"], str(row["block_bytes"] // 1024),
                        row["payload"], row["workload"]])
        require(key not in cases, "duplicate engine condition")
        cases[key] = [[row[side][f] for f in fields] for side in ENGINES] + [
            row["encoded_bytes"], row["image_bytes"], row["request_bytes"]]
    aggregates = {}
    for mode in ("reuse", "request"):
        subset = [row for row in rows if row["buffers"] == mode]
        require(subset, "missing buffer mode")
        aggregates[mode] = {key: median(row["blood_vs_rust_pct"][key] for row in subset
                                        if row["blood_vs_rust_pct"][key] is not None)
                            for key in ("wall", "cpu", "peak_rss", "p95")}
    heap = {}
    totals = allocator_totals(allocations["rows"])
    calls = maps = operations = 0
    for row in allocations["rows"]:
        key = "/".join([row["buffers"], row["codec"], str(row["block_bytes"] // 1024), row["mode"]])
        warm = row["warm"]
        if row["buffers"] == "reuse":
            calls += warm["heap_calls"]
            maps += warm["mmap_calls"]
            operations += warm["operations"]
        target = heap.setdefault(key, {})
        require(row["engine"] not in target, "duplicate allocation row")
        target[row["engine"]] = [
            row[stage][k] / row[stage]["operations"]
            for stage in ("warm", "setup", "first") for k in ("heap_calls", "requested_bytes", "mmap_calls")
        ]
    require(all(set(pair) == set(ENGINES) for pair in heap.values()), "unpaired allocator probe")
    grid = list(product(("reuse", "request"), ("lz4", "lzfse", "lzbitmap", "raw", "lzmesh", "lzraven"),
                        ("4", "8", "16", "32", "64", "128")))
    payloads = ("file", "compressible", "duplicate", "entropy", "zero")
    ops = ("seq_read", "seq_write", "random_read", "random_write", "partial_write", "hot_read", "hot_write")
    require(set(cases) == {"/".join((*base, payload, op)) for base, payload, op in product(grid, payloads, ops)},
            "report needs the complete timing grid, including --file and all codecs and block sizes")
    probes = ("read", "compressed_read", "write", "partial_write")
    require(set(heap) == {"/".join((*base, op)) for base, op in product(grid, probes)
                          if base[1] != "raw" or op != "compressed_read"}, "incomplete allocation grid")
    warm_counts = {r["warm"]["operations"] for r in allocations["rows"]}
    require(len(warm_counts) == 1, "mismatched allocator test lengths")
    return dict(cases=cases, summary=aggregates, heap=heap, fields=fields, metadata=start,
                allocations=dict(calls=calls, maps=maps, operations=operations, cases=allocations["cases"], totals=totals,
                                 per_trial=warm_counts.pop()))


def projects(runs):
    require(len({"apfs_unique_bytes" in s for r in runs for s in r["samples"]
                 if s["phase"] in ("built", "edited", "tested")}) == 1, "mixed clone accounting")
    require(all("layout" not in r and not any("native_bytes" in s for s in r["samples"]) for r in runs),
            "split output requires a separate comparison accounting for both volumes")
    require(len({(r["revision"], r["jobs"], r["edits"], r["incremental"], r["rustc"])
                 for r in runs}) == 1, "incomparable project runs")
    require(all(r["verified"] and r.get("objcopy_checked") for r in runs), "failed or uncalibrated trial")
    require(len({s["tests_passed"] for r in runs for s in r["samples"] if s["phase"] == "core-tests"}) == 1,
            "different core test counts")
    configs = {(r["config"]["block_bytes"], r["config"]["shared_blocks"], r["config"]["codec"])
               for r in runs if r["config"]}
    require(len(configs) == 1, "different compression profiles")
    phases = ("cold", "unchanged", "edit", "warm", "restore", "core-tests")
    has_rss = {"peak_rss_bytes" in row for run in runs for row in run["samples"] if row["phase"] in phases}
    require(len(has_rss) == 1, "incomplete compiler memory measurements")
    measured = has_rss.pop()
    report = {}
    for side in SIDES:
        samples = [r["samples"] for r in runs if (r["config"] or dict(engine="native"))["engine"] == side]
        require(samples and len(samples) * 3 == len(runs), "unbalanced project trials")
        timings = {}
        ranges = {}
        compiler = {}
        peaks = {}
        for phase in phases:
            timed = [s for entries in samples for s in entries if s["phase"] == phase]
            expected = dict(edit=runs[0]["edits"], warm=runs[0]["edits"], unchanged=3).get(phase, 1)
            require(all(sum(s["phase"] == phase for s in trial) == expected for trial in samples)
                    and all(s["verified"] for s in timed), "incomplete timings")
            timings[phase] = median(s["seconds"] * 1000 for s in timed)
            values = [s["seconds"] * 1000 for s in timed]
            ranges[phase] = [min(values), max(values)]
            compiler[phase] = median((s["user_seconds"] + s["system_seconds"]) * 1000 for s in timed)
            if measured:
                require(all(type(s["peak_rss_bytes"]) is int and s["peak_rss_bytes"] > 0 for s in timed),
                        "invalid compiler peak memory")
                peaks[phase] = median(s["peak_rss_bytes"] for s in timed)
        grouped = {k: [s for entries in samples for s in entries if s["phase"] == k]
                   for k in ("before", "built", "edited", "tested", "readback", "reread", "core-tests")}
        require(all(len(grouped[k]) == len(samples) for k in grouped if k != "reread"),
                "incomplete project snapshots")
        require(all(s["tests_passed"] > 0 for s in grouped["core-tests"]), "missing core test results")
        side_data = dict(timings_ms=timings, range_ms=ranges, compiler_cpu_ms=compiler, trials=len(samples),
                         files=median(s["files"] for s in grouped["readback"]),
                         tests=min(s["tests_passed"] for s in grouped["core-tests"]), stages={})
        if measured:
            side_data["compiler_peak_rss_bytes"] = peaks
        for phase in ("built", "edited", "tested"):
            stage = {k: median(s[k] for s in grouped[phase]) for k in ("logical_bytes", "stat_allocated_bytes")}
            if "apfs_unique_bytes" in grouped[phase][0]:
                stage["apfs_unique_bytes"] = median(apfs_cost.host(s) for s in grouped[phase])
                for k in ("full_clone_count", "full_clone_bytes"):
                    stage[k] = median(s[k] for s in grouped[phase])
            if side != "native":
                for k in ("physical_bytes", "used_bytes"):
                    stage[k] = median(s[k] for s in grouped[phase])
            side_data["stages"][phase] = stage
        tested = side_data["stages"]["tested"]
        side_data.update(logical_bytes=tested["logical_bytes"],
                         allocated_bytes=tested.get("apfs_unique_bytes", tested["stat_allocated_bytes"]))
        if side != "native":
            require([s["sha256"] for s in grouped["readback"]] == [s["sha256"] for s in grouped["reread"]],
                    "file verification mismatch")
            metrics = [s["metrics"] for s in grouped["tested"]]
            before = [s["metrics"] for s in grouped["before"]]
            helper = {k: median(a[k] - b[k] for a, b in zip(metrics, before))
                      for k in metrics[0] if k != "peak_rss_bytes" and not k.startswith("heap_")}
            for key in ("heap_bytes_in_use", "heap_blocks_in_use", "heap_bytes_allocated"):
                if all(key in m for m in metrics):
                    helper[key] = median(m[key] for m in metrics)
            require(all(s["errors"] == 0 for s in metrics), "helper reported errors")
            helper["cpu_ms"] = median(sum(a[k] - b[k] for k in ("system_cpu_us", "user_cpu_us")) / 1000
                                      for a, b in zip(metrics, before))
            helper["peak_rss_bytes"] = median(s["peak_rss_bytes"] for s in metrics)
            capacity = side_data["stages"]["tested"]
            side_data.update(physical_bytes=capacity["physical_bytes"], used_bytes=capacity["used_bytes"],
                             helper=helper, max_peak_rss_bytes=max(s["peak_rss_bytes"] for s in metrics))
            for action in ("create", "mount", "eject", "verify", "remount"):
                side_data[action + "_ms"] = median(s["helper_seconds"] * 1000 for entries in samples
                                                   for s in entries if s["phase"] == action)
        report[side] = side_data
    return report


def package_launches(report, active):
    expected = {"release", "jobs", "config", "target-dir", "CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR",
                "RUSTC_WRAPPER", "RUSTFLAGS", "RUSTC", "busy", "existing", "checkout", "in-volume",
                "changed-home", "changed-incremental", "sibling", "redirected", "missing-marker",
                "wrong-token", "redirected-public", "CARGO_BUILD_RUSTFLAGS", "CARGO_PROFILE_DEV_DEBUG",
                "redirected-dep-info", "changed-unit", "changed-mode", "extra-compiler-argument"}
    if active:
        expected.update({"disabled-incremental", "incremental-child", "redirected-incremental", "replaced-incremental"})
    require(report["verified"] is True and report["native_incremental"] is active and report["automatic_builds"] == 2
            and set(report["rejections"]) == expected and len(report["rejections"]) == len(expected)
            and len(report["rows"]) == 9, "incomplete direct package checks")
    identities = {}
    for i, (row, generation) in enumerate(zip(report["rows"], (1, 1, 2, 2, 3, 3, 3, 4, 4))):
        output = row["binary_bytes"], row["sha256"]
        require(row["verified"] is True and row["status"] == (101 if i == 3 else 0)
                and row["routed"] is (i > 5) and row["fresh"] is (None if i == 3 else i in (1, 5, 6, 8))
                and 0 < row["wall_seconds"] < float("inf") and row["binary_bytes"] > 0
                and re.fullmatch("[0-9a-f]{64}", row["sha256"]) and identities.setdefault(generation, output) == output,
                "incorrect direct package generation or status")
    require(len(set(identities.values())) == 4, "stale direct package output")
    return len(report["rows"]) + report["automatic_builds"], len(expected)


def cargo_launches(record, engine):
    """The compiler fails once per placement. The last working output must still run."""
    version = record["cargo"].split()[:2]
    require(record["verified"] is True and record["engine"] == engine
            and version in (["cargo", "1.99.1"], ["cargo", "1.100.0"]), "unsupported Cargo launch record")
    modes = {"native-final", "compressed-final"}
    if version[1] == "1.100.0":
        modes.add("units")
    require(set(record["records"]) == modes, "missing Cargo launch mode")
    sequence = (1, 1, 2, 2, 3, 3, 3, 4, 4)
    for mode, rows in record["records"].items():
        require(len(rows) == len(sequence), "incomplete edit and remount sequence")
        for i, (generation, row) in enumerate(zip(sequence, rows)):
            failed = i == 3
            reused = i > 0 and generation == sequence[i - 1]
            require(row["status"] == (101 if failed else 0) and row["binary_bytes"] > 0
                    and 0 < row["cargo_seconds"] <= row["launcher_seconds"] <= row["wall_seconds"]
                    and isfinite(row["wall_seconds"]), "unexpected Cargo status or time")
            if reused:
                require(row["binary_bytes"] == rows[i-1]["binary_bytes"], "changed previous output")
            if mode == "units":
                require(row["action"] == "build" and row["verified"] is False
                        and row["fresh"] is (None if failed else reused)
                        and ("external_check_s" in row) == (not failed)
                        and (failed or 0 < row["external_check_s"] < float("inf")),
                        "incorrect package recovery or verification")
            else:
                require(row["mode"] == mode and row["generation"] == generation
                        and row["reused"] is reused and row["verified"] is True
                        and 0 < row["verify_seconds"] <= row["launcher_seconds"] - row["cargo_seconds"],
                        "unexpected executable generation or verification")
    return len(modes) * len(sequence), len(modes)


def codec_replay(report, archives):
    require(report["verified"] is True and report["expected_fallback"] is True,
            "the mounted replay must reproduce the rejected encoding")
    seen = set()
    rejected = 0
    for case in report["cases"]:
        sessions = case["sessions"]
        require(len(sessions) == 3 and type(case["shared"]) is bool and
                case["bytes"] == 128 * (131072 + 4096) and case["partial_writes"] == 128,
                "incomplete codec replay")
        first, second, last = (s["engine"] for s in sessions)
        require(first == last and {first, second} == set(ENGINES), "invalid codec replay handoff")
        require(all(s["engine_build"] == archives[s["engine"]] and
                    type(s["fallbacks"]) is int and s["fallbacks"] >= 0 for s in sessions)
                and sessions[0]["fallbacks"] > 0, "missing codec fallback or mismatched engine")
        rejected += sum(s["fallbacks"] for s in sessions)
        seen.add((first, case["shared"]))
    require(len(report["cases"]) == 4 and seen == set(product(ENGINES, (False, True))),
            "missing or repeated codec replay configuration")
    return dict(codec_rejections=rejected, replay_mounts=3 * len(seen),
                replay_partial_writes=sum(c["partial_writes"] for c in report["cases"]))


def correctness(checks):
    totals = {}
    for label in ("crashes", "random_steps", "bytes_compared", "invalid_calls", "reopens"):
        totals[label] = sum(checks[e]["faults"][label] for e in ENGINES)
    totals.update(io=0, io_crash=0, lifecycles=0, mutations=0, tree_checks=0, client_kills=0,
                  db_checks=0, exports=0, abi_edits=0, decoder_errors=0, digest_errors=0, commands=0,
                  sparse_windows=0, rule_builds=0, rule_choices=0, cargo_launches=0, cargo_failures=0,
                  package_commands=0, package_refusals=0)
    for e in ENGINES:
        sample = checks[e]
        launches, failures = cargo_launches(sample["cargo-edits"], e)
        totals["cargo_launches"] += launches
        totals["cargo_failures"] += failures
        for mode in ("direct", "active"):
            direct = sample["cargo-edits"][mode]
            require(bool(direct) == (sample["cargo-edits"]["cargo"].split()[1] == "1.100.0"),
                    "incorrect direct package toolchain")
            if not direct:
                continue
            commands, refusals = package_launches(direct, mode == "active")
            totals["package_commands"] += commands
            totals["package_refusals"] += refusals
            totals["cargo_failures"] += 1
            totals["cargo_launches"] += commands
        require(sample["rule_copy"] == dict(verified=True, policies=2, selected=3), "failed rule copy")
        require(sample["io"]["engine"] == e and sample["life"]["count"] == len(sample["life"]["passed"])
                and sample["life"]["count"] > 0, "mislabeled or missing test evidence")
        require(sample["faults"]["event"] == "pass" and sample["io"]["ok"]
                and sample["io"]["cases"] == sample["io"]["passed"] and not sample["io"]["errors"],
                "failing offline run")
        totals["io"] += sample["io"]["passed"]
        totals["io_crash"] += sum(p["outcomes"].get("abrupt", 0) for p in sample["io"]["profiles"])
        for suite in ("data", "transactions", "files", "portable", "large", "commands"):
            require(sample[suite]["verified"], "failed mounted test")
        totals["commands"] += sample["commands"]["checked_builds"]
        require(sample["commands"]["checked_routes"] >= 8 and sample["commands"]["rule_builds"] >= 10,
                "rule-based build testing incomplete")
        totals["rule_builds"] += sample["commands"]["rule_builds"]
        totals["rule_choices"] += sample["commands"]["checked_routes"]
        totals["sparse_windows"] += len(sample["large"]["starts"]) * len(sample["large"]["snapshots"]) * 2
        totals["lifecycles"] += sample["life"]["count"]
        totals["mutations"] += sample["files"]["completed"]
        totals["tree_checks"] += sample["files"]["tree_comparisons"]
        totals["exports"] += len(sample["portable"]["cases"])
        for counts in sample["transactions"]["counts"].values():
            totals["client_kills"] += counts["client_kills"]
            totals["db_checks"] += counts["integrity_checks"]
        for k, v in sample["abi"].items():
            totals[k] += v
    require(checks["interop"]["verified"], "failed engine handoff")
    if any("fallback" in checks[e] for e in ENGINES):
        probe = checks["rust"]["fallback"]
        n = probe["fallback_configs"]
        require(probe == checks["blood"]["fallback"] and n in range(2, 11, 2)
                and probe["fallback_reopens"] == 13 * n, "inconsistent fallback results")
        totals.update(fallback_configs=2 * n, fallback_reopens=2 * probe["fallback_reopens"])
        if any("ranges" in checks[e] for e in ENGINES):
            expected = dict(range_configs=3 * n, read_ranges=3 * n * 214, rejected_reads=3 * n * 64)
            require(all(checks[e].get("ranges") == expected for e in ENGINES), "incomplete read coverage")
            totals.update({k: 2 * v for k, v in expected.items()})
        if any("guarded" in checks[e] for e in ENGINES):
            count = (n + 2) * 3
            expected = dict(write_configs=count, guarded_writes=56 * count, aborted_writes=6 * count,
                            write_reopens=7 * count)
            require(all(checks[e].get("guarded") == expected for e in ENGINES), "incomplete write coverage")
            totals.update({k: 2 * v for k, v in expected.items()})
        if any("reuse" in checks[e] for e in ENGINES):
            expected = dict(reuse_configs=3 * n, reuse_images=48 * n, rejected_candidates=6 * n, task_checks=3 * n)
            require(all(checks[e].get("reuse") == expected for e in ENGINES), "incomplete reuse coverage")
            totals.update({k: 2 * v for k, v in expected.items()})
    require(checks["ejection"]["verified"] and not checks["ejection"]["mounted"], "failed simulated eject")
    totals["simulated_ejects"] = len(checks["ejection"]["cases"])
    counts = checks["interop"]["counts"]
    totals.update(handoffs=counts["blood_to_rust"] + counts["rust_to_blood"], mounts=counts["mount_calls"],
                  interop_bytes=counts["bytes_compared"])
    return totals


def scale_check(run, archives):
    require(run["verified"] and not run["churn_requested"] and
            len(run["copies"]) == run["copies_requested"] > 0, "incomplete scale run")
    writer = run["config"]["engine"]
    reader = run["reader"]["engine"]
    require({writer, reader} == set(ENGINES) and run["config"]["engine_build"] == archives[writer]
            and run["reader"] == dict(run["config"], engine=reader, engine_build=archives[reader]),
            "scale handoff mismatch")
    source = run["source"]
    steps = []
    for i, copy in enumerate(run["copies"], start=1):
        sample = copy["checkpoint"]
        require(i == copy["number"] == sample["live_copies"] and sample["physical_bytes"] > 0 and
                sample["files"] == i * source["files"] and sample["logical_bytes"] == i * source["logical_bytes"]
                and not sample["metrics"]["errors"], "scale copy mismatch")
        steps.append({k: sample[k] for k in ("files", "logical_bytes", "physical_bytes")})
    for stage in ("first_eject", "remount_readback", "final"):
        require(all(run[stage][k] == steps[-1][k] for k in ("files", "logical_bytes")),
                "scale readback mismatch")
    require(not run["after_readback"]["metrics"]["errors"], "scale reader failed")
    return dict(writer=writer, reader=reader, steps=steps, final=run["final"]["physical_bytes"],
                write_peak=sample["metrics"]["peak_rss_bytes"],
                read_peak=run["after_readback"]["metrics"]["peak_rss_bytes"],
                seconds=run["through_final_verify"]["seconds"])


def extra_workloads(result, folder, archives):
    result["scale"] = scale_check(read(folder, "scale.json"), archives)
    media = read(folder, "media.json")
    require(media["verified"] and media["synthetic"] and not media["quick"] and
            media["engine_builds"] == archives, "invalid media benchmark")
    result["media"] = {}
    for name, data in media["workloads"].items():
        require(all(data[e]["verified"] for e in ENGINES), "failed media verification")
        row = {"native": data["native"]["allocated_bytes"], "logical": data["native"]["logical_bytes"]}
        for e in ENGINES:
            row[e] = data[e]["checkpoint"]["physical_bytes"]
        result["media"][name] = row
    result["corpus"] = {}
    for e, run in read(folder, "corpus.json").items():
        require(run["verified"] and run["config"]["engine"] == e and run["config"]["engine_build"] == archives[e]
                and run["churn_requested"] and len(run["copies"]) == run["copies_requested"], "invalid corpus")
        samples = [s["checkpoint"] for s in run["copies"]]
        stages = ["after_replace", "after_delete", "after_compact"]
        samples += [run["churn"][k] for k in stages]
        require(not any(s.get("metrics", {}).get("errors") for s in samples), "corpus I/O errors")
        result["corpus"][e] = [{k: s[k] for k in ("logical_bytes", "physical_bytes", "files")}
                              for s in samples]
    require(set(result["corpus"]) == set(ENGINES) and
            len({tuple(s["logical_bytes"] for s in a) for a in result["corpus"].values()}) == 1,
            "corpus mismatch")


def experiments(layouts, reference, archives):
    """Keep each experiment paired with its own control, including the link wrapper."""
    from math import isfinite

    def duration(row, key):
        value = row.get(key)
        return type(value) in (int, float) and isfinite(value) and value > 0

    require(set(layouts) == {"native-binary", "check-only"}, "missing development experiment")
    edits = reference["edits"]
    require(edits > 0, "no edits in the reference project")
    result = {}
    for layout, runs in layouts.items():
        split = layout == "native-binary"
        checkpoints = ("built", "edited", "tested") if split else ("built", "tested")
        phases = {"cold": 1, "edit": edits, "warm": edits, "restore": 1}
        if split:
            phases.update(unchanged=3, **{"core-tests": 1})
        else:
            phases.update(diagnostic=edits, correct=edits)
        groups = {side: [] for side in SIDES}
        tests = set()
        for run in runs:
            require(run["layout"] == layout and run["verified"] and run.get("objcopy_checked") and
                    all(run[k] == v for k, v in reference.items()), "unmatched experiment")
            cfg = run["config"]
            side = cfg["engine"] if cfg is not None else "native"
            if cfg is not None:
                require(side in ENGINES and cfg["engine_build"] == archives[side] and
                        cfg["codec"] == "lzbitmap" and cfg["block_bytes"] == 65536 and cfg["shared_blocks"],
                        "experiment uses another engine or configuration")
            stages = {}
            for row in run["samples"]:
                stages.setdefault(row["phase"], []).append(row)
            required = ["before", *checkpoints, "readback"]
            if cfg:
                if split:
                    required += ["remount", "reopen-reuse"]
                required += ["reread", "reopened"]
                if not split:
                    required.append("recheck")
            require(all(len(stages.get(key, [])) == 1 for key in required), "missing or duplicate checkpoint")
            if split and cfg:
                require([s["phase"] for s in run["samples"] if s["phase"] in required] == required,
                        "split cache reuse must follow remount")
            else:
                require("reopen-reuse" not in stages, "unexpected split remount probe")
            require(not any(p in stages for p in (("diagnostic", "correct", "recheck") if split
                                                  else ("core-tests", "unchanged", "edited"))),
                    "mixed experiment types")
            for phase, expected in phases.items():
                values = stages.get(phase, [])
                require(len(values) == expected and all(m["verified"] and m["seconds"] > 0
                        and m["user_seconds"] >= 0 and m["system_seconds"] >= 0 for m in values),
                        "incomplete experiment")
                if split:
                    require(all(m["verified"] is True and duration(m, "seconds")
                                and duration(m, "wrapper_verify_seconds") and type(m.get("generation")) is int
                                and type(m.get("same_inode")) is bool for m in values),
                            "missing split wrapper verification")
                else:
                    require(all(m["diagnostic"] == (phase == "diagnostic") and m["fresh"] == (phase == "warm")
                                for m in values), "incorrect compiler feedback")
            trial = dict(stages=stages, storage={})
            if cfg:
                require(all(stages["readback"][0][k] == stages["reread"][0][k] for k in
                            ("sha256", "logical_bytes", "files")) and
                        not any(m.get("metrics", {}).get("errors") for m in run["samples"]),
                        "experiment readback failed")
                if not split:
                    hit = stages["recheck"][0]
                    require(hit["verified"] and hit["fresh"] and not hit["diagnostic"],
                            "cache did not survive remount")
                # The remount starts a different process. Stop at the final
                # matched checkpoint before file hashing, eject and remount.
                initial = stages["before"][0]["metrics"]
                final = stages["tested"][0]["metrics"]
                cpu = [final[key] - initial[key] for key in ("user_cpu_us", "system_cpu_us")]
                require(min(cpu) >= 0 and final["peak_rss_bytes"] >= initial["peak_rss_bytes"] > 0,
                        "helper counters regressed")
                trial["helper"] = dict(cpu_ms=sum(cpu) / 1000, peak_rss_bytes=final["peak_rss_bytes"])
            else:
                require("recheck" not in stages, "unexpected remount on native APFS")
            if split:
                sequence = {"cold": [1], "unchanged": [1] * 3, "edit": list(range(2, edits + 2)),
                            "warm": list(range(2, edits + 2)), "restore": [edits + 2], "core-tests": [edits + 2]}
                require(all([m["generation"] for m in stages[k]] == gens for k, gens in sequence.items()) and
                        all(m["same_inode"] == stages["cold"][0]["same_inode"] for m in stages["unchanged"]) and
                        all(a["same_inode"] == b["same_inode"] for a, b in zip(stages["edit"], stages["warm"])) and
                        stages["core-tests"][0]["same_inode"] == stages["restore"][0]["same_inode"],
                        "unexpected link generation")
                tests.add(stages["core-tests"][0]["tests_passed"])
                trial["distinct"] = not stages["core-tests"][0]["same_inode"]
                if cfg:
                    probe = stages["reopen-reuse"][0]
                    linked = stages["core-tests"][0]
                    require(probe.get("verified") is True and probe.get("fresh") is True and
                            type(probe.get("generation")) is int and probe["generation"] == linked["generation"]
                            and probe.get("same_inode") is linked["same_inode"] and
                            all(duration(probe, k) for k in ("seconds", "before_wrapper_verify_seconds",
                                                             "wrapper_verify_seconds")),
                            "split output was not verified and reused after remount")
            for checkpoint in checkpoints:
                item = stages[checkpoint][0]
                cache = item["physical_bytes"] if cfg else apfs_cost.host(item)
                require(cache > 0, "empty compiler output")
                if split:
                    # tree(native) already includes .smartdisk-hotlink, its generation metadata
                    # and any separate public executable. The other tree contains the symlink.
                    # Add the two allocations once per trial, before computing any medians.
                    apfs_cost.check_split(item)
                    native = item["native_bytes"]
                    linked = stages["cold" if checkpoint == "built" else "restore"][0]
                    copies = 1 if linked["same_inode"] else 2
                    require(native > 0 and linked["binary_bytes"] > 0
                            and item["native_logical"] >= linked["binary_bytes"] * copies
                            and item["combined_bytes"] == cache + native, "both output directories must count")
                else:
                    require("combined_bytes" not in item and "native_bytes" not in item,
                            "unexpected split output in cargo check")
                    native = 0
                trial["storage"][checkpoint] = dict(cache=cache, native=native, host=cache + native)
            groups[side].append(trial)
        require(runs and len({len(group) for group in groups.values()}) == 1, "unbalanced experiments")
        if split:
            require(len(tests) == 1 and min(tests) > 0, "inconsistent core tests")
        result[layout] = {}
        for side, trials in groups.items():
            timings = {k: [m for t in trials for m in t["stages"][k]] for k in phases}
            storage = {k: {key: median(t["storage"][k][key] for t in trials)
                           for key in ("cache", "native", "host")} for k in checkpoints}
            summary = dict(trials=len(trials), storage=storage, host=storage["tested"]["host"],
                           native=storage["tested"]["native"], counts={k: len(rows) for k, rows in timings.items()},
                           times={k: median(m["seconds"] * 1000 for m in rows) for k, rows in timings.items()},
                           compiler_cpu_ms={k: median((m["user_seconds"] + m["system_seconds"]) * 1000
                                                      for m in rows) for k, rows in timings.items()})
            if side != "native":
                summary["helper"] = {k: median(t["helper"][k] for t in trials)
                                     for k in ("cpu_ms", "peak_rss_bytes")}
            if split:
                summary.update(tests=min(tests), distinct=sum(t["distinct"] for t in trials))
                # The post-command verifier runs outside Cargo. Its two extra
                # calls around the remount probe belong only to that probe.
                summary["wrapper_verify_ms"] = {
                    k: median(m["wrapper_verify_seconds"] * 1000 for m in rows) for k, rows in timings.items()}
                if side != "native":
                    probes = [t["stages"]["reopen-reuse"][0] for t in trials]
                    summary["reopen_reuse"] = dict(
                        count=len(probes), cargo_ms=median(p["seconds"] * 1000 for p in probes),
                        before_ms=median(p["before_wrapper_verify_seconds"] * 1000 for p in probes),
                        after_ms=median(p["wrapper_verify_seconds"] * 1000 for p in probes))
            result[layout][side] = summary
    return result


def gui_trials(report, tools):
    rounds = report["rounds"]
    rows = report["samples"]
    require(rounds >= 2 and rounds % 2 == 0 and len(rows) == rounds * 2, "incomplete GUI probe")
    expected = [(r, e) for r in range(1, rounds + 1) for e in (ENGINES if r % 2 else ENGINES[::-1])]
    require([(s["round"], s["engine"]) for s in rows] == expected, "unbalanced GUI trial order")
    result = {"rounds": rounds}
    for engine in ENGINES:
        sizes = report["sizes"][engine]
        require(sizes["bundle_bytes"] == tools[engine]["app_bytes"] and
                sizes["helper_bytes"] == tools[engine]["helper_bytes"] and sizes["executable_bytes"] > 0,
                "the GUI probe used a different bundle")
        samples = [s for s in rows if s["engine"] == engine]
        require(all(s["idle_window_ms"] >= 999 and s["startup_ms"] > 0 and s["startup_cpu_ms"] > 0
                    and s["idle_cpu_ms"] >= 0 and s["idle_rss_bytes"] > 0 for s in samples), "invalid GUI timing")
        result[engine] = {k: median(s[k] for s in samples)
                          for k in ("startup_ms", "startup_cpu_ms", "idle_rss_bytes")}
        result[engine].update(sizes, idle_cpu_ms_per_s=median(
            1000 * s["idle_cpu_ms"] / s["idle_window_ms"] for s in samples))
    return result


def collect(folder):
    result = engine_data(folder)
    tools = read(folder, "toolchains.json")
    require(tools["verified"], "incomplete build comparison")
    result["tools"] = tools["engines"]
    result["gui"] = gui_trials(read(folder, "gui.json"), result["tools"])
    result["shared"] = tools["shared"]
    require(tools["jobs"] == 2 and tools["rounds"] >= 2 and tools["rounds"] % 2 == 0, "unbalanced builds")
    result["tool_rounds"] = tools["rounds"]
    for item in result["tools"].values():
        require(len(item["fresh"]) == len(item["unchanged"]) == tools["rounds"] and
                len(item["breakdown"]) == item["functions"] and
                item["decisions"]["decisions"] == sum(f["decisions"] for f in item["breakdown"].values()),
                "incomplete toolchain results")
    result["host"] = tools["host"]
    archives = {e: result["tools"][e]["archive_sha256"] for e in ENGINES}
    require(result["metadata"]["engine_builds"] == archives, "engine benchmark archive mismatch")
    suite = read(folder, "checks.json")
    require(suite["interop"]["engine_builds"] == archives, "interoperability build mismatch")
    require(all(suite[e][test]["engine_build"] == archives[e] for e in ENGINES
                for test in ("large", "commands", "cargo-edits")),
            "mounted test build mismatch")
    result["tests"] = correctness(suite)
    if "replay" in suite:
        result["tests"].update(codec_replay(suite["replay"], archives))
    trials = read(folder, "project.json")
    for trial in trials:
        config = trial["config"]
        if config:
            require(config["codec"] == "lzbitmap" and config["shared_blocks"] and config["block_bytes"] == 65536,
                    "the project comparison requires default build settings")
            require(config["engine_build"] == result["tools"][config["engine"]]["archive_sha256"],
                    "project archive differs from package")
    result["workloads"] = dict(otto=projects(trials))
    require(all(result["workloads"]["otto"][e]["helper"].get("heap_bytes_in_use", 0) > 0 for e in ENGINES),
            "missing project heap measurements")
    result["project"] = {k: trials[0][k] for k in ("revision", "incremental", "edits", "rustc", "jobs")}
    result["density"] = density.collect(**read(folder, "density.json"))
    density.validate(result)
    result["types"] = typesweep.collect(read(folder, "types.json"))
    require(result["types"]["builds"] == result["density"]["source"]
            and result["types"]["macos"] == result["metadata"]["macos"], "file type study uses different inputs")
    result["experiments"] = experiments(read(folder, "experiments.json"), result["project"], archives)
    for filename in ("builds", "data"):
        comparison = read(folder, filename + ".json")
        require(comparison["verified"], "failed comparison")
        if filename == "builds":
            result["fixtures"] = {key: comparison[key] for key in ("versions", "edits", "jobs")}
        for task, data in comparison["workloads"].items():
            summary = data["summary"]
            require(set(summary) == set(SIDES) and len(data["samples"]) == comparison["rounds"] > 0,
                    "incomplete mounted comparison")
            orders = [tuple(t["order"]) for t in data["samples"]]
            require(all(orders.count(order) * 6 == len(orders) for order in permutations(SIDES)),
                    "each fixture needs balanced repetitions of all six orders")
            for side in SIDES:
                summary[side]["trials"] = len(data["samples"])
                if side in ENGINES:
                    require(all(t[side]["engine_build"] == result["tools"][side]["archive_sha256"]
                                and not t[side]["metrics"]["errors"] for t in data["samples"]),
                            "benchmark engine or I/O mismatch")
                    require(all(summary[side]["helper"].get(k, 0) > 0 for k in
                                ("heap_bytes_in_use", "heap_blocks_in_use", "heap_bytes_allocated")),
                            "missing helper heap gauges")
                    for action in ("create", "mount", "eject", "verify"):
                        key = action + "_ms"
                        summary[side][key] = median(t[side][key] for t in data["samples"])
            result["workloads"][task] = summary
    extra_workloads(result, folder, archives)
    result["sharing"] = sharing.collect(
        {e: suite[e]["languages"] for e in ENGINES}, trials, read(folder, "builds.json"),
        read(folder, "corpus.json"), read(folder, "scale.json"), archives, read(folder, "unshared.json"))
    if (folder / "gotools.json.gz").exists():
        import go_tools
        result["go_tools"] = go_tools.profiles(read(folder, "gotools.json"), result["metadata"], archives)
    if (folder / "native.json.gz").exists():
        from native_experiment import collect as collect_native
        result["native_apfs"] = collect_native(read(folder, "native.json"), result["metadata"], result["project"])
    if (folder / "performance.json.gz").exists():
        import performance
        import workflows
        result["performance"] = performance.collect(
            read(folder, "performance.json"), result["project"], result["workloads"]["otto"], archives)
        for command in result["performance"]["commands"]:
            command["helper_identity"] = workflows.helper_identity(command, result["tools"])
    if (folder / "live.json.gz").exists():
        import live_read
        runs = read(folder, "live.json")
        require(all(r["macos"] == result["metadata"]["macos"] and r["architecture"] == result["metadata"]["machine"]
                    for r in runs), "live read trials from a different OS or architecture")
        result["live_read"] = live_read.collect(runs, archives)
    result["cache_options"] = mix.cache_options(result)
    return result
