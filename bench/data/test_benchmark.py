"""Run with python3 -B bench/data/test_benchmark.py from the repo root."""
import json
import plistlib
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import benchmark
import test_mounted
from workloads import VerificationError


class DataBenchmarkTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="smartdisk bench #")
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.sentinel = self.directory / "keep.sqlite"
        self.sentinel.write_bytes(b"outside the fixture")

    def run_probe(self, *extra, rounds=1):
        command = [sys.executable, "-B", str(Path(__file__).with_name("benchmark.py")),
                   "--baseline", str(self.directory), "--candidate", str(self.directory),
                   "--quick", "--rounds", str(rounds), *extra]
        return subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def assert_scratch_clean(self):
        self.assertEqual(list(self.directory.iterdir()), [self.sentinel])
        self.assertEqual(self.sentinel.read_bytes(), b"outside the fixture")

    def test_all_workloads_and_pair_order(self):
        completed = self.run_probe(rounds=2)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        result = json.loads(completed.stdout)
        self.assertTrue(result["verified"])
        self.assertTrue(result["environment"]["same_device"])
        self.assertEqual(set(result["workloads"]), set(benchmark.WORKLOADS))
        for workload, data in result["workloads"].items():
            self.assertEqual(data["summary"]["verified_pairs"], 2)
            self.assertEqual([s["order"] for s in data["samples"]],
                             [["baseline", "candidate"], ["candidate", "baseline"]])
            for sample in data["samples"]:
                for side in ("baseline", "candidate"):
                    run = sample[side]
                    self.assertGreater(run["timings_ms"]["total"], 0)
                    self.assertGreater(run["logical_bytes"], 0)
                    if workload in ("wal", "delete"):
                        self.assertTrue(run["checks"]["isolated_reader"])
                        self.assertTrue(run["checks"]["blocked_second_writer"])
                        self.assertEqual(run["checks"]["integrity"], "ok")
                        self.assertEqual(run["checks"]["journal_mode"], workload)
        self.assert_scratch_clean()

    def test_usage_delta_and_quoted_paths(self):
        script = ("import pathlib, sys, json; directory=pathlib.Path(sys.argv[1]); "
                  "print(json.dumps(dict(physical_bytes=100 + 42 * len(list(directory.iterdir())))))")
        command = shlex.join([sys.executable, "-c", script, "{path}"])
        completed = self.run_probe("--workloads", "logs", "--usage-command", command)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        item = json.loads(completed.stdout)["workloads"]["logs"]
        sample = item["samples"][0]
        self.assertNotIn("before_bytes", sample["baseline"])
        self.assertEqual(sample["candidate"]["backend_delta_bytes"], 84)
        self.assertEqual(item["summary"]["candidate"]["backend_delta_bytes"], 84)
        for field in ("median_logical_to_backend", "median_baseline_blocks_to_backend", "fresh_image"):
            self.assertNotIn(field, item["summary"])
        self.assert_scratch_clean()

    def test_fresh_image_includes_initial_space_and_only_uses_first_pair(self):
        # The candidate first uses 4 KiB of preallocated space, then adds
        # one block. A later pair reuses those blocks and adds many more.
        base = dict(verified=True, logical_bytes=16384, file_blocks_bytes=20480, timings_ms=dict(total=5))
        first = dict(baseline=base, candidate=dict(base, before_bytes=4096, after_bytes=8192,
                                                  backend_delta_bytes=4096))
        later = dict(baseline=base, candidate=dict(base, before_bytes=8192, after_bytes=40960,
                                                  backend_delta_bytes=32768))
        summary = benchmark.summarize([first, later], fresh_image=True)
        self.assertEqual(summary["fresh_image"]["backend_end_bytes"], 8192)
        self.assertEqual(summary["fresh_image"]["logical_per_backend_byte"], 2)
        self.assertEqual(summary["fresh_image"]["apfs_allocated_per_backend_byte"], 2.5)
        failed = dict(baseline=base, candidate=dict(verified=False))
        for pairs in ([failed, first], [first, failed]):
            self.assertNotIn("fresh_image", benchmark.summarize(pairs, fresh_image=True))

    def test_fresh_image_requires_single_workload_and_a_counter(self):
        counter = shlex.join([sys.executable, "-c", "print(0)"])
        for args in (("--workloads", "logs"), ("--usage-command", counter)):
            self.assertEqual(self.run_probe("--fresh-image", *args).returncode, 2)
        completed = self.run_probe("--fresh-image", "--workloads", "logs", "--usage-command", counter)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        report = json.loads(completed.stdout)
        self.assertTrue(report["fresh_image"])
        self.assertNotIn("fresh_image", report["workloads"]["logs"]["summary"])
        self.assert_scratch_clean()

    def test_unchanged_backend_does_not_imply_infinite_savings(self):
        command = shlex.join([sys.executable, "-c", "import sys; print(7 if len(sys.argv) == 1 else -1)"])
        completed = self.run_probe("--workloads", "logs", "--usage-command", command)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        report = json.loads(completed.stdout)
        summary = report["workloads"]["logs"]["summary"]
        self.assertEqual(summary["candidate"]["backend_delta_bytes"], 0)
        self.assertNotIn("fresh_image", summary)
        self.assert_scratch_clean()

    def test_invalid_counter_is_not_a_successful_pair(self):
        command = shlex.join([sys.executable, "-c", "print('true')"])
        completed = self.run_probe("--workloads", "logs", "--usage-command", command)
        self.assertEqual(completed.returncode, 1)
        result = json.loads(completed.stdout)
        self.assertFalse(result["verified"])
        info = result["workloads"]["logs"]
        self.assertEqual(info["summary"]["verified_pairs"], 0)
        self.assertIn("physical_bytes", info["samples"][0]["candidate"]["error"])
        self.assert_scratch_clean()

    def test_fault_is_reported_and_cleanup_does_not_touch_parent_files(self):
        plan = benchmark.make_workload("development", seed=10, quick=True)
        with patch.object(Path, "read_bytes", return_value=b"corruption"):
            result = benchmark.sample(self.directory, plan, None, self.directory.stat().st_dev)
        self.assertFalse(result["verified"])
        self.assertIn(VerificationError.__name__, result["error"])
        self.assert_scratch_clean()

    def test_cleanup_refuses_leftover_mount_or_disk_image(self):
        scratch = self.directory / "trial"
        scratch.mkdir()
        guard = scratch / "keep"
        guard.write_bytes(b"test")
        identity = scratch.stat().st_dev, scratch.stat().st_ino
        mounts = {"/": "apfs", str(scratch / "store" / ".transport"): "nfs"}
        with patch.object(test_mounted, "mount_table", return_value=mounts):
            with self.assertRaises(VerificationError):
                test_mounted.remove_verified_scratch(scratch, identity)
        self.assertEqual(guard.read_bytes(), b"test")
        images = plistlib.dumps({"images": [{"image-path": str(scratch / "disk.raw")}]})
        with patch.object(test_mounted, "mount_table", return_value={"/": "apfs"}):
            with patch.object(subprocess, "check_output", return_value=images):
                with self.assertRaises(VerificationError):
                    test_mounted.remove_verified_scratch(scratch, identity)
        self.assertEqual(guard.read_bytes(), b"test")

    def test_mounted_fixture_logic_on_native_control(self):
        directory = self.directory / "native"
        data, fingerprint = test_mounted.write_files(directory)
        test_mounted.verify_files(directory, data, fingerprint)

    def test_refuse_existing_output_or_missing_mount(self):
        self.assertEqual(self.run_probe("--output", str(self.sentinel)).returncode, 2)
        self.assertEqual(self.run_probe("--require-distinct-device").returncode, 2)
        self.assert_scratch_clean()


if __name__ == "__main__":
    unittest.main()
