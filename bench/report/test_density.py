"""Synthetic reports only. No compiler, storage helper or corpus dependency."""

from copy import deepcopy
import json
import unittest

import density

MIB = density.MIB
SOURCE = dict(files=1550, logical_bytes=6_000_000_000, allocated_bytes=6_001_000_000, skipped={})
BUILDS = dict(blood="b" * 64, rust="a" * 64)
PROJECT = dict(revision="c" * 40, rustc="test", jobs=4, incremental=False, edits=2)


def sample():
    size = 64 * MIB
    timing = dict(mib_per_s=128, wall_seconds=0.5, cpu_seconds=0.45)
    rows = []
    for codec in (*density.APPLE, "zstd3", "zstd15"):
        for kib in (64, 128, 1024):
            blocks = size // (kib * 1024)
            rows.append(dict(algorithm=codec, block_kib=kib, logical_bytes=size, blocks=blocks,
                             compressed_blocks=blocks, raw_blocks=0, zero_blocks=0, raw_bytes=0,
                             compressed_stream_bytes=size // 4 - blocks * 32, digest_bytes=blocks * 32,
                             payload_bytes=size // 4, unique_payload_bytes=size // 4, dedup_saved_bytes=0,
                             logical_per_payload_byte=4, logical_per_unique_payload_byte=4,
                             scratch=dict(allocated_bytes=65536), encode=timing.copy(), decode=timing.copy()))
    return dict(verified=True, macos="27.3", source=deepcopy(SOURCE), zstd_version_number=10600, rows=rows,
                sample=dict(logical_bytes=size, method="stratified_midpoints", alignment_bytes=MIB, windows=64),
                model=dict(scope="payload_only_lower_bound", store_metadata_included=False,
                           digest_bytes_per_compressed_block=32, layout="concatenated_regular_file_bytes",
                           raw_fallback=True, zero_elision=True, sharing="aligned_nonzero_blocks"))


def metrics(t, memory):
    return dict(user_cpu_us=t * 800000, system_cpu_us=t * 200000, peak_rss_bytes=memory * MIB, errors=0)


def mounted(engine, codec, kib):
    cfg = dict(id="builds", codec=codec, block_bytes=kib * 1024, engine=engine, engine_build=BUILDS[engine],
               shared_blocks=True, capacity_bytes=16 * 1024 * MIB)
    view = {k: SOURCE[k] for k in ("files", "logical_bytes")}
    checkpoint = dict(view, physical_bytes=2_000_000_000, live_copies=1, seconds=1, metrics=metrics(5, 80))
    copy = dict(number=1, checkpoint=checkpoint, stream=dict(seconds=20), stream_and_checkpoint_seconds=21,
                readback=view.copy())
    return dict(verified=True, source=deepcopy(SOURCE), config=cfg, reader=cfg.copy(), churn_requested=False,
                original_allocation=dict(stat_allocated_bytes=SOURCE["allocated_bytes"], full_clone_bytes=1_001_000_000,
                                         apfs_unique_bytes=5_000_000_000, full_clone_count=1, apfs_clone_tracking=True),
                limit_mib=None, copies_requested=1, copies=[copy], native={"byte_comparison": view.copy()},
                initial_mount=dict(metrics=metrics(2, 12)), first_eject=view.copy(), final=view.copy(),
                first_remount=dict(metrics=metrics(1, 12)), remount_readback=dict(view, seconds=11),
                after_readback=dict(metrics=metrics(2, 90)))


def active():
    cfg = dict(engine="blood", engine_build=BUILDS["blood"], codec="lzmesh", block_bytes=65536,
               shared_blocks=True)
    phases = ["cold", "edit", "warm", "edit", "warm", "restore", "core-tests"] + ["unchanged"] * 3
    rows = [dict(phase=phase, seconds=2, verified=True, tests_passed=100) for phase in phases]
    rows[1]["seconds"] = 4
    rows.extend(dict(phase=key, sha256="e" * 64, files=3, logical_bytes=60) for key in ("readback", "reread"))
    rows += [dict(phase="before", metrics=metrics(1, 20)),
             dict(phase="tested", physical_bytes=3_000_000_000, metrics=metrics(5, 50))]
    return dict(PROJECT, config=cfg, verified=True, objcopy_checked=True, samples=rows, system="27.3", machine="arm64")


