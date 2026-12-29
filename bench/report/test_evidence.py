import copy
from pathlib import Path
import tempfile
import unittest

from archive import abi, encode
from collect import gui_trials, projects, scale_check, SIDES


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
