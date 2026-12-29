"""Synthetic rewrite evidence. No helpers, files or mounts are needed."""

from copy import deepcopy
import json
import unittest

import tuning

MIB = 1 << 20
USAGE = dict(process_user_ms=1, process_system_ms=0.25, children_user_ms=0.5,
             children_system_ms=0, process_peak_rss_bytes=2 * MIB)
TIMERS = dict(read_ns=300_000, write_ns=5_000_000, commit_ns=900_000, save_ns=500_000, fetch_ns=600_000,
              write_fetch_ns=400_000, encode_ns=4_000_000, checkpoint_ns=800_000, write_commit_ns=300_000)
PARTS = dict(codec_dispatch=3_100_000, save=500_000, write_fetch=400_000, write_other=700_000,
             read=300_000, commit=900_000, checkpoint=800_000, backend=6_700_000)


def trial(number, engine="rust"):
    mounted = engine != "native"
    cfg = dict(id="builds", codec="lzbitmap", capacity_bytes=12 << 30, shared_blocks=True,
               block_bytes=65536, engine=engine, engine_build="b" * 64) if mounted else None
    size = 4 * MIB
    comparison = dict(verified=True, compared_bytes=size)
    offline = dict(duration_ms=5, physical_bytes=1_200_000 + 200_000 * number, usage=USAGE.copy(),
                   sharing=dict(slots=64, objects=50, stored_bytes=900_000, unshared_bytes=1_100_000))
    previous = 8192 if mounted else 0
    run = dict(schema=1, verified=True, architecture="arm64", macos="27.1", buffer_bytes=MIB,
               config=cfg, engine=engine, edits=2, logical_bytes=size, initial_physical_bytes=previous,
               readback=comparison, remount_readback=comparison.copy() if mounted else None,
               first_verify=deepcopy(offline) if mounted else None, final_verify=offline if mounted else None,
               timing_counters=True if mounted else None, samples=[])
    for i, ms in enumerate(([110, 8, 6], [130, 12, 20])[number]):
        physical = (1_100_000 + number * 100_000 - i * 5000) if mounted else size
        row = dict(generation=i, allocated_bytes=size, physical_bytes=physical, growth_bytes=physical - previous,
                   write_ms=ms - 2, fsync_ms=1.5, replace_ms=0.5, wall_ms=ms, used_bytes=None, checkpoint_ms=None,
                   checkpoint_usage=None, metrics=None, breakdown_ns=None, **USAGE)
        if mounted:
            row.update(used_bytes=8 * MIB, checkpoint_ms=100 if i == 0 else i, checkpoint_usage=USAGE.copy(),
                       metrics=dict(writes=100 if i == 0 else 16 + i, reads=3, commits=i + 1, syncs=5, errors=0,
                                    read_bytes=1024, written_bytes=size, peak_rss_bytes=(20 + i + number) * MIB,
                                    user_cpu_us=2000, system_cpu_us=1234, cpu_ms=3.234, **TIMERS),
                       breakdown_ns=PARTS.copy())
        run["samples"].append(row)
        previous = physical
    return run


def fixture():
    cases = [dict(id=engine, label=label, runs=[trial(i, engine) for i in range(2)])
             for engine, label in (("native", "Control"), ("rust", "256 KiB, 4 lanes"))]
    return dict(artifact_sha256="a" * 64, groups=[dict(name="Request size", cases=cases)])