def report(result):
    baseline = dict(trials=3, tests=100, allocated_bytes=6_500_000_000, timings_ms=dict(cold=180000, edit=2000))
    otto = {"native": baseline}
    for key in BUILDS:
        otto[key] = dict(baseline, physical_bytes=2_000_000_000, helper=dict(cpu_ms=2000, peak_rss_bytes=50 * MIB))
    return dict(density=result, project=PROJECT.copy(), metadata=dict(macos="27.3", machine="arm64"), workloads=dict(otto=otto),
                tools={k: dict(archive_sha256=v) for k, v in BUILDS.items()})


class DensityReportTests(unittest.TestCase):
    def setUp(self):
        self.sample = sample()
        self.mounted = [mounted(e, *setting) for e in density.ENGINES for setting in density.SETTINGS]

    def test_payload_is_separate_from_disk_and_mount_counters_reset(self):
        result = density.collect(self.sample, self.mounted, [])
        self.assertEqual(len(result["rows"]), 21)
        self.assertEqual(len(result["mounted"]), 7)
        self.assertEqual(result["rows"][0]["encode_cpu_ms"], 450)
        self.assertEqual(result["mounted"][0]["payload"], 4)
        self.assertEqual(result["mounted"][0]["blood"],
                         dict(physical_bytes=2_000_000_000, ratio=3, original_ratio=2.5, read_s=11, write_s=21,
                              cpu_s=4, peak_bytes=90 * MIB))
        text = "\n".join(density.markdown(report(result)))
        self.assertIn("Zstd 15 · 1 MiB", text)
        self.assertIn("2.00 GB (3.00×)", text)
        self.assertIn("2.50× against native APFS", text)
        self.assertNotIn("Edit vs APFS", text)

    def test_incomplete_grid_or_incompatible_input_fails(self):
        for count in (0, 2):
            bad = deepcopy(self.mounted)
            bad[1]["original_allocation"]["full_clone_count"] = count
            with self.assertRaises(ValueError):
                density.collect(self.sample, bad, [])
        for key, value in (("verified", False), ("churn_requested", True), ("limit_mib", 1),
                           ("reader", self.mounted[-1]["config"]), ("source", dict(SOURCE, files=1551)),
                           ("remount_readback", dict(SOURCE, files=0))):
            bad = deepcopy(self.mounted)
            bad[0][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                density.collect(self.sample, bad, [])
        bad = deepcopy(self.mounted)
        bad[1]["after_readback"]["metrics"]["errors"] = 1
        for runs in (bad, self.mounted[1:], self.mounted + self.mounted[:1]):
            with self.assertRaises(ValueError):
                density.collect(self.sample, runs, [])

    def test_invalid_sample_accounting_fails(self):
        for key, value in (("payload_bytes", 10), ("blocks", 1), ("digest_bytes", 0),
                           ("logical_per_payload_byte", 20), ("logical_bytes", 248)):
            bad = deepcopy(self.sample)
            bad["rows"][0][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                density.collect(bad, self.mounted, [])
        self.sample["rows"].pop()
        with self.assertRaises(ValueError):
            density.collect(self.sample, self.mounted, [])

    def test_comparable_actual_builds_appear_alongside_matching_defaults(self):
        result = density.collect(self.sample, self.mounted, [active()])
        self.assertEqual(result["active"][0]["edit_ms"], 3000)
        self.assertNotIn("e" * 64, json.dumps(result))
        data = report(result)
        text = "\n".join(density.markdown(data))
        self.assertIn("Blood · LZBITMAP · 64 KiB", text)
        self.assertIn("Blood · LZMESH · 64 KiB", text)
        self.assertIn("+50.0%", text)
        self.assertIn("2.10 s per edit", text)
        self.assertNotIn("Rust · LZBITMAP · 64 KiB", text)

    def test_rejects_different_engine_project_or_readback(self):
        data = report(density.collect(self.sample, self.mounted, [active()]))
        for path, key in (("tools", "rust"), ("project", "revision"), ("metadata", "macos"), ("metadata", "machine")):
            bad = deepcopy(data)
            bad[path][key] = dict(archive_sha256="other") if path == "tools" else "other"
            with self.assertRaises(ValueError):
                density.validate(bad)
        trial = active()
        next(m for m in trial["samples"] if m["phase"] == "reread")["sha256"] = "changed"
        with self.assertRaises(ValueError):
            density.collect(self.sample, self.mounted, [trial])


if __name__ == "__main__":
    unittest.main()
