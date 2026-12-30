"""Synthetic evidence for the multi-checkout report. No compiler or helper process."""
import json
import unittest

import worktree_storage as storage


GIB = storage.GIB


def fixture(side):
    cfg = None
    if side != "native":
        cfg = dict(engine=side, engine_build=("a" if side == "blood" else "b") * 64, id="builds",
                   codec="lzbitmap", block_bytes=65536, shared_blocks=True, capacity_bytes=256 * GIB)
    rows = []
    run = dict(schema=1, layout="worktrees", trees=2, jobs=4, incremental=False, verified=True,
               revision="c" * 40, rustc="rustc 1.95.0 (f00a 2026-01-05)", machine="arm64", system="27.0",
               shared_registry=True, manifest_equal=True, objcopy_checked=True, signatures_checked=True,
               config=cfg, samples=rows)

    def sample(phase, i=0, step=0):
        row = dict(phase=phase)
        if phase in ("built", "before", "reopened", *storage.COMMANDS, "reopen-exec"):
            row["tree"] = i
        if phase in ("before", "built", "readback", "reread", "reopened"):
            row.update(files=15 * i, logical_bytes=12 * GIB * i, stat_allocated_bytes=10 * GIB * i, seconds=.2)
        if phase == "reread":
            row["verified"] = True
        if phase in (*storage.COMMANDS, "reopen-exec"):
            row.update(tag=f"edit-{i}", verified=True, binary_bytes=20000 + i)
        if phase in storage.COMMANDS:
            times = {"cold": 10, "warm": 1, "reopen-reuse": 2}
            warm = phase != "cold"
            row.update(seconds=times[phase] * i * (1.1 if cfg else 1), user_seconds=1.0, system_seconds=.1,
                       fresh=warm, artifacts=5, fresh_artifacts=5 if warm else 0)
        if cfg and phase not in (*storage.COMMANDS, "reopen-exec", "readback", "reread"):
            row.update(helper_seconds=.5, physical_bytes=5 * GIB * i or 4096)
            if phase in ("mount", "before", "built", "remount", "reopened"):
                metrics = dict.fromkeys(storage.COUNTERS, step)
                metrics.update(user_cpu_us=step * 1000000, system_cpu_us=step * 500000, errors=0,
                               peak_rss_bytes=(100 + step) * 1024**2)
                row.update(metrics=metrics, used_bytes=10 * GIB * i + 4096)
            if phase in ("verify", "last_verify"):
                row["sharing"] = dict(slots=40, objects=10, stored_bytes=4000, unshared_bytes=16000)
        if phase in ("before", "built", "reopened"):
            row["host_bytes"] = row.get("physical_bytes", row["stat_allocated_bytes"])
        rows.append(row)

    if cfg:
        sample("create")
        sample("mount")
    sample("before", step=1)
    for i in (1, 2):
        sample("cold", i)
        sample("warm", i)
        sample("built", i, i + 1)
    sample("readback", 2)
    if cfg:
        for name in ("eject", "verify", "remount"):
            sample(name, 2)
    sample("reread", 2)
    for phase in ("reopen-exec", "reopen-reuse"):
        for i in (1, 2):
            sample(phase, i)
    sample("reopened", 2, 1)
    if cfg:
        sample("last_eject", 2)
        sample("last_verify", 2)
    return run


def raw(*sides):
    return dict(groups=[dict(name="Otto dev", runs=[fixture(s) for s in sides])])


def find(trial, phase):
    return next(row for row in trial["samples"] if row["phase"] == phase)


