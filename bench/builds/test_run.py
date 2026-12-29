import hashlib
import json
import os
import shlex
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import fixtures
import run


class BuildBenchmarkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="smartdisk-tests-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.args = SimpleNamespace(baseline=self.root, candidate=self.root, usage_command=None,
                                    language="go", jobs=1, edits=1, rounds=2, rust_profile="small",
                                    git_worktrees=False, sync_volume=False, placement="workspace", fresh_image=False)

    def test_counts_regular_files_once(self):
        name = self.root / "report"
        name.write_bytes(b"hello")
        os.link(name, self.root / "hard")
        (self.root / "soft").symlink_to(name)
        self.assertEqual(run.measure_tree(self.root), dict(
            logical_bytes=5, stat_allocated_bytes=name.stat().st_blocks * 512,
            apfs_unique_bytes=name.stat().st_blocks * 512, full_clone_count=0, full_clone_bytes=0,
            apfs_clone_tracking=sys.platform == "darwin",
            files=1, additional_hard_links=1))

    def test_counter_substitutes_exactly_one_argument_without_a_shell(self):
        target = self.root / "a b $1"
        script = "import sys; print(len(sys.argv[1]))"
        command = shlex.join([sys.executable, "-c", script, "{path}"])
        self.assertEqual(run.backend_bytes(command, target), len(str(target)))
        for value in (-1, "100", 1.5, True, False, [], None):
            script = f"print({json.dumps(value)!r})"
            with self.assertRaises(ValueError):
                run.backend_bytes(shlex.join([sys.executable, "-c", script]), target)
        script = 'print(\'{"physical_bytes": 123}\')'
        self.assertEqual(run.backend_bytes(shlex.join([sys.executable, "-c", script]), target), 123)

    def test_cleanup_is_scoped_even_after_a_build_error(self):
        marker = self.root / "mine"
        marker.write_text("keep")
        with patch.object(run, "checkout", side_effect=RuntimeError("build failed")):
            with self.assertRaises(RuntimeError):
                run.run_side(self.args, "go", {}, "candidate", None, self.root.stat().st_dev)
        self.assertEqual(list(self.root.iterdir()), [marker])
        self.assertEqual(marker.read_text(), "keep")

    def test_only_outputs_move_to_the_measured_tree(self):
        for language in ("go", "rust"):
            source, output = self.root / (language + "-source"), self.root / (language + "-out")
            tree = fixtures.Checkout(source, language, {"go": "go", "cargo": "cargo", "rustc": "rustc"},
                                     1, None, output)
            tree.write("A00000")
            self.assertEqual(tree.outputs, output)
            self.assertEqual(Path(tree.env["HOME"]).parent, source)
            self.assertEqual(Path(tree.env["TMPDIR"]).parent, source)
            self.assertTrue(tree.source.is_relative_to(source))
            self.assertEqual(list(output.iterdir()), [])
            if language == "rust":
                self.assertEqual(Path(tree.env["CARGO_TARGET_DIR"]), output / "target")
                self.assertEqual(tree.env["CARGO_BUILD_BUILD_DIR"], tree.env["CARGO_TARGET_DIR"])
                self.assertTrue(tree.binary.is_relative_to(output / "target"))
            else:
                self.assertEqual(Path(tree.env["GOCACHE"]), output / "go-build")
                self.assertTrue(tree.binary.is_relative_to(source))
                self.assertTrue(Path(tree.env["GOTMPDIR"]).is_relative_to(source))

    def test_outputs_measurement_and_barriers_exclude_native_workspace(self):
        self.args.placement = "outputs"
        self.args.sync_volume = True
        self.args.candidate = self.root / "mount"
        self.args.candidate.mkdir()
        self.args.usage_command = "usage"
        barriers = []
        counters = []

        def compile_fixture(tree, edit_tag=None, barrier=None):
            self.assertFalse(tree.root.is_relative_to(self.args.candidate))
            tree.binary.write_bytes(b"native executable")
            cache = Path(tree.env["GOCACHE"])
            cache.mkdir(exist_ok=True)
            (cache / "record").write_bytes(b"abc")
            barrier(tree.outputs)
            return {}

        def count(command, path):
            counters.append(path)
            return run.measure_tree(path)["logical_bytes"]

        with patch.object(run, "make_volume_barrier", return_value=barriers.append), \
                patch.object(run, "backend_bytes", side_effect=count), \
                patch.object(fixtures.Checkout, "build", compile_fixture):
            result = run.run_side(self.args, "go", {"go": "go"}, "candidate", None, self.root.stat().st_dev)
        self.assertEqual(result["one_checkout"]["logical_bytes"], 3)
        self.assertEqual(result["two_checkouts"]["backend_delta_bytes"], 6)
        self.assertEqual(len(counters), 3)
        self.assertEqual(len(barriers), 8)
        self.assertTrue(all(path.is_relative_to(self.args.candidate) for path in counters + barriers))
        self.assertEqual(list(self.root.iterdir()), [self.args.candidate])
        self.assertEqual(list(self.args.candidate.iterdir()), [])

    def test_mounted_comparison_keeps_output_through_offline_verify(self):
        self.args.placement = "runner"
        self.args.candidate = self.root / "volume"
        self.args.candidate.mkdir()

        def compile_fixture(tree, edit_tag=None, barrier=None):
            cache = Path(tree.env["GOCACHE"])
            cache.mkdir(exist_ok=True)
            (cache / tree.root.name).write_bytes(b"cache data")
            return dict(edit_and_build_ms=20)

        with patch.object(fixtures.Checkout, "build", compile_fixture):
            record = run.run_side(self.args, "go", {"go": "go"}, "candidate", None,
                                  self.root.stat().st_dev, retain_outputs=True)
        self.assertEqual(record["two_checkouts"]["files"], 2)
        self.assertEqual(list(self.root.iterdir()), [self.args.candidate])
        self.assertEqual(run.measure_tree(self.args.candidate), record["two_checkouts"])

    def test_runner_matches_cwd_specific_cargo_layout(self):
        self.args.placement = "runner"
        outputs = self.root / "volume"
        outputs.mkdir()
        tools = dict(cargo="cargo", rustc="rustc")
        trees = [fixtures.checkout(self.root, name, "rust", tools, self.args, None, "A00000", outputs)
                 for name in ("one", "two")]
        self.assertNotEqual(trees[0].env["CARGO_TARGET_DIR"], trees[1].env["CARGO_TARGET_DIR"])
        for tree in trees:
            digest = hashlib.sha256(str(tree.root.resolve()).encode()).digest()[:16].hex()
            expected = outputs / "cargo" / digest
            self.assertEqual(tree.env["SMARTDISK_VOLUME"], str(outputs))
            self.assertEqual(tree.env["CARGO_TARGET_DIR"], str(expected / "target"))
            self.assertEqual(tree.env["CARGO_BUILD_BUILD_DIR"], str(expected / "intermediates"))
            self.assertEqual(tree.binary, expected / "target/debug/report")
            self.assertTrue(tree.source.is_relative_to(tree.root))
            self.assertTrue(Path(tree.env["TMPDIR"]).is_relative_to(tree.root))

    def test_runner_go_shares_one_cache_per_side_and_round(self):
        self.args.placement = "runner"
        self.args.candidate = self.root / "volume"
        self.args.candidate.mkdir()
        caches = []

        def compile_fixture(tree, edit_tag=None, barrier=None):
            cache = Path(tree.env["GOCACHE"])
            self.assertEqual(cache, tree.outputs / "go-build")
            self.assertTrue(tree.binary.is_relative_to(tree.root))
            self.assertFalse(tree.root.is_relative_to(self.args.candidate))
            tree.binary.write_bytes(b"native")
            cache.mkdir(exist_ok=True)
            (cache / "shared").write_bytes(b"abc")
            (cache / tree.root.name).write_bytes(b"z")
            caches.append(cache)
            return dict(edit_and_build_ms=100)

        with patch.object(run, "toolchain", return_value=dict(go="go")), \
                patch.object(fixtures.Checkout, "build", compile_fixture):
            data = run.benchmark(self.args)
        self.assertTrue(data["verified"])
        self.assertEqual(len(set(caches)), 4)
        for pair in data["workloads"]["go"]["rounds"]:
            for side in run.SIDES:
                self.assertEqual(pair[side]["one_checkout"]["logical_bytes"], 4)
                self.assertEqual(pair[side]["two_checkouts"]["logical_bytes"], 5)
                self.assertEqual(pair[side]["two_checkouts"]["files"], 3)
        self.assertEqual(list(self.root.iterdir()), [self.args.candidate])
        self.assertEqual(list(self.args.candidate.iterdir()), [])

    def test_ratios_only_use_first_absolute_image_bytes(self):
        def pair(start, end):
            sample = {phase: [dict(edit_and_build_ms=100)] for phase in run.PHASES}
            native = dict(logical_bytes=1000, stat_allocated_bytes=1200)
            volume = dict(native, backend_start_bytes=start, backend_end_bytes=end, backend_delta_bytes=end - start)
            return dict(baseline=dict(samples=sample, one_checkout=native, two_checkouts=native),
                        candidate=dict(samples=sample, one_checkout=volume, two_checkouts=volume))
        pairs = [pair(400, 500), pair(500, 501)]
        plain = run.summarize(pairs)["two_checkouts"]
        self.assertNotIn("fresh_image", plain)
        self.assertNotIn("logical_per_backend_byte", plain)
        stats = run.summarize(pairs, fresh_image=True)["two_checkouts"]["fresh_image"]
        self.assertEqual(stats["backend_end_bytes"], 500)
        self.assertEqual(stats["logical_per_backend_byte"], 2.0)
        self.assertEqual(stats["apfs_allocated_per_backend_byte"], 2.4)
        self.assertNotIn("fresh_image", run.summarize([pair(0, 0)], fresh_image=True)["two_checkouts"])

    def test_incomplete_run_has_no_summary(self):
        with patch.object(run, "toolchain", return_value={}), patch.object(run, "run_side", side_effect=OSError()):
            result = run.benchmark(self.args)
        self.assertFalse(result["verified"])
        self.assertNotIn("summary", result["workloads"]["go"])

    def test_rejects_device_change_before_build(self):
        with self.assertRaisesRegex(RuntimeError, "filesystem changed"):
            run.run_side(self.args, "go", {}, "candidate", None, -1)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_per_build_barrier_and_summary(self):
        checkout = fixtures.Checkout(self.root, "go", dict(go="unused"), 1, None)
        checkout.command = [sys.executable, "-c", "pass"]
        checkout.binary.write_text("#!/bin/sh\necho A00001 " + fixtures.SUMMARY + "\n")
        checkout.binary.chmod(0o700)
        calls = []
        sample = checkout.build("A00001", calls.append)
        self.assertEqual(calls, [self.root])
        self.assertGreaterEqual(sample["edit_build_sync_ms"], sample["edit_and_build_ms"])
        stats = dict(logical_bytes=3, stat_allocated_bytes=4)
        side = dict(samples={phase: [sample] for phase in run.PHASES}, one_checkout=stats, two_checkouts=stats)
        result = run.summarize([dict(baseline=side, candidate=side)])
        self.assertEqual(result["with_sync"]["edit"]["baseline_ms"], sample["edit_build_sync_ms"])
        self.assertEqual(result["edit"]["baseline_ms"], sample["edit_and_build_ms"])

    def test_volume_barrier_checks_identity_and_requests_wait_and_fullsync(self):
        with patch.object(fixtures.ctypes, "CDLL") as load:
            native = load.return_value.sync_volume_np
            native.return_value = 0
            with self.assertRaisesRegex(RuntimeError, "filesystem changed"):
                fixtures.make_volume_barrier(-1)(self.root)
            native.assert_not_called()
            fixtures.make_volume_barrier(self.root.stat().st_dev)(self.root)
            native.assert_called_once_with(os.fsencode(self.root), 3)

    def test_sync_error_fails_run(self):
        self.args.sync_volume = True
        with patch.object(run, "toolchain", return_value={}), patch.object(
                run, "make_volume_barrier", return_value=Mock(side_effect=OSError("sync failed"))):
            result = run.benchmark(self.args)
        self.assertFalse(result["verified"])
        self.assertIn("sync failed", result["workloads"]["go"]["error"])

    def test_rejects_stale_output(self):
        checkout = fixtures.Checkout(self.root, "go", dict(go="unused"), 1, None)
        checkout.command = [sys.executable, "-c", "pass"]
        checkout.binary.write_text("#!/bin/sh\necho B00000 " + fixtures.SUMMARY + "\n")
        checkout.binary.chmod(0o700)
        with self.assertRaisesRegex(RuntimeError, "incorrect executable"):
            checkout.build("A00001")

    @unittest.skipUnless(shutil.which("git"), "requires git")
    def test_worktrees_share_git_and_separate_build_caches(self):
        self.args.git_worktrees = True
        a, b = [fixtures.checkout(self.root, name, "go", {"go": "go"}, self.args, None, tag)
                for name, tag in (("a", "A00000"), ("b", "B00000"))]
        self.assertNotEqual(a.env["GOCACHE"], b.env["GOCACHE"])
        self.assertNotEqual(a.binary, b.binary)
        for tree in (a, b):
            common = fixtures.git(tree.root, "rev-parse", "--path-format=absolute", "--git-common-dir")
            self.assertEqual(Path(common).resolve(), (self.root / "seed.git").resolve())

    def test_alternating_order_and_invalid_backend_delta(self):
        def side(args, language, tools, side, registry, device):
            value = 100 if side == "baseline" else 105
            sample = dict(edit_and_build_ms=value)
            size = dict(logical_bytes=1000, stat_allocated_bytes=1500, backend_start_bytes=10,
                        backend_end_bytes=9, backend_delta_bytes=-1)
            return dict(samples={phase: [sample] for phase in run.PHASES}, one_checkout=size, two_checkouts=size)
        with patch.object(run, "toolchain", return_value={}), patch.object(run, "run_side", side_effect=side):
            report = run.benchmark(self.args)["workloads"]["go"]
        self.assertEqual([r["order"] for r in report["rounds"]], [run.SIDES, run.SIDES[::-1]])
        self.assertTrue(report["summary"]["edit"]["within_5_percent"])
        self.assertNotIn("logical_per_backend_byte", report["summary"]["one_checkout"])


if __name__ == "__main__":
    unittest.main()
