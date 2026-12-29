"""Synthetic cache entries and mocked tool processes. No real Go builds or APFS packing."""
from contextlib import ExitStack, redirect_stderr
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import native_go as pilot
from workloads import VerificationError


def index(action=b"a" * 64, stamp=10, output=pilot.EMPTY_HASH, size=0):
    data = b"v1 %s %s %20d %20d\n" % (action, output, size, stamp)
    path = Path(action[:2].decode(), action.decode() + "-a")
    entry = pilot.Entry(0o100600, stamp, hashlib.sha256(data).digest(), False, pilot.action_index(path, data))
    return path, entry


class NativeGoTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(redirect_stderr(io.StringIO()))
        self.args = SimpleNamespace(go="/toolchain/go", jobs=4, scratch=self.root, rounds=4)

    def test_copy_requires_all_names_modes_and_exact_bytes(self):
        path, original = index()
        before = {path: original}
        after = {path: original._replace(mtime=100, compressed=True)}
        checked = pilot.compare(before, after, copying=True)
        self.assertEqual(checked["mtime_changes"], 1)
        self.assertEqual(checked["compressed_flag_changes"], 1)
        for wrong in ({}, {Path("other"): original}, {path: original._replace(mode=0o100777)},
                      {path: index(stamp=20)[1]}, {path: original._replace(digest=b"wrong")}):
            with self.assertRaises(VerificationError):
                pilot.compare(before, wrong, copying=True)

    def test_only_the_timestamp_can_change_inside_a_v1_action_record(self):
        path, original = index()
        self.assertEqual(original.index, (b"a" * 64, pilot.EMPTY_HASH, 0, 10))
        later = index(stamp=20)[1]
        result = pilot.compare({path: original}, {path: later})
        self.assertEqual(result["index_timestamp_updates"], 1)
        for wrong in (index(stamp=1)[1], index(stamp=30, size=1)[1],
                      index(stamp=30, output=b"b" * 64)[1], later._replace(index=())):
            with self.assertRaises(VerificationError):
                pilot.compare({path: original}, {path: wrong})
        for data in (b"not an index", b"v1 " + b"0" * 172,
                     b"v1 %s %s %20d %20d\n" % (b"b"*64, pilot.EMPTY_HASH, 0, 20)):
            self.assertFalse(pilot.action_index(path, data))

    def test_only_new_empty_link_traces_of_existing_packages_are_allowed(self):
        old = dict([index()])
        trace = hashlib.sha256(b"subkey:" + bytes.fromhex("aa" * 32) + b"link-stdout").hexdigest().encode()
        path, item = index(trace)
        updated = {**old, path: item}
        self.assertEqual(pilot.compare(old, updated)["added_trace_indexes"], 1)
        with self.assertRaises(VerificationError):
            pilot.compare(old, updated, copying=True)
        for added in [index(b"b" * 64), index(trace, size=1), index(trace, output=b"c" * 64)]:
            with self.assertRaises(VerificationError):
                pilot.compare(old, {**old, **dict([added])})

    def test_cache_root_is_normalized_and_links_are_rejected(self):
        a, b = self.root / "go-build", self.root / "go-cache"
        for folder in (a, b):
            folder.mkdir()
            (folder / "archive").write_bytes(b"one")
        device = self.root.stat().st_dev
        with patch.object(pilot, "tree", return_value=dict(files=1, apfs_unique_bytes=4096)) as tree:
            first, old = pilot.snapshot(a, device)
            second, new = pilot.snapshot(b, device)
            self.assertEqual(first["sha256"], second["sha256"])
            self.assertTrue(pilot.compare(old, new, copying=True)["verified"])
            tree.assert_called_with(b, False, (".",))
            (b / "archive").write_bytes(b"two")
            _, new = pilot.snapshot(b, device)
            with self.assertRaises(VerificationError):
                pilot.compare(old, new)
            (a / "pointer").symlink_to(b / "archive")
            with self.assertRaises(VerificationError):
                pilot.snapshot(a, device)
            os.link(b / "archive", b / "linked")
            with self.assertRaises(VerificationError):
                pilot.snapshot(b, device)

    def test_wait4_collects_each_commands_own_resources_and_checks_trace(self):
        hit = b"WORK=/private/tmp\n"
        cold = hit + b'"/tool path/compile" -o object\n' * 101
        self.assertEqual(pilot.compilation_trace(cold, True), 101)
        for raw, first in ((hit, True), (b"", False), (cold, False), (hit + b"/x/compile -o out", False)):
            with self.assertRaises(VerificationError):
                pilot.compilation_trace(raw, first)
        usage = SimpleNamespace(ru_utime=.3, ru_stime=.1, ru_maxrss=24000)
        child = SimpleNamespace(pid=123, stderr=io.BytesIO(hit))
        with patch.object(pilot.sp, "Popen") as launch, patch.object(
                pilot.os, "wait4", return_value=(123, 0, usage)) as wait, patch.object(
                pilot.time, "perf_counter", side_effect=[.25, .75]):
            launch.return_value.__enter__.return_value = child
            row = pilot.timed_build(self.args, self.root, {}, pilot.PACKAGES)
            self.assertEqual(row, dict(wall_ms=500, user_ms=300, system_ms=100,
                                       child_peak_rss_bytes=24000, compiles=0))
            wait.assert_called_once_with(123, 0)
            self.assertEqual(launch.call_args.args[0],
                             [self.args.go, "build", "-x", "-p", "4", *pilot.PACKAGES])

    def test_measure_uses_packed_copy_only_after_cold_and_executes_both_tools(self):
        for side in ("native", "packed"):
            root = self.root / side
            root.mkdir()
            source, dest = root / "go-build", root / "go-cache"
            expected = dest if side == "packed" else source
            commands, executions = [], []
            metrics = dict(verified=True, files=120, source_bytes=40000, packed_bytes=12000, logical_bytes=36000,
                           compressed_files=90, compressed_logical_bytes=31000, cloned_files=30, wall_ms=30,
                           user_ms=15, system_ms=5, child_peak_rss_bytes=28000)

            def pack(a, b):
                self.assertEqual((a, b), (source, dest))
                self.assertTrue(a.is_dir())
                b.mkdir()
                return metrics

            def build(args, cwd, env, targets, cold=False):
                self.assertEqual(cwd, root)
                self.assertEqual(env["HOME"], str(root / "home"))
                self.assertEqual([env[k] for k in ("GOENV", "GOWORK", "GOPROXY")], ["off"] * 3)
                self.assertEqual(env["GOCACHE"], str(source if cold else expected))
                if cold:
                    source.mkdir()
                if targets[0] == "-o":
                    self.assertNotIn(expected, targets[1].parents)
                    targets[1].touch()
                commands.append((targets, cold))
                return dict(wall_ms=4, user_ms=2, system_ms=1, child_peak_rss_bytes=10,
                            compiles=715 if cold else 0)

            def snapshot(cache, device):
                self.assertEqual(device, root.stat().st_dev)
                packed = cache == dest
                stats = dict(files=120, logical_bytes=36000, sha256="d" * 64,
                             apfs_unique_bytes=12000 if packed else 40000, compressed_files=90 if packed else 0,
                             compressed_logical_bytes=31000 if packed else 0)
                return stats, dict([index()])

            def output(cmd, env, **kwargs):
                if cmd[0] == self.args.go:
                    if cmd[-1] == "GOVERSION":
                        return b"go1.26.0\n"
                    return json.dumps({k: env[k] for k in ("GOCACHE", "GOMODCACHE")}).encode()
                executions.append(cmd[0].name)
                if cmd[0].name == "go":
                    return b"go version go1.26.0 darwin/arm64\n"
                return b"package main\n\nfunc f() int { return 42 }\n"

            fake = SimpleNamespace(pack=Mock(side_effect=pack))
            with patch.dict(sys.modules, {"native_pack": fake}), patch.object(
                    pilot, "snapshot", side_effect=snapshot), patch.object(
                    pilot, "timed_build", side_effect=build), patch.object(
                    pilot.sp, "check_output", side_effect=output), patch.object(
                    pilot.platform, "machine", return_value="arm64"), patch.object(pilot.sp, "run") as sign:
                result = pilot.measure(self.args, root, side)
            self.assertTrue(source.is_dir())
            self.assertNotIn(str(root), json.dumps(result))
            self.assertEqual(fake.pack.call_count, int(side == "packed"))
            self.assertIs(result["pack"], metrics if side == "packed" else None)
            self.assertEqual(executions, ["go", "gofmt"] * 2)
            self.assertEqual(sign.call_count, 4)
            self.assertEqual([cold for targets, cold in commands if targets == pilot.PACKAGES],
                             [True, False, False, False, False])

    def test_rollover_orders_and_failure_retention(self):
        roots = []

        def sample(args, root, side):
            roots.append(root)
            return dict(side=side, version="go1.26.0")

        with patch.object(pilot, "measure", side_effect=sample) as measure, patch.object(
                pilot, "remove_verified_scratch") as cleanup, patch.object(
                pilot.shutil, "disk_usage", return_value=SimpleNamespace(free=50 * pilot.GIB)), patch.object(
                pilot.platform, "mac_ver", return_value=("27.0", None, None)), patch.object(
                pilot.platform, "machine", return_value="arm64"):
            result = pilot.run(self.args)
            self.assertEqual([tuple(x["side"] for x in r) for r in result["trials"]], list(pilot.ORDERS) * 2)
            self.assertEqual(len(set(roots)), 8)
            self.assertEqual(cleanup.call_count, 8)
            measure.side_effect = VerificationError("test failure")
            with self.assertRaises(VerificationError):
                pilot.run(self.args)
            self.assertEqual(cleanup.call_count, 8)


if __name__ == "__main__":
    unittest.main()
