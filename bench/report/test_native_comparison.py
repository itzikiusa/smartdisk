"""Offline receipts for the independent native APFS experiments."""
import json
import unittest

import native_comparison as report

MB = 10**6
MIB = 2**20


def inventory(mb, compressed=0):
    return dict(files=200, logical_bytes=200 * MB, apfs_clone_tracking=True, full_clone_count=1,
                full_clone_bytes=8 * MB, apfs_unique_bytes=mb * MB, stat_allocated_bytes=(mb + 8) * MB,
                compressed_files=compressed, compressed_logical_bytes=compressed * MB,
                compressed_allocated_bytes=compressed * MB // 2)


def pack(mb, copied, files=200, logical=200):
    return dict(verified=True, source_bytes=mb * MB, packed_bytes=copied * MB, files=files,
                logical_bytes=logical * MB, compressed_files=42, compressed_logical_bytes=42 * MB,
                cloned_files=files - 42, wall_ms=31000, copy_wall_ms=26000, verify_wall_ms=5000,
                user_ms=4000, system_ms=3500, child_peak_rss_bytes=18 * MIB)


def cargo(consecutive=False):
    sides = ["native", "packed"]
    schedule = [dict(phase="cold", tag=None, order=sides)]
    for order in (sides[::-1], sides, sides[::-1]):
        schedule.append(dict(phase="unchanged", tag=None, order=order))
    for group in ([["native"], ["packed"]] if consecutive else [sides]):
        for i in range(3):
            order = group if consecutive or i % 2 == 0 else group[::-1]
            for phase in ("edit", "warm"):
                schedule.append(dict(phase=phase, tag=f"edit-{i}", order=order))
    schedule.append(dict(phase="restore", tag=None, order=sides[::-1]))

    def sample(phase, seconds, tag=None):
        hit = phase in ("unchanged", "warm")
        return dict(phase=phase, tag=tag, seconds=seconds, user_seconds=seconds, system_seconds=seconds / 2,
                    peak_rss_bytes=int(seconds * 10 * MIB), verified=True, fresh=hit, binary_bytes=10 * MB,
                    strip=None if hit else "debuginfo", artifacts=700, fresh_artifacts=700 if hit else 0,
                    artifacts_matched=phase != "cold")

    def trial(packed):
        samples = [sample("cold", 90)] + [sample("unchanged", n) for n in (1, 0.5, 0.4)]
        for i, seconds in enumerate((2, 10, 3) if packed else (1, 10, 4)):
            samples.extend([sample("edit", seconds, f"edit-{i}"), sample("warm", 0.5, f"edit-{i}")])
        samples.append(sample("restore", 6))
        storage = dict(cold=inventory(110), ready=inventory(50, 42) if packed else inventory(110),
                       edited=inventory(75, 37) if packed else inventory(120),
                       restored=inventory(80, 30) if packed else inventory(120))
        return dict(verified=True, samples=samples, storage=storage,
                    summary=dict(cold_s=90, first_unchanged_s=1, edit_s=3 if packed else 4, warm_s=0.5,
                                 cpu_s=4.5 if packed else 6, peak_rss_bytes=100 * MIB))

    return dict(schema=1, verified=True, revision="c" * 40, system="26.2", machine="arm64",
                rustc="rustc 1.94.0", jobs=4, edits=3, incremental=consecutive, keep_debug_info=False,
                edit_mode="varied", edit_order="consecutive" if consecutive else "interleaved",
                schedule=schedule, exchange_verified=True, signatures_checked=True, pack=pack(90, 30, 180, 190),
                trials=dict(native=trial(False), packed=trial(True)),
                comparison=dict(delta_s=0, delta_pct=0, within_5pct=2, ratio=1.5))


def go():
    def sample(ms, cold=False):
        return dict(wall_ms=ms, user_ms=ms * 2, system_ms=ms / 4, child_peak_rss_bytes=ms * MIB,
                    compiles=610 if cold else 0)

    def change(flags=0, updates=0, added=0):
        return dict(verified=True, mtime_changes=0, compressed_flag_changes=flags,
                    index_timestamp_updates=updates, added_trace_indexes=added)

    def trial(side, index):
        packed = side == "packed"
        source_mb, copied_mb = [(100, 50), (130, 100)][index]
        warm_ms = ((30, 80) if packed else (10, 100))[index]
        source = dict(inventory(source_mb), sha256="a" * 64, seconds=1)
        before = dict(inventory(copied_mb, 42), sha256="a" * 64, seconds=1) if packed else dict(source)
        after = dict(before, sha256="b" * 64, files=201, logical_bytes=200 * MB + 175)
        final = dict(after, sha256="d" * 64)
        return dict(verified=True, side=side, version="go1.26.0", cold=sample(2000, True),
                    warm=[sample(t) for t in (warm_ms + 5, warm_ms, 5)], reopened=sample(12),
                    probes=[dict(verified=True, go=sample(50), gofmt=sample(3)) for _ in range(2)],
                    source=source, before=before, after=after, final=final, copy_equal=True,
                    pack=pack(source_mb, copied_mb) if packed else None,
                    changes=dict(copy=change(flags=42 if packed else 0),
                                 warm=change(added=1), reopened=change(updates=1)))

    return dict(schema=1, verified=True, os="26.2", machine="arm64", jobs=4,
                packages=["std", "cmd/go", "cmd/gofmt", "cmd/compile", "cmd/link"],
                trials=[[trial("native", 0), trial("packed", 0)], [trial("packed", 1), trial("native", 1)]])


class NativeComparisonTests(unittest.TestCase):
    def test_cargo_pairing_and_copy_scope(self):
        result = report.collect([cargo(), cargo(consecutive=True)], go())
        self.assertEqual([r["edit_order"] for r in result["cargo"]], ["interleaved", "consecutive"])
        for case in result["cargo"]:
            edit = case["times"]["edit"]
            # Ratio of the two median times is -25%. The matched median is 0%.
            self.assertEqual((edit["pairs"], edit["within_5pct"], edit["delta_pct"]), (3, 2, 0))
            self.assertEqual(edit["packed"], dict(cpu_ms=4500, wall_ms=3000, peak_rss_bytes=100 * MIB))
            self.assertEqual(case["times"]["cold"]["packed"]["wall_ms"], 90000)
            self.assertEqual(case["times"]["first"]["packed"]["wall_ms"], 1000)
            session = case["times"]["session"]
            self.assertEqual((session["pairs"], session["within_5pct"], session["delta_pct"]), (1, 1, 0))
            for side in ("native", "packed"):
                self.assertEqual(session[side], dict(wall_ms=16500, cpu_ms=24750, peak_rss_bytes=100 * MIB))
            self.assertEqual(case["pack"]["wall_ms"], 31000)
            self.assertEqual(case["pack"]["cpu_ms"], 7500)
            # The copied directory alone is 3x. Include the actual live target at each stage.
            self.assertEqual(case["storage"]["ready"]["ratio"], 2.2)
            self.assertEqual(case["storage"]["restored"]["ratio"], 1.5)
            self.assertEqual(case["storage"]["restored"]["saved_bytes"], 40 * MB)

    def test_go_rounds_and_per_command_memory(self):
        case = report.collect([cargo()], go())["go"]
        warm = case["times"]["warm"]
        self.assertEqual((warm["pairs"], warm["within_5pct"]), (2, 1))
        self.assertAlmostEqual(warm["delta_pct"], 90)
        self.assertEqual(warm["native"]["wall_ms"], 55)
        self.assertEqual(warm["packed"]["peak_rss_bytes"], 85 * MIB)
        self.assertEqual(case["times"]["first"]["packed"]["wall_ms"], 60)
        self.assertAlmostEqual(case["storage"]["final"]["ratio"], 1.65)
        self.assertEqual(case["storage"]["final"]["saved_bytes"], 40 * MB)

    def test_copy_and_build_caveats_and_sanitization(self):
        trial = cargo()
        trial["scratch"] = "/private/example"
        result = report.collect([trial], go())
        text = "\n".join(report.markdown(result))
        for phrase in ("ditto(1)", "disposable test caches", "preserved source", "no automatic compression",
                       "target directory and executable", "After edits", "After readback", "Peak RSS"):
            self.assertIn(phrase, text)
        self.assertNotIn("/private/", json.dumps(result) + text)
        self.assertNotIn("a" * 64, json.dumps(result))

    def test_invalid_cargo_receipts(self):
        for index, mutate in enumerate((
                lambda r, t: r.update(signatures_checked=False),
                lambda r, t: r.update(exchange_verified=False),
                lambda r, t: r.update(jobs=True),
                lambda r, t: r.update(edit_order="consecutive"),
                lambda r, t: r["schedule"][4]["order"].reverse(),
                lambda r, t: t["samples"][1].update(artifacts_matched=False),
                lambda r, t: t["samples"][1].update(fresh_artifacts=699),
                lambda r, t: t["samples"][2].update(binary_bytes=1),
                lambda r, t: t["samples"][3].update(verified=False),
                lambda r, t: t["samples"][4].update(strip="none"),
                lambda r, t: t["samples"][4].update(seconds=float("nan")),
                lambda r, t: t["samples"][5].update(tag="edit-1"),
                lambda r, t: t["samples"][-1].update(peak_rss_bytes=0),
                lambda r, t: t["summary"].update(edit_s=2),
                lambda r, t: t["summary"].update(peak_rss_bytes=100 * MIB + 1),
                lambda r, t: r["comparison"].update(delta_pct=-25),
                lambda r, t: r["comparison"].update(within_5pct=2.0),
                lambda r, t: r["comparison"].update(ratio=3),
                lambda r, t: t["storage"]["ready"].update(files=201),
                lambda r, t: t["storage"]["edited"].update(apfs_clone_tracking=False),
                lambda r, t: t["storage"]["restored"].update(stat_allocated_bytes=80 * MB),
                lambda r, t: t["storage"].pop("restored"),
                lambda r, t: r["pack"].update(verified=False),
                lambda r, t: r["pack"].update(copy_wall_ms=31000),
                lambda r, t: r["pack"].update(compressed_files=41),
                lambda r, t: r["pack"].update(logical_bytes=200 * MB),
                lambda r, t: r["pack"].update(packed_bytes=55 * MB),
                lambda r, t: r["pack"].update(cloned_files=-1))):
            with self.subTest(index=index), self.assertRaises(ValueError):
                row = cargo()
                mutate(row, row["trials"]["packed"])
                report.collect([row], go())

    def test_invalid_go_receipts(self):
        for index, mutate in enumerate((
                lambda r, t: r["trials"].pop(),
                lambda r, t: r["trials"][1].reverse(),
                lambda r, t: r["packages"].pop(),
                lambda r, t: t.update(version="go1.26.1"),
                lambda r, t: t.update(copy_equal=False),
                lambda r, t: t["cold"].update(compiles=0),
                lambda r, t: t["warm"].pop(),
                lambda r, t: t["warm"][1].update(compiles=1),
                lambda r, t: t["reopened"].update(user_ms=float("inf")),
                lambda r, t: t["probes"][0]["go"].update(compiles=1),
                lambda r, t: t["probes"][1].update(verified=False),
                lambda r, t: t["before"].update(sha256="e" * 64),
                lambda r, t: t["changes"]["copy"].update(compressed_flag_changes=0),
                lambda r, t: t["changes"]["copy"].update(compressed_flag_changes=43),
                lambda r, t: t["changes"]["warm"].update(verified=False),
                lambda r, t: t["changes"]["reopened"].update(index_timestamp_updates=0),
                lambda r, t: t["after"].update(logical_bytes=200 * MB + 174),
                lambda r, t: t["final"].update(sha256="b" * 64),
                lambda r, t: t["pack"].update(source_bytes=99 * MB),
                lambda r, t: t["pack"].update(cloned_files=159),
                lambda r, t: t["pack"].update(packed_bytes=49 * MB),
                lambda r, t: t["pack"].update(system_ms=-1))):
            with self.subTest(index=index), self.assertRaises(ValueError):
                row = go()
                mutate(row, row["trials"][0][1])
                report.collect([cargo()], row)


if __name__ == "__main__":
    unittest.main()
