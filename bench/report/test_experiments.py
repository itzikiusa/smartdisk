"""Small, offline cases with the same record shapes as the Otto benchmarks."""
import copy
import json
import unittest

from collect import SIDES, experiments
from experiments import CHECK, SPLIT, markdown


REFERENCE = dict(revision="1" * 40, incremental=True, jobs=4, edits=1, rustc="rustc")
ARCHIVES = dict(blood="b", rust="r")
MB = 1_000_000


def trial(layout, side):
    mounted = side != "native"
    split = layout == SPLIT
    cfg = dict(engine=side, engine_build=ARCHIVES[side], block_bytes=65536,
               codec="lzbitmap", shared_blocks=True) if mounted else None
    samples = []

    def checkpoint(name, size, target=2):
        point = dict(phase=name, stat_allocated_bytes=size * MB, logical_bytes=size * MB)
        if mounted:
            point.update(physical_bytes=size * MB // 2,
                         metrics=dict(peak_rss_bytes=(32 if name == "before" else 64) * 2**20,
                                      system_cpu_us=100, user_cpu_us=500 if name == "before" else 2500, errors=0))
        if split:
            cost = point.get("physical_bytes", point["stat_allocated_bytes"])
            point.update(native_bytes=target * MB, native_logical=target * MB, combined_bytes=target * MB + cost)
        samples.append(point)

    def command(name, generation=1):
        row = dict(phase=name, seconds=1.2 if mounted else 1, system_seconds=0.5,
                   user_seconds=1 if mounted else 0.5, verified=True)
        if split:
            row.update(generation=generation, same_inode=False, wrapper_verify_seconds=0.4 if mounted else 0.3)
            if name == "core-tests":
                row.update(tests_passed=10)
            else:
                row.update(binary_bytes=MB // 2)
        else:
            row.update(diagnostic=name == "diagnostic", fresh=name in ("warm", "recheck"))
        samples.append(row)

    checkpoint("before", 0)
    command("cold")
    checkpoint("built", 8)
    if split:
        for _ in range(3):
            command("unchanged")
    command("edit", 2)
    command("warm", 2)
    if not split:
        command("diagnostic")
        command("correct")
    command("restore", 3)
    if split:
        checkpoint("edited", 10)
        command("core-tests", 3)
    checkpoint("tested", 12)
    snapshot = dict(sha256="1" * 64, files=5, logical_bytes=12 * MB)
    samples.append(dict(phase="readback", **snapshot))
    if mounted:
        if split:
            samples.append(dict(phase="remount"))
            samples.append(dict(phase="reopen-reuse", fresh=True, verified=True, generation=3,
                                same_inode=False, seconds=0.15, before_wrapper_verify_seconds=0.2,
                                wrapper_verify_seconds=0.6))
        else:
            command("recheck")
        samples.append(dict(phase="reread", **snapshot))
        checkpoint("reopened", 12)
    return dict(**REFERENCE, layout=layout, verified=True, objcopy_checked=True, config=cfg, samples=samples)


def row(run, phase):
    return next(s for s in run["samples"] if s["phase"] == phase)


class ExperimentTests(unittest.TestCase):
    def setUp(self):
        self.layouts = {key: [trial(key, s) for s in SIDES] for key in (CHECK, SPLIT)}

    def collect(self):
        return experiments(self.layouts, REFERENCE, ARCHIVES)

    def test_separate_controls_and_helper_scope(self):
        results = self.collect()
        self.assertEqual(results[CHECK]["native"]["host"], 12 * MB)
        self.assertEqual(results[CHECK]["blood"]["host"], 6 * MB)
        self.assertEqual(results[SPLIT]["native"]["host"], 14 * MB)
        wrapped = results[SPLIT]["rust"]
        self.assertEqual(wrapped["storage"]["built"], dict(cache=4 * MB, native=2 * MB, host=6 * MB))
        self.assertEqual(wrapped["storage"]["edited"]["host"], 7 * MB)
        self.assertEqual(wrapped["host"], 8 * MB)
        self.assertEqual(wrapped["counts"]["unchanged"], 3)
        self.assertEqual(wrapped["compiler_cpu_ms"]["edit"], 1500)
        self.assertEqual(wrapped["helper"], dict(cpu_ms=2, peak_rss_bytes=64 * 2**20))
        self.assertEqual(wrapped["distinct"], 1)
        self.assertNotIn("helper", results[SPLIT]["native"])
        self.assertNotIn("recheck", results[CHECK]["blood"]["times"])
        self.assertNotIn("wrapper_verify_ms", results[CHECK]["blood"])
        self.assertNotIn("reopen_reuse", results[CHECK]["blood"])
        self.assertNotIn("reopen_reuse", results[SPLIT]["native"])
        self.assertNotIn("reopen-reuse", wrapped["times"])

    def test_split_verification_cannot_inflate_cargo_or_expose_paths(self):
        self.layouts[SPLIT] = [copy.deepcopy(t) for t in self.layouts[SPLIT] * 3]
        for i, duration in enumerate((0.1, 0.25, 2)):
            run = self.layouts[SPLIT][3 * i + 1]
            row(run, "edit").update(wrapper_verify_seconds=duration, path="/private/example")
            row(run, "reopen-reuse").update(seconds=duration * 2,
                                             before_wrapper_verify_seconds=duration * 3,
                                             wrapper_verify_seconds=duration * 4,
                                             executable="/private/example")
        result = self.collect()
        item = result[SPLIT]["blood"]
        self.assertEqual(item["times"]["edit"], 1200)
        self.assertEqual(item["compiler_cpu_ms"]["edit"], 1500)
        self.assertEqual(item["wrapper_verify_ms"]["edit"], 250)
        self.assertEqual(item["wrapper_verify_ms"]["warm"], 400)
        self.assertEqual(item["reopen_reuse"], dict(count=3, cargo_ms=500, before_ms=750, after_ms=1000))
        self.assertNotIn("/private", json.dumps(result))

    def test_split_controls_and_remount_have_separate_tables(self):
        regular = dict(trials=3, timings_ms=dict(edit=800))
        lines = markdown(dict(experiments=self.collect(), workloads=dict(otto=dict(native=regular))))
        self.assertIn("| Ordinary APFS | 3 | 800.00 ms | — | — | — |", lines)
        self.assertIn("| Split APFS | 1 | 1.000 s | +25.0% | — | 300.00 ms |", lines)
        self.assertIn("| Blood split | 1 | 1.200 s | +50.0% | +20.0% | 400.00 ms |", lines)
        self.assertIn("| Rebuild after edit | 1 | 300.00 ms | 400.00 ms | 400.00 ms |", lines)
        self.assertIn("| Rust | 1 of 1 | 200.00 ms | 150.00 ms | 600.00 ms |", lines)

    def test_split_rejects_malformed_wrapper_and_reuse(self):
        for phase, changes in [
            ("cold", dict(wrapper_verify_seconds=None)), ("warm", dict(wrapper_verify_seconds=True)),
            ("unchanged", dict(same_inode=True)), ("warm", dict(same_inode=True)),
            ("edit", dict(wrapper_verify_seconds=float("nan"))), ("core-tests", dict(wrapper_verify_seconds=0)),
            ("reopen-reuse", dict(fresh=False)), ("reopen-reuse", dict(verified=False)),
            ("reopen-reuse", dict(generation=4)), ("reopen-reuse", dict(same_inode=True)),
            ("reopen-reuse", dict(seconds=0)), ("reopen-reuse", dict(before_wrapper_verify_seconds=-1)),
            ("reopen-reuse", dict(wrapper_verify_seconds=float("inf"))),
        ]:
            broken = copy.deepcopy(self.layouts)
            row(broken[SPLIT][1], phase).update(changes)
            with self.subTest(phase=phase, changes=changes), self.assertRaises(ValueError):
                experiments(broken, REFERENCE, ARCHIVES)
        del row(self.layouts[SPLIT][0], "restore")["wrapper_verify_seconds"]
        with self.assertRaises(ValueError):
            self.collect()

    def test_reuse_probe_must_be_unique_and_after_remount_on_split_only(self):
        for layout, side in ((CHECK, 1), (SPLIT, 0), (SPLIT, 1)):
            broken = copy.deepcopy(self.layouts)
            broken[layout][side]["samples"].append(row(broken[SPLIT][1], "reopen-reuse"))
            with self.subTest(layout=layout, side=side), self.assertRaises(ValueError):
                experiments(broken, REFERENCE, ARCHIVES)
        for key in ("remount", "reopen-reuse"):
            broken = copy.deepcopy(self.layouts)
            run = broken[SPLIT][2]
            run["samples"].remove(row(run, key))
            with self.subTest(key=key), self.assertRaises(ValueError):
                experiments(broken, REFERENCE, ARCHIVES)
        run = self.layouts[SPLIT][2]
        probe = row(run, "reopen-reuse")
        run["samples"].remove(probe)
        run["samples"].insert(0, probe)
        with self.assertRaises(ValueError):
            self.collect()

    def test_add_each_trial_before_median(self):
        # The component medians add up to 8 MB, while the median of sums is 12 MB.
        self.layouts[SPLIT] *= 3
        self.layouts[SPLIT] = [copy.deepcopy(t) for t in self.layouts[SPLIT]]
        for position, cache, native in ((4, 10, 2), (7, 2, 10)):
            row(self.layouts[SPLIT][position], "tested").update(
                physical_bytes=cache * MB, native_bytes=native * MB,
                native_logical=native * MB, combined_bytes=(cache + native) * MB)
        item = self.collect()[SPLIT]["blood"]
        self.assertEqual(item["host"], 12 * MB)
        self.assertEqual(item["trials"], 3)
        self.assertEqual(item["counts"]["edit"], 3)

    def test_one_executable_with_two_names(self):
        for trial in self.layouts[SPLIT]:
            for sample in trial["samples"]:
                if "same_inode" in sample:
                    sample["same_inode"] = True
                if "native_bytes" in sample:
                    # A single half-MB binary plus the wrapper’s metadata.
                    sample["native_bytes"] = sample["native_logical"] = MB // 2 + 8192
                    cost = sample.get("physical_bytes", sample["stat_allocated_bytes"])
                    sample["combined_bytes"] = sample["native_bytes"] + cost
        result = self.collect()[SPLIT]
        for side in SIDES:
            self.assertEqual(result[side]["distinct"], 0)
            self.assertEqual(result[side]["host"], (12 if side == "native" else 6) * MB + MB // 2 + 8192)

    def test_markdown_compares_medians_with_matching_controls(self):
        lines = markdown(dict(experiments=self.collect()))
        self.assertIsInstance(lines, list)
        self.assertIn("| First check | 1 | 1.000 s | 1.200 s | 1.200 s | +20.0% | +20.0% |", lines)
        self.assertIn("| After tests | 14.00 MB | 8.00 MB | 8.00 MB | -42.9% | -42.9% |", lines)
        self.assertIn("| After restore | 12.00 MB | 6.00 MB | 6.00 MB | -50.0% | -50.0% |", lines)
        self.assertIn("| Native link | 2.00 ms | 2.00 ms | 64.0 MiB | 64.0 MiB |", lines)
        self.assertIn("One fresh trial", "\n".join(lines))

    def test_rejects_underreported_costs_or_invalid_experiment(self):
        for layout, phase, change in (
            (SPLIT, "edited", dict(combined_bytes=1)), (SPLIT, "built", dict(native_logical=MB // 2)),
            (SPLIT, "tested", dict(native_bytes=0)), (SPLIT, "core-tests", dict(tests_passed=11)),
            (SPLIT, "warm", dict(generation=3)), (CHECK, "warm", dict(fresh=False)),
            (CHECK, "recheck", dict(fresh=False)), (CHECK, "diagnostic", dict(diagnostic=False)),
            (CHECK, "correct", dict(verified=False)), (CHECK, "tested", dict(native_bytes=123)),
            (CHECK, "reread", dict(files=2)), (CHECK, "cold", dict(system_seconds=-1)),
        ):
            broken = copy.deepcopy(self.layouts)
            row(broken[layout][1], phase).update(change)
            with self.subTest(layout=layout, phase=phase, change=change), self.assertRaises(ValueError):
                experiments(broken, REFERENCE, ARCHIVES)

    def test_rejects_unpaired_or_missing_evidence(self):
        broken = copy.deepcopy(self.layouts)
        broken[CHECK].pop()
        with self.assertRaises(ValueError):
            experiments(broken, REFERENCE, ARCHIVES)
        for phase in ("built", "tested", "reread", "edit", "recheck"):
            broken = copy.deepcopy(self.layouts)
            r = broken[CHECK][2]
            r["samples"].remove(row(r, phase))
            with self.subTest(phase=phase), self.assertRaises(ValueError):
                experiments(broken, REFERENCE, ARCHIVES)
        uncalibrated = copy.deepcopy(self.layouts)
        del uncalibrated[SPLIT][1]["objcopy_checked"]
        with self.assertRaises(ValueError):
            experiments(uncalibrated, REFERENCE, ARCHIVES)
        self.layouts[SPLIT][1]["config"]["engine_build"] = "unexpected"
        with self.assertRaises(ValueError):
            self.collect()


if __name__ == "__main__":
    unittest.main()
