"""Validate synthetic workload panels without reading private measurements."""
from itertools import permutations
import json
import unittest
from unittest.mock import patch

import panels
import workload_panels as w


ARCHIVES = {"rust": "a" * 64, "blood": "b" * 64}
CONFIG = dict(codec="lzbitmap", block_bytes=16384, shared_blocks=False)


def metrics(n):
    return dict(errors=0, user_cpu_us=n, system_cpu_us=n, written_bytes=n * 10, peak_rss_bytes=12345)


def fake_media():
    logical = 18 * w.MIB
    allocation = 20_000_000

    def backing(size, online=False):
        return dict(physical_bytes=size, used_bytes=logical if online else None,
                    metrics=metrics(7) if online else None, saved_bytes=allocation - size,
                    saved_percent=100 * (1 - size / allocation), native_per_physical_byte=allocation / size,
                    logical_per_physical_byte=logical / size)

    def readback():
        return dict(allocated_bytes=allocation, logical_bytes=logical, files=1, seconds=.5, mib_per_s=36)

    def trial(size):
        return dict(verified=True, empty_physical_bytes=1000, stream=dict(seconds=.25, mib_per_s=72),
                    checkpoint=backing(size, True), offline_verify=backing(size),
                    final_verify=backing(size + 1_000_000), readback=readback(), remount_readback=readback())

    cases = {}
    for i, name in enumerate(w.MEDIA):
        cases[name] = dict(native=dict(readback(), stream=dict(seconds=.125, mib_per_s=144),
                                      manifest_sha256="c" * 64),
                           order=["rust", "blood"] if i % 2 else ["blood", "rust"],
                           rust=trial(10_000_000), blood=trial(25_000_000))
    return dict(verified=True, seed=1729, schema=1, synthetic=True, quick=False, video_encoder="libx264",
                engine_builds=ARCHIVES.copy(), geometry=dict(CONFIG, id="development", capacity_bytes=w.CAPACITY),
                workloads=cases)


def fake_churn():
    def trial(name, side):
        if name == "development":
            checks = dict(source_files=1024, atomic_saves=103, patches=103, random_reads=2048)
        elif name == "logs":
            checks = dict(rotations=4, lines=30720, flushes=60)
        else:
            checks = dict(journal_mode=name, rows=8192, updates=1024, insert_transactions=32,
                          random_reads=1024, integrity="ok", isolated_reader=True, blocked_second_writer=True,
                          wal_before_checkpoint_bytes=1_500_000 if name == "wal" else 0)
        ms = {"native": 20, "rust": 21, "blood": 40}[side]
        times = dict.fromkeys(w.PHASES[name], ms)
        times["total"] = sum(times.values())
        t = dict(verified=True, logical_bytes=1_000_000, file_blocks_bytes=2_000_000, checks=checks,
                 timings_ms=times, files=dict(development=1024, logs=5).get(name, 1))
        if side != "native":
            t.update(CONFIG)
            host = 1_000_000 if side == "rust" else 3_000_000
            points = [dict(physical_bytes=size, used_bytes=1_000_000, checkpoint_ms=1, metrics=metrics(i))
                      for i, size in enumerate((100_000, host))]
            t.update(engine_build=ARCHIVES[side], before_bytes=100_000, after_bytes=host,
                     backend_delta_bytes=host - 100_000, checkpoints=points, metrics=dict(metrics(1), cpu_ms=.002),
                     create_ms=1, mount_ms=2, eject_ms=3, verify_ms=4)
        return t

    cases = {}
    for name in w.TASKS:
        rows = [dict(order=list(order), **{s: trial(name, s) for s in order}) for order in permutations(w.SIDES)]
        summary = {}
        for side in w.SIDES:
            record = rows[0][side]
            item = dict(logical_bytes=1_000_000, allocated_bytes=2_000_000, timings_ms=record["timings_ms"].copy())
            if side != "native":
                item.update(physical_bytes=record["after_bytes"], used_bytes=1_000_000,
                            apfs_ratio=2_000_000 / record["after_bytes"], helper=metrics(1),
                            paired_overhead_pct=dict.fromkeys(item["timings_ms"], 5 if side == "rust" else 100))
            summary[side] = item
        cases[name] = dict(samples=rows, summary=summary)
    return dict(schema=1, verified=True, seed=1729, rounds=6, edits=8, workloads=cases)


