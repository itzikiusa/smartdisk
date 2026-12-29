"""Small synthetic checks. No volume helpers, mounts, subprocesses or performance runs."""
import contextlib
from hashlib import sha256
import importlib.util
import io
import itertools
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("relink", Path(__file__).with_name("run.py"))
relink = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relink)


def snapshot(n, timings=True):
    raw = dict.fromkeys(relink.COUNTERS, n)
    raw.update(errors=0, peak_rss_bytes=128, heap_bytes_in_use=128 - n,
               unexpected_name="private data")
    if timings:
        values = dict(read_ns=11, write_ns=100, commit_ns=15, save_ns=32, fetch_ns=8,
                      write_fetch_ns=5, encode_ns=53, checkpoint_ns=9, write_commit_ns=4)
        raw.update({k: v * n for k, v in values.items()})
    return raw


class Breakdown(unittest.TestCase):
    def test_reuse_matches_are_deltas_and_cannot_exceed_checks(self):
        start = relink.counters(dict(snapshot(1), reuse_checks=100, reused_blocks=40))
        end = relink.counters(dict(snapshot(2), reuse_checks=107, reused_blocks=45))
        delta, _ = relink.metrics(start, end)
        self.assertEqual((delta["reuse_checks"], delta["reused_blocks"]), (7, 5))
        with self.assertRaises(relink.InvalidCorpus):
            relink.metrics(start, dict(end, reused_blocks=48))
        with self.assertRaises(relink.InvalidCorpus):
            relink.counters(dict(snapshot(1), reuse_checks=1))

    def test_deltas_and_absolute_gauges(self):
        delta, parts = relink.metrics(relink.counters(snapshot(20)), relink.counters(snapshot(22)))
        self.assertEqual(delta["writes"], 2)
        self.assertEqual(delta["peak_rss_bytes"], 128)
        self.assertEqual(delta["heap_bytes_in_use"], 106)
        self.assertEqual(delta["cpu_ms"], 0.004)
        self.assertNotIn("unexpected_name", delta)
        self.assertEqual(parts, dict(read=22, commit=30, save=64, write_fetch=10,
                                     codec_dispatch=32, write_other=86, checkpoint=18, backend=262))

    def test_reject_invalid_snapshots(self):
        for change in (dict(peak_rss_bytes=0), dict(errors=1), dict(read_ns=None),
                       dict(writes=True), dict(writes=-1)):
            with self.subTest(change=change), self.assertRaises(relink.InvalidCorpus):
                relink.counters(dict(snapshot(2), **change))
        baseline = relink.counters(snapshot(1))
        for bad in (snapshot(0), snapshot(2, False), dict(snapshot(2), save_ns=150),
                    dict(snapshot(2), write_commit_ns=30), dict(snapshot(2), fetch_ns=50),
                    dict(snapshot(2), encode_ns=155)):
            with self.subTest(bad=bad), self.assertRaises(relink.InvalidCorpus):
                relink.metrics(baseline, relink.counters(bad))


