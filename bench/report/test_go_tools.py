"""Synthetic evidence for the installed Go toolchain comparison."""
import unittest

import go_tools


ARCHIVES = {"rust": "a" * 64, "blood": "b" * 64}


def fixture():
    def example(side):
        native = side == "native"
        def command(ms, first=False):
            return dict(wall_ms=ms, user_ms=ms * 2, system_ms=ms / 2, compiles=611 if first else 0)

        def point(n):
            if native:
                return None
            return dict(physical_bytes=8500, metrics=dict(errors=0, reads=n, writes=n, written_bytes=n * 5000,
                        user_cpu_us=500*n, system_cpu_us=500*n, peak_rss_bytes=2048*n))

        files = dict(files=610, logical_bytes=16000, sha256="c" * 64, stat_allocated_bytes=18000,
                     apfs_unique_bytes=17000, full_clone_bytes=1000, full_clone_count=1, apfs_clone_tracking=True)
        return dict(side=side, version="go1.27.3", verified=True,
                    cold=command(100 if native else 105, True), warm=[command(n) for n in (2, 10, 3)],
                    reopened=command(4 if native else 7), before=files, after=dict(files),
                    config=None if native else dict(id="go", engine=side, engine_build=ARCHIVES[side],
                        shared_blocks=True, block_bytes=65536, codec="lzbitmap", capacity_bytes=2**31),
                    initial=point(1), filled=point(3), retained=point(5), verifications=[] if native else [
                        dict(stage=stage, physical_bytes=8500, verify_ms=2,
                             sharing=dict(slots=15, objects=12, stored_bytes=1000, unshared_bytes=1200))
                        for stage in ("build", "reuse")])
    return dict(schema=1, verified=True, jobs=4, packages=["std", "cmd/go", "cmd/gofmt", "cmd/compile", "cmd/link"],
                trials=[[example(go_tools.SIDES[(i+j) % 3]) for j in range(3)] for i in range(3)])


class GoToolsTests(unittest.TestCase):
    def test_whole_store_cpu_and_cold_vs_warm(self):
        record = fixture()
        result = go_tools.collect(record, ARCHIVES)
        row = result["cases"]["rust"]
        self.assertEqual((row["host"], row["ratio"], row["helper_cpu"]), (8500, 2, 2))
        self.assertEqual((row["warm"], row["cold_within"], row["reopened_within"]), (3, 3, 0))
        self.assertAlmostEqual(row["cold_pct"], 5)
        self.assertIn("go1.27.3", "\n".join(go_tools.markdown(result)))

    def test_incomplete_or_mixed_measurements(self):
        for change in (lambda r: r["cold"].update(compiles=0),
                       lambda r: r["warm"][0].update(compiles=1),
                       lambda r: r["warm"].pop(),
                       lambda r: r["reopened"].update(compiles=1),
                       lambda r: r.update(version="go1.27.4"),
                       lambda r: r["config"].update(engine_build=ARCHIVES["blood"]),
                       lambda r: r["config"].update(shared_blocks=False),
                       lambda r: r["retained"]["metrics"].update(errors=1),
                       lambda r: r["retained"]["metrics"].update(writes=0),
                       lambda r: r["after"].update(sha256="f" * 64),
                       lambda r: r["before"].update(apfs_unique_bytes=18000),
                       lambda r: r["verifications"].pop()):
            record = fixture()
            change(record["trials"][0][1])
            with self.assertRaises(ValueError):
                go_tools.collect(record, ARCHIVES)

    def test_balanced_orders_required(self):
        record = fixture()
        record["trials"][1].reverse()
        with self.assertRaises(ValueError):
            go_tools.collect(record, ARCHIVES)
        with self.assertRaises(ValueError):
            go_tools.collect(fixture() | {"trials": []}, ARCHIVES)

    def test_profiles_check_the_navigation_labels_and_the_measured_policy(self):
        host = dict(macos="27.3", machine="arm64")
        baseline = dict(fixture(), os=host["macos"], machine=host["machine"])
        policy = dict(codec="lzmesh", block_bytes=131072, shared_blocks=False)
        variant = dict(fixture(), os=host["macos"], machine=host["machine"], policy=policy)
        for group in variant["trials"]:
            for item in group:
                if item["config"]:
                    item["config"].update(policy)
                    for v in item["verifications"]:
                        v["sharing"].update(objects=15, unshared_bytes=1000)
        results = go_tools.profiles([baseline, variant], host, ARCHIVES)
        self.assertEqual(results["cases"]["blood"]["repeated_blocks"], 3)
        self.assertEqual(results["alternatives"][0]["cases"]["rust"]["saved_payload"], 0)
        self.assertIn("LZMesh 128 KiB · sharing off", "\n".join(go_tools.markdown(results)))
        for records in ([], [variant], [baseline, baseline], [baseline, dict(variant, machine="other")],
                        [baseline, dict(variant, jobs=2)], [baseline, dict(variant, policy=go_tools.DEFAULT)]):
            with self.assertRaises(ValueError):
                go_tools.profiles(records, host, ARCHIVES)
        for altered in (dict(objects=14, unshared_bytes=1200), dict(stored_bytes=0), dict(slots=14)):
            stats = variant["trials"][0][1]["verifications"][0]["sharing"]
            original = stats.copy()
            stats.update(altered)
            with self.assertRaises(ValueError):
                go_tools.profiles([baseline, variant], host, ARCHIVES)
            stats.update(original)
