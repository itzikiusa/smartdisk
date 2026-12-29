"""Synthetic full-command trials and deliberate evidence mismatches."""
import json
import unittest

from collect import cargo_launches
import workflows

BUILD = "1" * 64
CONFIG = dict(engine="blood", engine_build=BUILD, codec="lzmesh", block_bytes=131072, shared_blocks=True)
PROJECT = dict(revision="2" * 40, jobs=4, incremental=True)


def inventory(size=100):
    return dict(apfs_unique_bytes=size, stat_allocated_bytes=size + 50, full_clone_count=1,
                full_clone_bytes=50, apfs_clone_tracking=True, logical_bytes=size + 50,
                files=3, sha256="3" * 64)


def workflow():
    def metrics():
        return dict(errors=0, peak_rss_bytes=20, written_bytes=3000, read_bytes=9000000,
                    cpu_ms=3, user_cpu_us=2000, system_cpu_us=1000)

    names = list(workflows.NAMES)
    design = [("cold", None, 0), *[("unchanged", None, i) for i in range(1, 4)],
              ("edit", "edit-0", 0), ("warm", "edit-0", 0), ("restore", None, 1)]
    schedule = [dict(phase=phase, tag=tag, order=names if phase == "cold"
                     else [names[(i + d) % len(names)] for d in (0, 1, -1, 2, -2, 3, -3)]) for phase, tag, i in design]
    trials = {}
    for name in names:
        mounted = name != "native"
        wrapped = name not in ("native", "volume", "package", "active")
        dual = name in ("units", "native-final", "package", "active")
        samples = []
        trials[name] = dict(config=CONFIG.copy() if mounted else None, samples=samples)
        if mounted:
            samples.extend([dict(phase="create"), dict(phase="mount", metrics=metrics())])
        if wrapped:
            samples.append(dict(phase="init", seconds=.25, user_seconds=.1, system_seconds=.05))

        def roots():
            return dict(cache=inventory(), native=inventory(20)) if dual else dict(cache=inventory())

        for phase, tag, _ in design + [("unchanged", None, -1)]:
            fresh = phase in ("unchanged", "warm")
            entry = dict(phase=phase, tag=tag, fresh=fresh, verified=True, seconds=10.4 if mounted else 10,
                         strip=None if fresh else "debuginfo", binary_bytes=20, user_seconds=8, system_seconds=1)
            if phase == "edit" and mounted:
                entry["helper"] = dict(checkpoint_seconds=.2, physical_bytes=20, parts_ns=None, metrics=metrics())
            if wrapped:
                entry.update(cargo_seconds=9, launcher_seconds=10)
            if name in ("units", "package", "active"):
                entry.update(external_check_s=2)
                if name in ("package", "active"):
                    entry["builtin_verified"] = True
                if name == "active":
                    entry["incremental_files_bytes"] = 20
            elif wrapped:
                entry.update(included_check_s=.8)
            samples.append(entry)
            if phase in ("cold", "restore"):
                samples.append(dict(phase="built" if phase == "cold" else "edited", inventory=roots(),
                                    physical_bytes=20, host_bytes=40 if dual else (20 if mounted else 100)))
                if mounted:
                    samples[-1]["metrics"] = metrics()
            if phase == "restore":
                samples.append(dict(phase="readback", inventory=roots()))
                if mounted:
                    samples.extend(dict(phase=p) for p in ("eject", "verify", "remount"))
                    samples[-1]["metrics"] = metrics()
                samples.append(dict(phase="reread", files=6 if dual else 3, inventory=roots(),
                                    binary_bytes=20, verified=True))
        samples[-1]["reopened"] = True
        if mounted:
            samples.extend(dict(phase=p) for p in ("last_eject", "last_verify"))
    return dict(PROJECT, rustc="rustc 1.100.0 (abc)", system="27.1", machine="arm64",
                edit_mode="varied", trials=trials, schedule=schedule,
                verified=True, schema=1, edits=1, keep_debug_info=False)


