import copy
from pathlib import Path
import tempfile
import unittest

from archive import abi, encode, fallback, guarded_writes, read_ranges, reuse_checks
from collect import allocator_totals, codec_replay, gui_trials, projects, scale_check, SIDES
from performance import original_builds


class AllocatorCounts(unittest.TestCase):
    def case(self, engine="rust", buffers="request"):
        def stats(calls, n, maps=0):
            return dict(operations=n, heap_calls=calls, mmap_calls=maps, requested_bytes=calls * 321)
        return dict(engine=engine, buffers=buffers, setup=stats(1, 1), first=stats(7, 1, 2), warm=stats(20, 5))

    def test_first_call_is_outside_the_repeated_probe(self):
        rows = [self.case(), self.case(), self.case("blood"), self.case("rust", "reuse")]
        sums = allocator_totals(rows)
        self.assertEqual(sums["request"]["rust"], dict(cases=2, setup_calls=2, first_calls=14,
                         first_maps=4, warm_ops=10, warm_calls=40, warm_bytes=12840))
        self.assertEqual(sums["request"]["blood"]["warm_calls"], 20)
        self.assertEqual(sums["reuse"]["rust"]["warm_ops"], 5)

    def test_invalid_probe_cannot_lower_the_heap_totals(self):
        for stage, key, value in (("first", "operations", 2), ("warm", "operations", 0),
                                  ("warm", "heap_calls", -1), ("setup", "mmap_calls", False),
                                  ("warm", "requested_bytes", 1.5)):
            entry = self.case()
            entry[stage][key] = value
            with self.subTest(stage=stage, key=key), self.assertRaises(ValueError):
                allocator_totals([entry])