class Fixture(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.base = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.source = self.base / "private-name"
        self.original = bytes(range(256)) * 5
        self.source.write_bytes(self.original)
        self.tool = self.base / "fake-tool"
        self.tool.touch(mode=0o700)
        self.args = SimpleNamespace(file=self.source, scratch=self.base, edits=3, tool=None,
                                    codec="lzbitmap", block_kib=64, dedup="on")
        self.err = stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.calls = []
        self.timings = True
        self.hook = lambda action, store, row: None

        def stub(obj, name, **options):
            return stack.enter_context(patch.object(obj, name, **options))

        stub(relink.platform, "mac_ver", return_value=("26",))
        stub(relink.platform, "machine", return_value="arm64")
        stub(subprocess, "Popen", side_effect=AssertionError("unexpected process"))
        stub(relink, "perf_counter_ns", side_effect=itertools.count(step=10**6))
        stub(relink.resource, "getrusage", return_value=SimpleNamespace(ru_utime=1, ru_stime=1, ru_maxrss=128))
        self.sync = stub(os, "fsync")
        self.space = stub(relink.shutil, "disk_usage", return_value=SimpleNamespace(free=16 * relink.GIB))
        self.table = stub(relink, "mount_table", return_value={"/": "apfs"})
        stub(relink, "check_online")
        stub(relink, "check_offline")
        self.cleanup = stub(relink, "remove_verified_scratch")
        stub(relink.Tool, "invoke", side_effect=self.invoke)

    def invoke(self, action, store, *args):
        self.calls.append(action)
        if action == "create":
            self.options = args
            (store / "Volume").mkdir(parents=True)
        row = dict(engine="rust", engine_build="a" * 64, id="builds", codec=self.args.codec,
                   capacity_bytes=12 * relink.GIB, block_bytes=65536, shared_blocks=self.args.dedup == "on",
                   cleanup_pending=False, verification_required=False, path=str(store),
                   mountpoint=str(store / "Volume"), mounted=action in ("mount", "checkpoint"),
                   used_bytes=2048, physical_bytes=4096 * (1 + self.calls.count("checkpoint")),
                   metrics=snapshot(len(self.calls), self.timings))
        if action == "verify":
            row["sharing"] = dict(slots=1, objects=1, stored_bytes=37, unshared_bytes=37, extra="private data")
        self.hook(action, store, row)
        return row

    def check_run(self, mounted=True, success=True):
        if mounted:
            self.args.tool = self.tool
        report = relink.run(self.args)
        self.assertEqual(report["verified"], success, self.err.getvalue())
        serialized = json.dumps(report)
        for private in (str(self.base), self.source.name, "private data"):
            self.assertNotIn(private, serialized)
        if success:
            self.cleanup.assert_called_once()
            root, identity = self.cleanup.call_args[0]
            self.assertEqual(identity, (root.stat().st_dev, root.stat().st_ino))
        else:
            self.cleanup.assert_not_called()
        return report

    def test_confirm_input_digest_during_readback(self):
        self.args.expect_sha256 = sha256(self.original).hexdigest()
        report = self.check_run()
        self.assertEqual(report["source_sha256"], self.args.expect_sha256)

    def test_reject_another_input_of_the_same_length(self):
        self.args.expect_sha256 = sha256(self.original[::-1]).hexdigest()
        self.assertEqual(self.check_run(success=False)["error"], "input digest does not match")

    def test_native_control_streams_once_per_generation(self):
        self.original = bytes(range(256)) * 4096 + b"tail"
        self.source.write_bytes(self.original)
        opened = []
        original_open = os.open

        def tracked_open(path, flags, *args, **kwargs):
            if path == self.source:
                opened.append(flags)
            return original_open(path, flags, *args, **kwargs)

        with patch.object(os, "open", side_effect=tracked_open):
            report = self.check_run(mounted=False)
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0] & os.O_ACCMODE, os.O_RDONLY)
        self.assertEqual(report["engine"], "native")
        self.assertNotIn("source_sha256", report)
        self.assertEqual(report["readback"]["compared_bytes"], len(self.original))
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.sync.call_count, 4)
        self.assertEqual([r["generation"] for r in report["samples"]], [0, 1, 2, 3])
        for row in report["samples"]:
            self.assertIsNone(row["checkpoint_ms"])
            self.assertIsNone(row["metrics"])
            self.assertEqual(row["wall_ms"], row["write_ms"] + row["fsync_ms"] + row["replace_ms"])
        artifact = self.cleanup.call_args[0][0] / "result/artifact"
        self.assertFalse(stat.S_IMODE(artifact.stat().st_mode) & 0o111)
        data = artifact.read_bytes()
        self.assertEqual([i for i, b in enumerate(data) if b != self.original[i]], list(range(64, 72)))

    def test_checkpoint_outside_wall_time_and_remount(self):
        self.args.dedup = "off"
        copies = []

        def observe(action, store, row):
            if action == "checkpoint" and self.calls.count("checkpoint") > 1:
                copies.append((store / "Volume/result/artifact").read_bytes())

        self.hook = observe
        report = self.check_run()
        self.assertEqual(self.options[-2:], ("--dedup", "off"))
        self.assertEqual(self.calls, ["create", "mount"] + ["checkpoint"] * 5 +
                         ["eject", "verify", "mount", "eject", "verify"])
        self.assertTrue(report["timing_counters"])
        self.assertEqual(report["remount_readback"], report["readback"])
        self.assertEqual(report["first_verify"]["sharing"]["objects"], 1)
        self.assertEqual(report["final_verify"]["sharing"]["stored_bytes"], 37)
        self.assertEqual(len(copies), 4)
        for generation, row in enumerate(report["samples"]):
            expected = bytearray(self.original)
            for i in range(64, 72):
                expected[i] ^= generation
            self.assertEqual(copies[generation], expected)
            self.assertEqual(row["growth_bytes"], 4096)
            self.assertEqual(row["metrics"]["writes"], 1)
            self.assertEqual(row["wall_ms"], 3)
            self.assertEqual(row["checkpoint_ms"], 1)
            self.assertEqual(row["breakdown_ns"]["backend"], 131)

    def test_legacy_helper(self):
        self.timings = False
        report = self.check_run()
        self.assertNotIn("--dedup", self.options)
        self.assertFalse(report["timing_counters"])
        for row in report["samples"]:
            self.assertIsNone(row["breakdown_ns"])
            self.assertEqual(row["metrics"]["writes"], 1)

    def test_corruption_after_remount_retains_file(self):
        def damage(action, store, row):
            if action == "mount" and self.calls.count("mount") == 2:
                with (store / "Volume/result/artifact").open("r+b") as handle:
                    handle.seek(-1, os.SEEK_END)
                    handle.write(b"x")

        self.hook = damage
        report = self.check_run(success=False)
        self.assertEqual(report["stage"], "remount_readback")
        self.assertEqual(report["error"], "output bytes changed")
        self.assertEqual(self.calls[-1], "eject")
        self.assertEqual(len(list(self.base.glob("smartdisk-relink-*/store/Volume/result/artifact"))), 1)

    def test_source_substitution_is_not_reopened(self):
        def replace(action, store, row):
            if action == "checkpoint" and self.calls.count("checkpoint") == 2:
                self.source.rename(self.base / "original")
                self.source.write_bytes(self.original)

        self.hook = replace
        report = self.check_run(success=False)
        self.assertEqual(report["error"], "source changed")
        self.assertEqual(len(report["samples"]), 1)
        self.assertEqual(self.calls[-1], "eject")

    def test_unexpected_file_is_never_replaced(self):
        def insert(action, store, row):
            if action == "checkpoint" and self.calls.count("checkpoint") == 1:
                (store / "Volume/result/artifact").write_bytes(b"protected")

        self.hook = insert
        self.check_run(success=False)
        file, = self.base.glob("smartdisk-relink-*/store/Volume/result/artifact")
        self.assertEqual(file.read_bytes(), b"protected")

    def test_preflight_rejects_link_fifo_tiny_file_and_input_helper(self):
        link = self.base / "link"
        link.symlink_to(self.source)
        pipe = self.base / "pipe"
        os.mkfifo(pipe)
        self.tool.write_bytes(self.original)
        tiny = self.base / "tiny"
        tiny.touch()
        for path in (link, pipe, self.tool, tiny):
            self.args.file = path
            with self.subTest(path=path.name):
                self.assertEqual(self.check_run(success=False)["stage"], "preflight")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_low_space_and_wrong_filesystem(self):
        self.space.return_value.free = 4 * relink.GIB
        self.assertEqual(self.check_run(success=False)["stage"], "preflight")
        self.table.return_value[str(self.base)] = "nfs"
        self.assertEqual(self.check_run(success=False)["error"], "scratch must be on APFS")
        self.assertEqual(self.calls, [])

    def test_fault_during_checkpoint_keeps_paths_private(self):
        def fail(action, store, row):
            if action == "checkpoint":
                raise RuntimeError(str(self.source))

        self.hook = fail
        self.assertEqual(self.check_run(success=False)["error"], "RuntimeError")
        self.assertEqual(self.calls[-1], "eject")

    def test_failed_eject_prevents_verification_or_cleanup(self):
        def fail(action, store, row):
            if action == "eject":
                row["cleanup_pending"] = True

        self.hook = fail
        self.check_run(success=False)
        self.assertEqual(self.calls[-1], "eject")
        self.assertNotIn("verify", self.calls)

    def test_unrelated_scratch_entry_blocks_cleanup(self):
        def add_file(action, store, row):
            if action == "verify" and self.calls.count("verify") == 2:
                (store.parent / "unexpected").write_bytes(b"preserve")

        self.hook = add_file
        self.assertEqual(self.check_run(success=False)["stage"], "cleanup")
        file, = self.base.glob("smartdisk-relink-*/unexpected")
        self.assertEqual(file.read_bytes(), b"preserve")

    def test_store_replacement_prevents_commands_on_substituted_path(self):
        def replace(action, store, row):
            if action == "checkpoint":
                store.rename(store.parent / "old")
                store.mkdir()

        self.hook = replace
        self.assertEqual(self.check_run(success=False)["error"], "store directory changed")
        self.assertEqual(self.calls, ["create", "mount", "checkpoint"])


if __name__ == "__main__":
    unittest.main()