class TuningTests(unittest.TestCase):
    def test_pinned_digest_must_match_the_whole_group(self):
        raw = fixture()
        for case in raw["groups"][0]["cases"]:
            for run in case["runs"]:
                run["source_sha256"] = raw["artifact_sha256"]
        self.assertTrue(tuning.collect(raw)["groups"][0]["verified_input"])
        run["source_sha256"] = "d" * 64
        with self.assertRaises(ValueError):
            tuning.collect(raw)
        del run["source_sha256"]
        with self.assertRaises(ValueError):
            tuning.collect(raw)

    def test_optional_verified_reuse_counts(self):
        raw = fixture()
        runs = raw["groups"][0]["cases"][1]["runs"]
        for run in runs:
            for i, row in enumerate(run["samples"]):
                row["metrics"].update(reuse_checks=20, reused_blocks=12 + 2 * i)
        data = tuning.collect(raw)
        self.assertEqual(data["groups"][0]["cases"][1]["io"]["reused_blocks"], 15)
        self.assertIn("15 exact matches", "\n".join(tuning.markdown({"tuning": data})))
        metrics = runs[0]["samples"][1]["metrics"]
        metrics["reused_blocks"] = 21
        with self.assertRaises(ValueError):
            tuning.collect(raw)
        del metrics["reused_blocks"]
        with self.assertRaises(ValueError):
            tuning.collect(raw)

    def test_seed_separated_edits_pooled_and_nested_timers(self):
        raw = fixture()
        before = deepcopy(raw)
        data = tuning.collect(raw)
        self.assertEqual(raw, before)
        group, = data["groups"]
        native, case = group["cases"]
        self.assertEqual((group["trials"], group["edits_per_trial"], case["edit_samples"]), (2, 2, 4))
        self.assertEqual((case["seed_ms"], case["edit_ms"], case["edit_range_ms"]), (120, 10, [6, 20]))
        self.assertEqual((case["checkpoint_ms"], case["helper_cpu_ms"], case["peak_rss_mib"]), (1.5, 3.234, 22.5))
        self.assertEqual((case["last_checkpoint_mb"], case["final_mb"]), (1.14, 1.3))
        self.assertEqual((case["io"]["writes"], case["io"]["commits"]), (17.5, 2.5))
        self.assertEqual(case["backend_ms"], {k: value / 1e6 for k, value in PARTS.items()})
        self.assertIsNone(native["backend_ms"])
        self.assertEqual(native["final_mb"], 4 * MIB / 1e6)
        lines = tuning.markdown({"tuning": data})
        self.assertIsInstance(lines, list)
        text = "\n".join(lines)
        for phrase in ("2 fresh trials × 2 edits", "10.0 (6.0–20.0)", "17.5", "6.70", "after remount",
                       "Native APFS", "256 KiB, 4 lanes", "64 KiB, dedup on", "1.14 / 1.30"):
            self.assertIn(phrase, text)
        self.assertNotIn(raw["artifact_sha256"], text)
        json.dumps(data, allow_nan=False)

    def test_mixed_cases_legacy_helper_and_independent_groups(self):
        raw = fixture()
        cases = raw["groups"][0]["cases"]
        old = dict(id="previous", label="Legacy", runs=[trial(i, "blood") for i in range(2)])
        for run in old["runs"]:
            run["config"].update(engine_build="c" * 64, codec="lz4", shared_blocks=False, block_bytes=32768)
            run["timing_counters"] = False
            for key in ("first_verify", "final_verify"):
                run[key].pop("sharing")
            for row in run["samples"]:
                row["breakdown_ns"] = None
                for key in TIMERS:
                    row["metrics"].pop(key)
        cases.append(old)
        second = deepcopy(raw["groups"][0])
        second["name"] = "One run"
        for case in second["cases"]:
            case["id"] += "-short"
            case["runs"].pop()
            case["runs"][0]["samples"].pop()
            case["runs"][0]["edits"] = 1
        raw["groups"].append(second)
        data = tuning.collect(raw)
        self.assertIsNone(data["groups"][0]["cases"][-1]["backend_ms"])
        self.assertEqual(data["groups"][1]["trials"], 1)
        self.assertIn("Blood LZ4 32 KiB, dedup off", "\n".join(tuning.markdown({"tuning": data})))

    def test_bad_group_or_incomparable_trials(self):
        for change in (
            lambda r, g, c: r.update(artifact_sha256="a" * 63),
            lambda r, g, c: r.update(groups=[]),
            lambda r, g, c: g.update(name="unexpected\nheader"),
            lambda r, g, c: g["cases"].pop(0),
            lambda r, g, c: g["cases"].pop(),
            lambda r, g, c: c.update(id="native"),
            lambda r, g, c: c.update(label="name | forged"),
            lambda r, g, c: c["runs"].pop(),
            lambda r, g, c: c["runs"][0].update(architecture="x86_64"),
            lambda r, g, c: c["runs"][1]["config"].update(codec="lz4"),
            lambda r, g, c: c["runs"][1]["config"].update(engine_build="a" * 64),
        ):
            raw = fixture()
            group = raw["groups"][0]
            change(raw, group, group["cases"][1])
            with self.subTest(line=change.__code__.co_firstlineno), self.assertRaises(ValueError):
                tuning.collect(raw)

    def test_native_measurements_must_match_workload_and_have_no_helper_data(self):
        def shorter(run):
            run["edits"] -= 1
            run["samples"].pop()

        def other_size(run):
            run["logical_bytes"] -= 64
            run["readback"]["compared_bytes"] = run["logical_bytes"]

        for change in (shorter, other_size, lambda r: r.update(timing_counters=False),
                       lambda r: r["samples"][1].update(checkpoint_ms=1),
                       lambda r: r["samples"][0].update(allocated_bytes=512),
                       lambda r: r["samples"][2].update(metrics={})):
            raw = fixture()
            change(raw["groups"][0]["cases"][0]["runs"][0])
            with self.subTest(line=change.__code__.co_firstlineno), self.assertRaises(ValueError):
                tuning.collect(raw)

    def test_incomplete_or_inconsistent_rewrite(self):
        for change in (
            lambda r, s: r.update(verified=1),
            lambda r, s: r.update(error="failed"),
            lambda r, s: r.update(schema=True),
            lambda r, s: r.update(timing_counters=False),
            lambda r, s: r["readback"].update(compared_bytes=1),
            lambda r, s: r["remount_readback"].update(verified=False),
            lambda r, s: r["first_verify"].update(physical_bytes=0),
            lambda r, s: r["final_verify"]["sharing"].update(objects=1000),
            lambda r, s: r["samples"].pop(),
            lambda r, s: r["samples"][0].update(generation=True),
            lambda r, s: s.update(growth_bytes=0),
            lambda r, s: s.update(fsync_ms=0),
            lambda r, s: s.update(checkpoint_ms=float("nan")),
            lambda r, s: s["checkpoint_usage"].update(children_user_ms=float("inf")),
            lambda r, s: s["metrics"].update(errors=1),
            lambda r, s: s["metrics"].update(peak_rss_bytes=1),
            lambda r, s: s["metrics"].update(cpu_ms=0),
            lambda r, s: s["metrics"].update(heap_blocks_in_use=50),
            lambda r, s: s["metrics"].update(read_ns=False),
            lambda r, s: s["metrics"].pop("commit_ns"),
            lambda r, s: s["metrics"].update(fetch_ns=800_000),
            lambda r, s: s["metrics"].update(write_commit_ns=1_000_000),
            lambda r, s: s["breakdown_ns"].update(codec_dispatch=3_500_000),
            lambda r, s: s["breakdown_ns"].update(backend=7_000_000),
        ):
            raw = fixture()
            run = raw["groups"][0]["cases"][1]["runs"][0]
            change(run, run["samples"][1])
            with self.subTest(line=change.__code__.co_firstlineno), self.assertRaises(ValueError):
                tuning.collect(raw)


if __name__ == "__main__":
    unittest.main()