class WorkloadPanelTests(unittest.TestCase):
    def render(self, panel, sample):
        with patch.object(w, "read", return_value=sample) as read:
            tables = panel(None, ARCHIVES)
            read.assert_called_once_with(None, "media" if panel is w.media else "release-data")
        for table in tables:
            self.assertNotRegex(table["note"] + table["title"], r"[:;]")
            self.assertTrue(all(len(row) == len(table["columns"]) for row in table["rows"]))
        self.assertNotIn("a" * 64, json.dumps(tables))
        self.assertNotIn("c" * 64, json.dumps(tables))
        return tables

    def test_media_whole_store_and_timing(self):
        space, timing = self.render(w.media, fake_media())
        self.assertEqual(len(space["rows"]), 10)
        self.assertEqual(space["rows"][0][2:], ["20.00", "10.00", "2.00×", "+50.0%", "11.00"])
        self.assertEqual(space["rows"][1][4:6], ["0.80×", "-25.0%"])
        self.assertEqual(timing["rows"][0][1:], ["125.00", "250.00", "250.00", "500.00", "500.00"])

    def test_large_sparse_regions_compare_the_same_bytes(self):
        samples = {}
        for name, archive in ARCHIVES.items():
            stages = [dict(physical_bytes=1048576, check=dict(windows_sha256=k*64, compared_bytes=2883584))
                      for k in "abc"]
            samples[name] = dict(large=dict(engine=name, engine_build=archive, verified=True,
                starts=[0, 2147418112, 4294901760, 8589869056, 34359672832, 69999934464, 137438887936, 179999868928],
                file_bytes=180000000000, window_bytes=131072, snapshots=stages, compared_bytes=17301504))
        result = panels.sparse_cases(samples, ARCHIVES)
        self.assertEqual(result["rows"][0], ["Rust", "180", "8", "128", "3", "16.5"])
        for change in (lambda r: r.update(compared_bytes=180000000000),
                       lambda r: r["starts"].pop(),
                       lambda r: r["snapshots"][1]["check"].update(windows_sha256="e"*64)):
            trial = json.loads(json.dumps(samples))
            change(trial["rust"]["large"])
            with self.subTest(change=change), self.assertRaises(ValueError):
                panels.sparse_cases(trial, ARCHIVES)

    def test_churn_matched_rounds_and_cleanup_limits(self):
        space, timing, costs = self.render(w.churn, fake_churn())
        self.assertEqual(space["rows"][0][4:], ["0.10", "1.00", "2.00×", "1.00"])
        self.assertEqual(timing["rows"][0][4:], ["+5.0%", "6/6", "3.0", "7.0"])
        self.assertEqual(timing["rows"][1][5], "0/6")
        self.assertIn("before cleanup", space["note"])
        self.assertIn("APFS 1.50 MB", costs["note"])

    def test_refuse_invalid_inputs(self):
        cases = [
            (w.media, fake_media, "quick", True),
            (w.media, fake_media, "workloads.png.order", ["blood", "rust"]),
            (w.media, fake_media, "workloads.jpeg.rust.checkpoint.saved_bytes", 0),
            (w.media, fake_media, "workloads.rgb.blood.remount_readback.logical_bytes", 42),
            (w.media, fake_media, "workloads.h264.native.stream.seconds", float("nan")),
            (w.media, fake_media, "engine_builds.rust", ARCHIVES["blood"]),
            (w.churn, fake_churn, "workloads.wal.samples.0.native.checks.isolated_reader", False),
            (w.churn, fake_churn, "workloads.wal.samples.0.blood.checkpoints.0.metrics.errors", 1),
            (w.churn, fake_churn, "workloads.logs.samples.1.order", list(w.SIDES)),
            (w.churn, fake_churn, "workloads.logs.samples.0.blood.engine_build", ARCHIVES["rust"]),
            (w.churn, fake_churn, "workloads.logs.samples.0.rust.verified", False),
            (w.churn, fake_churn, "workloads.delete.summary.blood.paired_overhead_pct.total", 0),
            (w.churn, fake_churn, "workloads.development.summary.rust.physical_bytes", 1),
        ]
        for panel, factory, path, value in cases:
            sample = factory()
            target = sample
            *parents, leaf = path.split(".")
            for key in parents:
                target = target[int(key) if key.isdecimal() else key]
            target[leaf] = value
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.render(panel, sample)


if __name__ == "__main__":
    unittest.main()