class StorageTests(unittest.TestCase):
    def test_compare_native_and_one_or_both_engines(self):
        for candidates in (("rust",), ("blood",), ("blood", "rust")):
            inputs = raw(*candidates, "native")
            group = storage.collect(inputs)["groups"][0]
            self.assertEqual(list(group["sides"]), ["native", *candidates])
            native = group["sides"]["native"]
            self.assertIsNone(native["helper"])
            self.assertEqual(native["host_bytes"], 20 * GIB)
            self.assertEqual(native["cargo_seconds"], 39)
            for side in candidates:
                row = group["sides"][side]
                self.assertEqual(row["native_per_host"], 2)
                self.assertEqual(row["saved_bytes"], 10 * GIB)
                self.assertEqual(row["points"][0]["saved_bytes"], 5 * GIB)
                self.assertEqual(row["cold_seconds"], 16.5)
                self.assertAlmostEqual(row["warm_delta_pct"], 10)
                self.assertAlmostEqual(row["cargo_delta_pct"], 10)
                self.assertEqual(row["helper"]["cpu_seconds"], 3)
                self.assertEqual(row["helper"]["peak_rss_bytes"], 103 * 1024**2)
                self.assertEqual(row["sharing"]["duplicates"], 30)
                self.assertEqual(row["sharing"]["saved_bytes"], 12000)
                self.assertEqual(row["last_sharing"]["saved_pct"], 75)

    def test_markdown_and_json_discard_private_diagnostics(self):
        inputs = raw("native", "rust")
        find(inputs["groups"][0]["runs"][1], "cold")["private"] = "/sensitive/location"
        result = storage.collect(inputs)
        text = "\n".join(storage.markdown({"trees": result}))
        self.assertNotIn("sensitive", json.dumps(result) + text)
        self.assertIn("identical-copy", text)
        self.assertIn("2.00×", text)
        self.assertIn("30 repeated", text)
        self.assertIn("Native / Rust", text)
        self.assertNotIn("Native / Blood", text)

    def test_compare_each_checkout_to_its_own_baseline_including_exact_threshold(self):
        inputs = raw("native", "rust")
        mounted = inputs["groups"][0]["runs"][1]
        find(mounted, "warm")["seconds"] = 1.05
        find(mounted, "reopen-reuse")["seconds"] = 2.10001
        [s for s in mounted["samples"] if s["phase"] == "cold"][1]["seconds"] = 19
        result = storage.collect(inputs)
        side = result["groups"][0]["sides"]["rust"]
        first, second = side["points"]
        self.assertEqual(first["within_5pct"], dict(warm=1, cold=0, reopen=0))
        self.assertEqual(second["within_5pct"], dict(warm=1, cold=1, reopen=0))
        self.assertAlmostEqual(first["total_seconds"], 14.15001)
        self.assertAlmostEqual(second["total_seconds"], side["cargo_seconds"])
        self.assertAlmostEqual(second["total_delta_pct"], side["cargo_delta_pct"])
        self.assertIn("| Rust | 1/2 | 1/2 | 0/2 |", "\n".join(storage.markdown({"trees": result})))

    def test_separate_command_and_helper_cpu_from_elapsed_time(self):
        inputs = raw("native", "blood")
        mounted = inputs["groups"][0]["runs"][1]
        find(mounted, "cold").update(user_seconds=21, system_seconds=2)
        find(mounted, "warm").update(user_seconds=.25, system_seconds=.125)
        find(mounted, "reopen-reuse").update(user_seconds=.5, system_seconds=.25)
        result = storage.collect(inputs)
        sides = result["groups"][0]["sides"]
        self.assertNotIn("helper_cpu_seconds", sides["native"]["points"][0])
        first, second = sides["blood"]["points"]
        self.assertEqual((first["cold_cpu_seconds"], first["warm_cpu_seconds"], first["reopen_cpu_seconds"]),
                         (23, .375, .75))
        self.assertEqual(first["helper_peak_rss_bytes"], 102 * 1024**2)
        self.assertEqual(first["helper_cpu_seconds"] + second["helper_cpu_seconds"],
                         sides["blood"]["helper"]["cpu_seconds"])
        self.assertIn("| 1 | 10.00 / 1.10 | 11.00 / 23.00 |", "\n".join(storage.markdown({"trees": result})))

    def test_reject_unmatched_inputs(self):
        for sides in (("native",), ("blood", "rust"), ("native", "native"), ("native", "blood", "blood")):
            with self.subTest(sides=sides), self.assertRaises(ValueError):
                storage.collect(raw(*sides))
        for key, value in (("revision", "d" * 40), ("verified", False), ("trees", 1), ("machine", "x86_64"),
                           ("rustc", "rustc 1.90.0"), ("shared_registry", False), ("jobs", 2),
                           ("manifest_equal", False), ("objcopy_checked", False), ("signatures_checked", False),
                           ("incremental", True)):
            inputs = raw("native", "blood")
            inputs["groups"][0]["runs"][1][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                storage.collect(inputs)
        for key, value in (("codec", "lzfse"), ("block_bytes", 131072), ("capacity_bytes", 128 * GIB),
                           ("engine_build", "bad"), ("id", "go")):
            inputs = raw("native", "rust", "blood")
            inputs["groups"][0]["runs"][1]["config"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                storage.collect(inputs)

    def test_match_counts_are_cumulative_and_keep_host_totals_unchanged(self):
        inputs = raw("native", "rust")
        for run in inputs["groups"][0]["runs"]:
            for phase in ("readback", "reread"):
                find(run, phase)["earlier_matches"] = [dict(files=0, bytes=0), dict(files=7, bytes=6 * GIB)]
        result = storage.collect(inputs)
        native = result["groups"][0]["sides"]["native"]
        self.assertEqual(native["host_bytes"], 20 * GIB)
        self.assertEqual([p["matched_files"] for p in native["points"]], [0, 7])
        self.assertEqual([p["matched_bytes"] for p in native["points"]], [0, 6 * GIB])
        self.assertIn("25.0% of logical output", "\n".join(storage.markdown({"trees": result})))
        find(inputs["groups"][0]["runs"][0], "readback")["earlier_matches"][1]["files"] = 6
        with self.assertRaisesRegex(ValueError, "changed after reopen"):
            storage.collect(inputs)

    def test_reject_impossible_match_counts(self):
        none = dict(files=0, bytes=0)
        for counts in ([], [none], [dict(files=1, bytes=3), none],
                       [none, dict(files=16, bytes=16)], [none, dict(files=1, bytes=12 * GIB + 1)],
                       [none, dict(files=0, bytes=1)], [none, dict(files=3, bytes=2)],
                       [none, dict(files=True, bytes=1)], [none, dict(none, extra=2)], [none, None]):
            inputs = raw("native", "rust")
            for phase in ("readback", "reread"):
                find(inputs["groups"][0]["runs"][1], phase)["earlier_matches"] = counts
            with self.subTest(counts=counts), self.assertRaises(ValueError):
                storage.collect(inputs)

    def test_bad_phase_cache_timing_or_storage(self):
        cases = [
            ("cold", "fresh", True), ("warm", "fresh_artifacts", 4), ("warm", "verified", False),
            ("reopen-exec", "tag", "edit-2"), ("reopen-reuse", "seconds", float("nan")),
            ("cold", "user_seconds", -1), ("warm", "seconds", True), ("built", "host_bytes", 1),
            ("built", "logical_bytes", 24 * GIB), ("reopened", "physical_bytes", 0),
            ("readback", "files", 31), ("reread", "logical_bytes", 3), ("reread", "verified", False),
            ("last_eject", "helper_seconds", 0), ("last_verify", "sharing", {}), ("verify", "phase", "bogus"),
        ]
        for phase, key, value in cases:
            inputs = raw("native", "rust")
            find(inputs["groups"][0]["runs"][1], phase)[key] = value
            with self.subTest(phase=phase, key=key), self.assertRaises(ValueError):
                storage.collect(inputs)

    def test_invalid_sharing_and_helper_measurements(self):
        for phase, group, key, value in (
                ("verify", "sharing", "stored_bytes", 1000000), ("last_verify", "sharing", "objects", 41),
                ("verify", "sharing", "unshared_bytes", 3999), ("before", "metrics", "errors", 1),
                ("built", "metrics", "system_cpu_us", 0), ("reopened", "metrics", "peak_rss_bytes", 0)):
            inputs = raw("native", "rust")
            find(inputs["groups"][0]["runs"][1], phase)[group][key] = value
            with self.subTest(phase=phase, key=key), self.assertRaises(ValueError):
                storage.collect(inputs)
        inputs = raw("native", "rust")
        inputs["groups"][0]["runs"][1]["config"]["shared_blocks"] = False
        with self.assertRaises(ValueError):
            storage.collect(inputs)


if __name__ == "__main__":
    unittest.main()