def check(data):
    return workflows.collect([data], PROJECT, {"blood": BUILD})


def phase(data, name, key):
    return next(s for s in data["trials"][name]["samples"] if s["phase"] == key)


def staged():
    data = workflow()
    for p, peak, changed in (("cold", 40, 20), ("edit", 30, 7), ("restore", 25, 6)):
        phase(data, "compressed-final", p).update(native_peak_bytes=peak, changed_bytes=changed, patch_seconds=.4)
    return data


class FullCommandTests(unittest.TestCase):
    def test_consecutive_edits_require_the_declared_schedule_for_every_mode(self):
        grouped = dict(workflow(), edit_order="consecutive")
        with self.assertRaises(ValueError):
            check(grouped)
        schedule = grouped["schedule"]
        edits = [dict(s, order=[name]) for name in schedule[0]["order"] for s in schedule[4:6]]
        schedule[4:6] = edits
        result, = check(grouped)
        self.assertEqual(result["edit_order"], "consecutive")
        self.assertEqual(len(result["cases"]), len(workflows.NAMES))
        schedule.pop(5)
        with self.assertRaises(ValueError):
            check(grouped)

    def test_distinguish_helper_variants_that_use_the_same_engine_archive(self):
        record = dict(workflow(), variant="Serial reads", helper_sha256="1" * 64)
        text = "\n".join(workflows.markdown(dict(commands=check(record))))
        self.assertIn("Serial reads", text)
        self.assertIn("1" * 64, text)
        for update in (dict(variant="../trial"), dict(helper_sha256="incorrect")):
            with self.assertRaises(ValueError):
                check(dict(record, **update))

    def test_trial_counts_both_roots_and_automatic_checks_once(self):
        records = check(workflow())
        rows = {row["mode"]: row for row in records[0]["cases"]}
        self.assertEqual(rows["volume"]["ratio"], 5)
        self.assertEqual(rows["units"]["ratio"], 2.5)
        self.assertEqual(rows["package"]["ratio"], 2.5)
        self.assertEqual(rows["active"]["ratio"], 2.5)
        self.assertEqual(rows["active"]["incremental_files_bytes"], 20)
        self.assertTrue(rows["active"]["builtin_verified"])
        self.assertIn("dependency graph", "\n".join(workflows.markdown(dict(commands=records))))
        self.assertEqual(rows["package"]["helper"]["read_bytes"], 9000000)
        sample, = rows["package"]["helper"]["per_edit"]
        self.assertEqual((sample["read_bytes"], sample["written_bytes"], sample["read_ns"]), (9000000, 3000, None))
        self.assertIn("| Package (built-in) | 1 | 10.400 s | 10.000 s | 9.0 MB",
                      "\n".join(workflows.markdown(dict(commands=records))))
        self.assertIn("9–9 MB", "\n".join(workflows.markdown(dict(commands=records))))
        self.assertEqual(rows["units"]["init_s"], .25)
        self.assertEqual(rows["units"]["first_build_s"], 10.4)
        self.assertAlmostEqual(rows["units"]["cold_s"], 10.65)
        self.assertIsNone(rows["package"]["init_s"])
        self.assertEqual(rows["package"]["cold_s"], 10.4)
        self.assertTrue(rows["package"]["builtin_verified"])
        self.assertTrue(records[0]["incremental"])
        self.assertIsNone(rows["package"]["cargo_s"])
        self.assertAlmostEqual(rows["package"]["checked_delta_pct"], 24)
        self.assertAlmostEqual(rows["package"]["checked_extra_s"], 2.4)
        self.assertAlmostEqual(rows["package"]["changes_pct"][0], 4)
        self.assertAlmostEqual(rows["units"]["delta_pct"], 4)
        self.assertAlmostEqual(rows["units"]["checked_delta_pct"], 24)
        self.assertEqual((rows["units"]["within"], rows["units"]["checked_within"]), (1, 0))
        self.assertEqual(rows["native-final"]["checked_edit_s"], 10.4)
        self.assertEqual(rows["compressed-final"]["included_s"], .8)
        self.assertAlmostEqual(rows["compressed-final"]["overhead_s"], .6)
        self.assertIsNone(rows["native"]["cargo_s"])
        self.assertEqual(rows["volume"]["low_pct"], rows["volume"]["high_pct"])
        self.assertNotIn("sha256", json.dumps(records))
        self.assertIn("2.50×", "\n".join(workflows.markdown(dict(commands=records))))

    def test_wait_totals_include_every_follow_up_and_only_optional_edit_checks(self):
        sample = workflow()
        phase(sample, "native", "warm")["seconds"] = 1
        phase(sample, "package", "warm")["seconds"] = 5
        phase(sample, "package", "cold")["seconds"] = 500
        records = check(sample)
        rows = {row["mode"]: row for row in records[0]["cases"]}
        self.assertEqual(rows["native"]["total_s"], 11)
        self.assertEqual(rows["package"]["edit_times"], [10.4])
        self.assertEqual(rows["package"]["warm_times"], [5])
        self.assertAlmostEqual(rows["package"]["total_s"], 15.4)
        self.assertAlmostEqual(rows["package"]["total_pct"], 40)
        self.assertAlmostEqual(rows["package"]["checked_total_s"], 17.4)
        self.assertAlmostEqual(rows["package"]["checked_total_pct"], 100 * (17.4 / 11 - 1))
        self.assertIn("15.400 s | +40.0%", "\n".join(workflows.markdown(dict(commands=records))))

    def test_legacy_changed_ranges_keep_unmeasured_peak_distinct_from_zero(self):
        records = check(workflow())
        case = next(c for c in records[0]["cases"] if c["mode"] == "compressed-final")
        self.assertIsNone(case["native_peak_bytes"])
        self.assertIsNone(case["changed_bytes"])
        self.assertIsNone(case["patch_s"])
        self.assertEqual(case["edited"]["native_bytes"], 0)
        self.assertIn("lacks scratch", "\n".join(workflows.markdown(dict(commands=records))))

    def test_scratch_is_a_peak_and_patch_is_already_in_cargo(self):
        records = check(staged())
        case = next(c for c in records[0]["cases"] if c["mode"] == "compressed-final")
        self.assertEqual((case["native_peak_bytes"], case["changed_bytes"], case["patch_s"]), (40, 7, .4))
        self.assertEqual((case["edit_s"], case["checked_edit_s"], case["cargo_s"]), (10.4, 10.4, 9))
        self.assertEqual(case["edited"]["host_bytes"], 20)
        text = "\n".join(workflows.markdown(dict(commands=records)))
        for label in ("dedup on", "incremental on", "Launcher init", "Package (built-in)",
                      "Package (Python)", "sampled peak", "0.400 s within Cargo"):
            self.assertIn(label, text)

    def test_rejects_partial_or_misplaced_patch_evidence(self):
        for name, invalid in [("cold", dict(changed_bytes=10)), ("edit", dict(native_peak_bytes=10)),
                              ("edit", dict(changed_bytes=21)), ("warm", dict(changed_bytes=0)),
                              ("restore", dict(patch_seconds=10))]:
            data = staged()
            phase(data, "compressed-final", name).update(invalid)
            with self.subTest(name=name, invalid=invalid), self.assertRaises(ValueError):
                check(data)
        data = staged()
        phase(data, "compressed-final", "edit").pop("native_peak_bytes")
        with self.assertRaises(ValueError):
            check(data)

    def test_timing_integrity_and_accounting(self):
        for mode, name, invalid in [
                ("units", "edit", dict(external_check_s=-.1)), ("volume", "edit", dict(fresh=True)),
                ("units", "init", dict(seconds=0)), ("package", "warm", dict(builtin_verified=False)),
                ("active", "cold", dict(incremental_files_bytes=99)),
                ("active", "warm", dict(incremental_files_bytes=9)),
                ("active", "edit", dict(incremental_files_bytes=0)),
                ("package", "edit", dict(incremental_files_bytes=20)),
                ("volume", "edit", dict(builtin_verified=True)), ("package", "reread", dict(binary_bytes=25)),
                ("native-final", "warm", dict(binary_bytes=42)), ("volume", "edited", dict(host_bytes=12)),
                ("units", "reread", dict(files=3)), ("native", "restore", dict(strip="none")),
                ("units", "edited", dict(inventory=dict(cache=inventory()))),
                ("volume", "reread", dict(inventory=dict(cache=dict(inventory(), sha256="9" * 64)))),
                ("compressed-final", "edit", dict(included_check_s=1.5))]:
            data = workflow()
            phase(data, mode, name).update(invalid)
            with self.subTest(mode=mode, phase=name), self.assertRaises(ValueError):
                check(data)

    def test_order_config_and_verification(self):
        for change in [lambda r: r["schedule"][1]["order"].reverse(),
                       lambda r: phase(r, "package", "edit").pop("builtin_verified"),
                       lambda r: phase(r, "active", "edit").pop("incremental_files_bytes"),
                       lambda r: phase(r, "units", "edited")["inventory"]["native"].update(logical_bytes=71),
                       lambda r: phase(r, "volume", "mount").pop("metrics"),
                       lambda r: phase(r, "volume", "edit")["helper"]["metrics"].pop("read_bytes"),
                       lambda r: phase(r, "package", "edited")["metrics"].update(errors=1),
                       lambda r: phase(r, "native-final", "last_verify").update(verification_required=True),
                       lambda r: r["trials"]["units"]["config"].update(engine_build="a" * 64),
                       lambda r: r["trials"]["volume"]["samples"].pop(),
                       lambda r: r["trials"]["volume"]["config"].update(codec="lz4"),
                       lambda r: r.update(keep_debug_info=True)]:
            data = workflow()
            change(data)
            with self.assertRaises(ValueError):
                check(data)