def example_trial(side):
    mounted = side != "native"
    config = dict(engine=side, block_bytes=65536, codec="lzbitmap", shared_blocks=True) if mounted else None
    timings = ("cold", "unchanged", "unchanged", "unchanged", "edit", "warm", "restore", "core-tests")
    samples = [dict(phase=p, seconds=1.25, user_seconds=2, system_seconds=1, verified=True, tests_passed=1)
               for p in timings]
    for name in ("before", "built", "edited", "tested"):
        samples.append(dict(phase=name, logical_bytes=8, stat_allocated_bytes=10, physical_bytes=5, used_bytes=7,
                            metrics=dict(peak_rss_bytes=12, system_cpu_us=100,
                                         user_cpu_us=0 if name == "before" else 1700, errors=0)))
    samples.append(dict(phase="readback", sha256="a" * 64, files=3))
    if mounted:
        samples.append(dict(phase="reread", sha256="a" * 64, files=3))
        samples.extend(dict(phase=name, helper_seconds=0.125) for name in
                       ("create", "mount", "eject", "verify", "remount"))
    return dict(revision="1" * 40, jobs=4, edits=1, incremental=True, rustc="rustc", verified=True,
                config=config, samples=samples, objcopy_checked=True)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.trials = [example_trial(side) for side in SIDES]

    def test_fallback_requires_paired_modes_and_all_reopens(self):
        with tempfile.TemporaryDirectory() as root:
            log = Path(root) / "direct.log"
            line = "Verified failed-encoding recovery in 10 configurations (130 reopens).\n"
            log.write_text(line)
            self.assertEqual(fallback(log), dict(fallback_configs=10, fallback_reopens=130))
            for bad in ("", line * 2, line.replace("130", "129"), line.replace("10", "9").replace("130", "117")):
                log.write_text(bad)
                with self.assertRaises(ValueError):
                    fallback(log)

    def test_guarded_writes_include_raw_controls_and_all_reopens(self):
        with tempfile.TemporaryDirectory() as root:
            log = Path(root) / "direct.log"
            line = "Verified 2016 guarded writes, 216 rollbacks and 252 reopens in 36 configurations.\n"
            log.write_text(line)
            self.assertEqual(guarded_writes(log, 10)["aborted_writes"], 216)
            for bad in ("", line * 2, line.replace("252", "251"), line.replace("216", "210")):
                log.write_text(bad)
                with self.assertRaises(ValueError):
                    guarded_writes(log, 10)

    def test_reuse_requires_all_image_comparisons_and_rejections(self):
        with tempfile.TemporaryDirectory() as root:
            log = Path(root) / "direct.log"
            line = "Verified 480 reuse comparisons, 60 rejected candidates and 30 tasks in 30 configurations.\n"
            log.write_text(line)
            self.assertEqual(reuse_checks(log, 10)["rejected_candidates"], 60)
            for bad in ("", line * 2, line.replace("480", "479"), line.replace("60", "59"),
                        line.replace("30 tasks", "29 tasks")):
                log.write_text(bad)
                with self.assertRaises(ValueError):
                    reuse_checks(log, 10)

    def test_read_ranges_require_matching_configuration_and_fault_counts(self):
        with tempfile.TemporaryDirectory() as root:
            log = Path(root) / "direct.log"
            line = "Verified 6420 read ranges and 1920 rejected reads in 30 configurations.\n"
            log.write_text(line)
            self.assertEqual(read_ranges(log, 10)["read_ranges"], 6420)
            for bad in ("", line * 2, line.replace("6420", "6419"), line.replace("1920", "1919")):
                log.write_text(bad)
                with self.assertRaises(ValueError):
                    read_ranges(log, 10)

    def test_codec_replay_checks_builds_all_four_modes_and_the_initial_write(self):
        archives = dict(rust="a" * 64, blood="b" * 64)
        cases = []
        for first, other in (("rust", "blood"), ("blood", "rust")):
            for shared in (False, True):
                sessions = [dict(engine=e, engine_build=archives[e], fallbacks=n)
                            for e, n in ((first, 2), (other, 1), (first, 0))]
                cases.append(dict(shared=shared, sessions=sessions, bytes=17301504, partial_writes=128))
        report = dict(cases=cases, verified=True, expected_fallback=True)
        self.assertEqual(codec_replay(report, archives),
                         dict(codec_rejections=12, replay_mounts=12, replay_partial_writes=512))
        for sample in (cases[:-1], cases[:-1] + cases[:1]):
            with self.assertRaises(ValueError):
                codec_replay(dict(report, cases=sample), archives)
        for i, updates in ((0, dict(fallbacks=0)), (1, dict(engine_build="e" * 64)),
                           (1, dict(engine="rust", engine_build=archives["rust"])), (2, dict(fallbacks=-1))):
            failed = copy.deepcopy(report)
            failed["cases"][0]["sessions"][i].update(updates)
            with self.assertRaises(ValueError):
                codec_replay(failed, archives)

    def test_historical_engine_identities_are_pinned_and_cannot_mix(self):
        initial = dict(blood="b" * 64, rust="c" * 64)
        current = dict(blood="d" * 64, rust="e" * 64)
        project = {k: self.trials[0][k] for k in ("revision", "jobs", "edits", "incremental", "rustc")}
        for run in self.trials:
            cfg = run["config"]
            if cfg:
                cfg["engine_build"] = initial[cfg["engine"]]
        base = dict(commit="1" * 40, engine_builds=initial, runs=self.trials)
        self.assertEqual(original_builds(base, project, current), projects(self.trials))
        for archives in (current, dict(rust=initial["rust"]), dict(initial, blood="unknown")):
            with self.assertRaises(ValueError):
                original_builds(dict(base, engine_builds=archives), project, current)
        mixed = copy.deepcopy(self.trials)
        for run in mixed:
            if run["config"] and run["config"]["engine"] == "rust":
                run["config"]["engine_build"] = current["rust"]
        with self.assertRaises(ValueError):
            original_builds(dict(base, runs=self.trials + mixed), project, current)

    def test_gui_requires_paired_launches_and_matching_bundle_sizes(self):
        tools = {k: dict(app_bytes=700, helper_bytes=450) for k in ("blood", "rust")}
        sizes = {k: dict(bundle_bytes=700, helper_bytes=450, executable_bytes=200) for k in tools}
        samples = [dict(round=r, engine=e, startup_ms=100, startup_cpu_ms=22, idle_cpu_ms=3,
                        idle_window_ms=1200, idle_rss_bytes=123)
                   for r, e in ((1, "blood"), (1, "rust"), (2, "rust"), (2, "blood"))]
        report = dict(rounds=2, sizes=sizes, samples=samples)
        self.assertEqual(gui_trials(report, tools)["blood"]["idle_cpu_ms_per_s"], 2.5)
        for fields in ({"samples": samples[:-1]}, {"samples": samples[::-1]},
                       {"samples": [dict(samples[0], idle_window_ms=100)] + samples[1:]},
                       {"sizes": dict(sizes, blood=dict(sizes["blood"], bundle_bytes=500))}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                gui_trials(dict(report, **fields), tools)

    def test_units_and_scope(self):
        result = projects(self.trials)
        self.assertEqual(result["native"]["timings_ms"]["edit"], 1250)
        self.assertEqual(result["blood"]["compiler_cpu_ms"]["edit"], 3000)
        self.assertEqual(result["blood"]["helper"]["cpu_ms"], 1.7)
        self.assertEqual(result["rust"]["helper"]["peak_rss_bytes"], 12)
        self.assertEqual(result["rust"]["mount_ms"], 125)
        self.assertNotIn("helper", result["native"])

    def test_command_rss_requires_complete_per_phase_measurements(self):
        self.assertNotIn("compiler_peak_rss_bytes", projects(self.trials)["native"])
        for run in self.trials:
            for i, row in enumerate(run["samples"]):
                if "seconds" in row:
                    row["peak_rss_bytes"] = 100 + i
        result = projects(self.trials)
        self.assertEqual(result["native"]["compiler_peak_rss_bytes"]["unchanged"], 102)
        self.assertEqual(result["rust"]["compiler_peak_rss_bytes"]["edit"], 104)
        for invalid in (None, True, 0, -1, 0.5):
            self.trials[1]["samples"][0]["peak_rss_bytes"] = invalid
            with self.assertRaises(ValueError):
                projects(self.trials)
        del self.trials[1]["samples"][0]["peak_rss_bytes"]
        with self.assertRaises(ValueError):
            projects(self.trials)

    def test_rejects_misleading_comparisons(self):
        for key, value in (("incremental", False), ("edits", 2), ("jobs", 1), ("verified", False),
                           ("revision", "other"), ("rustc", "other"), ("layout", "native-binary"),
                           ("objcopy_checked", False)):
            bad = copy.deepcopy(self.trials)
            bad[1][key] = value
            with self.subTest(field=key), self.assertRaises(ValueError):
                projects(bad)
        self.trials[-1]["config"]["codec"] = "raw"
        with self.assertRaises(ValueError):
            projects(self.trials)

    def test_requires_complete_equal_trials(self):
        for p in ("reread", "edit", "unchanged", "edited", "before", "core-tests"):
            bad = copy.deepcopy(self.trials)
            samples = bad[2]["samples"]
            samples.remove(next(s for s in samples if s["phase"] == p))
            with self.subTest(phase=p), self.assertRaises(ValueError):
                projects(bad)
        with self.assertRaises(ValueError):
            projects(self.trials + [self.trials[-1]])

    def test_rejects_hash_difference_and_failed_io(self):
        for p, update in (("reread", dict(sha256="b" * 64)), ("core-tests", dict(tests_passed=0)),
                          ("edit", dict(verified=False)), ("core-tests", dict(tests_passed=2)),
                          ("tested", dict(native_bytes=4))):
            bad = copy.deepcopy(self.trials)
            next(s for s in bad[2]["samples"] if s["phase"] == p).update(update)
            with self.subTest(phase=p), self.assertRaises(ValueError):
                projects(bad)
        next(s for s in self.trials[1]["samples"] if s["phase"] == "tested")["metrics"]["errors"] = 1
        with self.assertRaises(ValueError):
            projects(self.trials)

    def test_requires_a_single_abi_result_for_this_engine(self):
        text = ("Rust C ABI tests passed (4 policies, 6 block sizes, 3840 randomized writes, "
                "576 injected decoder errors, 1152 digest tamper cases).\n")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "build.log"
            path.write_text(text)
            self.assertEqual(abi(path, "rust"), dict(abi_edits=3840, decoder_errors=576, digest_errors=1152))
            with self.assertRaises(ValueError):
                abi(path, "blood")
            path.write_text(text * 2)
            with self.assertRaises(ValueError):
                abi(path, "rust")

    def test_scale_requires_both_engines_and_every_file(self):
        builds = dict(blood="b", rust="r")
        snapshot = dict(physical_bytes=8, logical_bytes=12, files=4, live_copies=1,
                        metrics=dict(peak_rss_bytes=128, errors=0))
        trial = dict(verified=True, churn_requested=False, copies_requested=1, source=snapshot,
                     copies=[dict(number=1, checkpoint=snapshot)], through_final_verify=dict(seconds=23),
                     config=dict(engine="rust", engine_build="r", codec="lzbitmap"),
                     reader=dict(engine="blood", engine_build="b", codec="lzbitmap"),
                     remount_readback=dict(snapshot), first_eject=snapshot, after_readback=snapshot, final=snapshot)
        self.assertEqual(scale_check(trial, builds)["read_peak"], 128)
        for key, update in (("reader", trial["config"]), ("reader", dict(codec="lz4")),
                            ("remount_readback", dict(files=3)), ("remount_readback", dict(logical_bytes=13))):
            bad = copy.deepcopy(trial)
            bad[key].update(update)
            with self.subTest(stage=key), self.assertRaises(ValueError):
                scale_check(bad, builds)

    def test_rejects_local_paths_and_remote_addresses(self):
        for text in ("/Users/example/fixture", "log /private/var/test", "/tmp/example",
                     "someone@example.com", "https://example.com"):
            with self.subTest(value=text), self.assertRaises(ValueError):
                encode(dict(item=text))
        self.assertEqual(encode(dict(platform="darwin/arm64")), b'{"platform":"darwin/arm64"}\n')


if __name__ == "__main__":
    unittest.main()
