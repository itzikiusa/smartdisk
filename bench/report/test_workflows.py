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
    names = list(workflows.NAMES)
    design = [("cold", None, 0), *[("unchanged", None, i) for i in range(1, 4)],
              ("edit", "edit-0", 0), ("warm", "edit-0", 0), ("restore", None, 1)]
    schedule = [dict(phase=phase, tag=tag, order=names if phase == "cold"
                     else [names[(i + d) % len(names)] for d in (0, 1, -1, 2, -2)]) for phase, tag, i in design]
    trials = {}
    for name in names:
        mounted = name != "native"
        wrapped = name not in ("native", "volume")
        dual = name in ("units", "native-final")
        samples = []
        trials[name] = dict(config=CONFIG.copy() if mounted else None, samples=samples)
        if mounted:
            samples.extend([dict(phase=p) for p in ("create", "mount")])
        if wrapped:
            samples.append(dict(phase="init"))

        def roots():
            return dict(cache=inventory(), native=inventory(20)) if dual else dict(cache=inventory())

        for phase, tag, _ in design + [("unchanged", None, -1)]:
            fresh = phase in ("unchanged", "warm")
            entry = dict(phase=phase, tag=tag, fresh=fresh, verified=True, seconds=10.4 if mounted else 10,
                         strip=None if fresh else "debuginfo", binary_bytes=20, user_seconds=8, system_seconds=1)
            if phase == "edit" and mounted:
                entry["helper"] = dict(checkpoint_seconds=.2, physical_bytes=20, parts_ns=None,
                                       metrics=dict(errors=0, peak_rss_bytes=20, written_bytes=3000,
                                                    cpu_ms=3, user_cpu_us=2000, system_cpu_us=1000))
            if wrapped:
                entry.update(cargo_seconds=9, launcher_seconds=10)
                if name == "units":
                    entry.update(external_check_s=2)
                else:
                    entry.update(included_check_s=.8)
            samples.append(entry)
            if phase in ("cold", "restore"):
                samples.append(dict(phase="built" if phase == "cold" else "edited", inventory=roots(),
                                    physical_bytes=20, host_bytes=40 if dual else (20 if mounted else 100)))
            if phase == "restore":
                samples.append(dict(phase="readback", inventory=roots()))
                if mounted:
                    samples.extend(dict(phase=p) for p in ("eject", "verify", "remount"))
                samples.append(dict(phase="reread", files=6 if dual else 3, inventory=roots(), verified=True))
        samples[-1]["reopened"] = True
        if mounted:
            samples.extend(dict(phase=p) for p in ("last_eject", "last_verify"))
    return dict(PROJECT, rustc="rustc 1.100.0 (abc)", edit_mode="varied", trials=trials, schedule=schedule,
                verified=True, schema=1, edits=1, keep_debug_info=False)


def check(data):
    return workflows.collect([data], PROJECT, {"blood": BUILD})


def phase(data, name, key):
    return next(s for s in data["trials"][name]["samples"] if s["phase"] == key)


class FullCommandTests(unittest.TestCase):
    def test_trial_counts_both_roots_and_automatic_checks_once(self):
        records = check(workflow())
        rows = {row["mode"]: row for row in records[0]["cases"]}
        self.assertEqual(rows["volume"]["ratio"], 5)
        self.assertEqual(rows["units"]["ratio"], 2.5)
        self.assertAlmostEqual(rows["units"]["delta_pct"], 4)
        self.assertAlmostEqual(rows["units"]["checked_delta_pct"], 24)
        self.assertEqual((rows["units"]["within"], rows["units"]["checked_within"]), (1, 0))
        self.assertEqual(rows["native-final"]["checked_edit_s"], 10.4)
        self.assertEqual(rows["compressed-final"]["included_s"], .8)
        self.assertAlmostEqual(rows["compressed-final"]["overhead_s"], .6)
        self.assertEqual(rows["native"]["cargo_s"], None)
        self.assertEqual(rows["volume"]["low_pct"], rows["volume"]["high_pct"])
        self.assertNotIn("sha256", json.dumps(records))
        self.assertIn("2.50×", "\n".join(workflows.markdown(dict(commands=records))))

    def test_timing_integrity_and_accounting(self):
        for mode, name, invalid in [
                ("units", "edit", dict(external_check_s=-.1)), ("volume", "edit", dict(fresh=True)),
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