def receipts():
    modes = {}
    for mode in ("units", "native-final", "compressed-final"):
        rows = []
        for i, g in enumerate([1, 1, 2, 2, 3, 3, 3, 4, 4]):
            reuse = i in (1, 3, 5, 6, 8)
            row = dict(binary_bytes=g * 100, cargo_seconds=.4, launcher_seconds=.55,
                       wall_seconds=.7, status=101 if i == 3 else 0)
            if mode == "units":
                row.update(action="build", fresh=None if i == 3 else reuse, verified=False)
                if i != 3:
                    row["external_check_s"] = .15
            else:
                row.update(mode=mode, generation=g, reused=reuse, verified=True, verify_seconds=.1)
            rows.append(row)
        modes[mode] = rows
    return dict(verified=True, engine="rust", cargo="cargo 1.100.0 (abc)", records=modes)


class CargoReceiptTests(unittest.TestCase):
    def test_supported_placements(self):
        data = receipts()
        self.assertEqual(cargo_launches(data, "rust"), (27, 3))
        data["cargo"] = "cargo 1.99.1 (abc)"
        del data["records"]["units"]
        self.assertEqual(cargo_launches(data, "rust"), (18, 2))

    def test_rejects_lost_recovery_evidence(self):
        for mode, index, fields in [("units", 3, dict(status=0)), ("units", 5, dict(fresh=False)),
                                    ("compressed-final", 3, dict(generation=3)),
                                    ("native-final", 6, dict(binary_bytes=42)),
                                    ("native-final", 7, dict(verified=False))]:
            data = receipts()
            data["records"][mode][index].update(fields)
            with self.assertRaises(ValueError):
                cargo_launches(data, "rust")


if __name__ == "__main__":
    unittest.main()
