"""Offline synthetic Cargo, packer and APFS checks. No external processes."""
from contextlib import ExitStack, redirect_stderr
import io
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import native_apfs as bench
import apfs_usage
import run
from workloads import VerificationError


class SafetyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def test_cli_requires_separate_scratch_and_pinned_source(self):
        opts = []
        for folder in ("repo", "registry", "scratch"):
            path = self.root / folder
            path.mkdir()
            opts.extend(["--" + folder, str(path)])
        for program in ("cargo", "rustc", "rustdoc"):
            (self.root / program).touch(mode=0o700)
        opts += ["--revision", "a" * 40, "--cargo", str(self.root / "cargo")]
        with patch.object(sys, "platform", "darwin"), redirect_stderr(io.StringIO()):
            args = bench.parse_args(opts + ["--incremental", "--varied-edits"])
            self.assertEqual((args.jobs, args.edits, args.edit_order, args.tool), (4, 8, "interleaved", None))
            self.assertTrue(args.incremental and args.varied_edits)
            for invalid in (["--revision", "HEAD"], ["--jobs", "5"], ["--edits", "0"],
                            ["--scratch", str(self.root / "registry")], ["--scratch", str(self.root / "repo")]):
                with self.assertRaises(SystemExit):
                    bench.parse_args(opts + invalid)

    def test_independent_copy_check_detects_late_bytes_links_and_metadata(self):
        src = self.root / "original"
        src.mkdir()
        data = src / "a"
        data.write_bytes(b"x" * 1048576 + b"1")
        for case in ("content", "extra", "mode", "time", "symbolic", "hard"):
            with self.subTest(case=case):
                dest = self.root / case
                shutil.copytree(src, dest)
                bench.verify_copy(src, dest)
                copy = dest / data.name
                if case == "content":
                    with copy.open("r+b") as output:
                        output.seek(-1, 2)
                        output.write(b"2")
                    os.utime(copy, ns=(data.stat().st_atime_ns, data.stat().st_mtime_ns))
                elif case == "mode":
                    copy.chmod(0o700)
                elif case == "time":
                    os.utime(copy, ns=(0, 0))
                elif case == "extra":
                    (dest / "extra").touch()
                else:
                    copy.unlink()
                    if case == "symbolic":
                        copy.symlink_to(data)
                    else:
                        os.link(data, copy)
                with self.assertRaises(VerificationError):
                    bench.verify_copy(src, dest)

    def test_swap_requires_specific_private_siblings(self):
        stage = ".native-apfs-" + "0" * 24
        with patch.object(bench.ctypes, "CDLL") as libc:
            for left, right in (("target", stage), ("intermediates", "../" + stage),
                                ("intermediates", "/tmp"), ("intermediates", ".native-apfs-abc")):
                with self.assertRaises(VerificationError):
                    bench.swap(99, left, right)
            libc.assert_not_called()
            exchange = libc.return_value.renameatx_np
            exchange.return_value = 0
            bench.swap(99, "intermediates", stage)
            exchange.assert_called_once_with(99, b"intermediates", 99, stage.encode(), 2)
            exchange.return_value = -1
            with self.assertRaises(OSError):
                bench.swap(99, "intermediates", stage)

    def test_storage_ignores_backup_and_charges_a_full_clone_once(self):
        names = ("target", "intermediates", "staged")
        for name in names:
            (self.root / name).mkdir()
            (self.root / name / "copy").write_bytes(b"x" * 8192)
        orig = Path.lstat

        def metadata(path):
            info = orig(path)
            if path.name != "copy":
                return info
            return SimpleNamespace(st_dev=info.st_dev, st_size=info.st_size, st_ino=info.st_ino,
                                   st_mode=info.st_mode, st_blocks=8, st_flags=bench.COMPRESSED)

        with patch.object(sys, "platform", "darwin"), patch.object(Path, "lstat", metadata), \
                patch.object(apfs_usage, "data_fork", return_value=(55, 4096)):
            row = bench.inventory(self.root, "staged")
        self.assertEqual((row["files"], row["compressed_files"], row["full_clone_count"]), (2, 2, 1))
        self.assertEqual((row["logical_bytes"], row["compressed_logical_bytes"]), (16384, 16384))
        self.assertEqual((row["apfs_unique_bytes"], row["compressed_allocated_bytes"]), (4096, 4096))

    def test_publication_blocks_replaced_or_linked_cache_directories(self):
        work = self.root / "case-1"
        cache = work / "image/Volume"
        candidate = SimpleNamespace(cache=cache, work=work)
        source, target = cache / "intermediates", cache / "target"
        source.mkdir(parents=True)
        (source / "dep").write_text("ok")
        target.mkdir()

        def unsafe(src, dest):
            target.rename(cache / "moved")
            target.mkdir()
            shutil.copytree(src, dest)
            return dict(verified=True, compressed_files=1, compressed_logical_bytes=2)

        with patch.object(bench, "swap") as exchange:
            with self.assertRaisesRegex(VerificationError, "replaced cache"):
                bench.publish(self.root, candidate, unsafe)
            target.rmdir()
            target.symlink_to(cache / "moved", target_is_directory=True)
            with self.assertRaises((VerificationError, OSError)):
                bench.publish(self.root, candidate, unsafe)
            exchange.assert_not_called()
            self.assertEqual((source / "dep").read_text(), "ok")


class TrialTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.args = SimpleNamespace(tool=None, cargo=self.root / "cargo", revision="b" * 40, jobs=4, edits=2,
                                    incremental=True, varied_edits=True, keep_debug_info=False,
                                    edit_order="interleaved")
        self.fault = self.packed_inode = None
        self.clock = self.signatures = 0
        self.events = []
        stack.enter_context(redirect_stderr(io.StringIO()))
        stack.enter_context(patch.dict(sys.modules, native_pack=SimpleNamespace(pack=self.pack)))
        stack.enter_context(patch.object(bench, "swap", self.exchange))
        stack.enter_context(patch.object(bench, "inventory", self.inventory))
        stack.enter_context(patch.object(bench, "remove_verified_scratch", self.remove))
        stack.enter_context(patch.object(bench.platform, "machine", return_value="arm64"))
        stack.enter_context(patch.object(bench.platform, "mac_ver", return_value=("mock", "", "")))
        stack.enter_context(patch.object(run.Build, "prepare", self.prepare))
        stack.enter_context(patch.object(run.shutil, "disk_usage", return_value=SimpleNamespace(free=80 * run.GIB)))
        stack.enter_context(patch.object(run.sp, "run", side_effect=self.compile))
        stack.enter_context(patch.object(run.sp, "check_output", side_effect=self.probe))
        stack.enter_context(patch.object(run.time, "perf_counter", side_effect=lambda: self.clock))
        stack.enter_context(patch.object(run.resource, "getrusage", side_effect=lambda who:
                                         SimpleNamespace(ru_utime=self.clock * .5, ru_stime=self.clock * .25)))

    @staticmethod
    def prepare(item):
        (item.work / "cache").mkdir()
        item.entry.parent.mkdir(parents=True)
        item.original = run.MAIN + "\n}"
        item.entry.write_text(item.original)

    def compile(self, cmd, *, cwd=None, env=None, stderr, **kwargs):
        if cmd[0] == "/usr/bin/codesign":
            self.assertEqual(cmd[1:3], ["--verify", "--strict"])
            self.signatures += 1
            self.clock += 100
            return
        self.assertEqual(cmd[:2], ["/usr/bin/time", "-l"])
        self.assertEqual(cmd[cmd.index(self.args.cargo):],
                         [self.args.cargo, "build", "--offline", "--locked", "--package", "ottod",
                          "--bin", "ottod", "--jobs", "4", "--message-format=json"])
        self.assertEqual(env["CARGO_INCREMENTAL"], "1")
        side = cwd.parent.name
        source = (cwd / "crates/ottod/src/main.rs").read_text()
        match = re.search(r"edit-\d+", source)
        tag = match[0] if match else "original"
        self.assertEqual("smartdisk_probe" in source, bool(match and self.args.varied_edits))
        binary = Path(env["CARGO_TARGET_DIR"]) / "debug/ottod"
        dep = Path(env["CARGO_BUILD_BUILD_DIR"]) / "dep.rlib"
        cold = not binary.exists()
        fresh = not cold and binary.read_text() == tag
        self.events.append((side, tag, fresh))
        self.clock += 20 if cold else 1 if fresh else 3 if side == "case-0" else 5
        if cold:
            binary.parent.mkdir(parents=True)
            dep.parent.mkdir()
            dep.write_bytes(b"cache")
        if not fresh:
            binary.write_text(tag)
            stderr.write(b" Running \x60/private/rustc --crate-name ottod --edition=2024 --crate-type bin -o out\x60\n")
        if self.fault != "rss":
            stderr.write(b"  9000 maximum resident set size\n")
        after_pack = side == "case-1" and fresh
        wrong = after_pack and self.fault == "identity"
        dep_event = dict(reason="compiler-artifact", package_id="private_dependency",
                         target=dict(name="dependency", kind=["lib"]), executable=None,
                         filenames=["wrong" if wrong else str(dep)],
                         fresh=not cold and not (after_pack and self.fault == "stale"))
        app_event = dict(reason="compiler-artifact", package_id="private_project",
                         target=dict(name="ottod", kind=["bin"]), fresh=fresh,
                         filenames=[str(binary)], executable=str(binary))
        events = [dep_event, app_event, dict(reason="build-finished", success=True)]
        return run.sp.CompletedProcess(cmd, 0, ("\n".join(map(json.dumps, events)) + "\n").encode())

    def probe(self, cmd, **kwargs):
        self.clock += 100
        if cmd[-1] == "--version":
            return "rustc fixture"
        tag = cmd[0].read_text()
        if tag == "original":
            self.assertEqual(cmd[-1], "prewarm-exec")
            return b""
        self.assertEqual(cmd[-1], "smartdisk-benchmark")
        return b"stale\n" if self.fault == "wrong-tag" else (tag + "\n").encode()

    def pack(self, source, dest):
        self.assertEqual(source, self.root / "case-1/image/Volume/intermediates")
        self.assertFalse(dest.exists())
        self.events.append("pack")
        self.clock += 200
        if self.fault == "symlink":
            dest.symlink_to(source, target_is_directory=True)
        else:
            shutil.copytree(source, dest)
        self.packed_inode = dest.stat().st_ino
        return dict(verified=self.fault != "unverified", wall_ms=200000, user_ms=20, system_ms=5,
                    child_peak_rss_bytes=8000, source_bytes=8, packed_bytes=3, logical_bytes=5,
                    files=1, cloned_files=0, compressed_files=1, compressed_logical_bytes=5)

    def inventory(self, cache, intermediate="intermediates"):
        packed = (cache / intermediate).stat().st_ino == self.packed_inode
        size = 5 if packed else 10
        return dict(files=2, logical_bytes=5 + (cache / "target/debug/ottod").stat().st_size,
                    apfs_unique_bytes=size, stat_allocated_bytes=size, apfs_clone_tracking=True,
                    full_clone_count=0, full_clone_bytes=0, compressed_files=int(packed),
                    compressed_logical_bytes=5 if packed else 0, compressed_allocated_bytes=3 if packed else 0)

    def exchange(self, fd, left, right):
        self.events.append("swap")
        self.assertTrue(os.path.samestat(os.fstat(fd), (self.root / "case-1/image/Volume").stat()))
        for a, b in [(left, "temp"), (right, left), ("temp", right)]:
            os.rename(a, b, src_dir_fd=fd, dst_dir_fd=fd)

    def remove(self, path, identity):
        self.assertEqual(self.events[-2:], [("case-1", "original", True), ("case-0", "original", True)])
        self.assertEqual((path.stat().st_dev, path.stat().st_ino), identity)
        self.assertNotEqual(path.stat().st_ino, self.packed_inode)
        self.assertEqual((path / "dep.rlib").read_bytes(), b"cache")
        self.events.append("remove")

    def test_first_reuse_is_immediate_and_summary_excludes_checks(self):
        result = bench.experiment(self.args, self.root)
        self.assertEqual(self.events[:7], [("case-0", "original", False), ("case-1", "original", False),
                                           "pack", "swap", ("case-1", "original", True),
                                           ("case-0", "original", True), "remove"])
        self.assertEqual(self.signatures, 18)
        self.assertTrue(result["signatures_checked"] and result["exchange_verified"])
        self.assertEqual(result["edit_mode"], "varied")
        self.assertEqual(result["comparison"]["ratio"], 2)
        self.assertEqual(result["comparison"]["delta_s"], 2)
        self.assertAlmostEqual(result["comparison"]["delta_pct"], 200 / 3)
        self.assertEqual(result["comparison"]["within_5pct"], 0)
        trial = result["trials"]["packed"]
        self.assertEqual(trial["summary"], dict(cold_s=20, first_unchanged_s=1, edit_s=5, warm_s=1,
                                               cpu_s=3.75, peak_rss_bytes=9000))
        self.assertEqual([trial["storage"][key]["compressed_files"] for key in
                          ("cold", "ready", "edited", "restored")], [0, 1, 1, 1])
        self.assertTrue(all(s["artifacts_matched"] and s["fresh_artifacts"] == s["artifacts"] == 2
                            for s in trial["samples"] if s["fresh"]))
        for private in (str(self.root), "private_project", "private_dependency", "dep.rlib"):
            self.assertNotIn(private, json.dumps(result))

    def test_consecutive_tag_only(self):
        self.args.varied_edits = False
        self.args.edit_order = "consecutive"
        result = bench.experiment(self.args, self.root)
        self.assertEqual(result["edit_mode"], "tag")
        self.assertEqual([s["order"] for s in result["schedule"] if s["phase"] == "edit"],
                         [["native"], ["native"], ["packed"], ["packed"]])

    def test_no_exchange_if_packer_verification_missing(self):
        self.fault = "unverified"
        with self.assertRaises(VerificationError):
            bench.experiment(self.args, self.root)
        self.assertNotIn("swap", self.events)

    def test_reject_staged_symlink(self):
        self.fault = "symlink"
        with self.assertRaises((OSError, VerificationError)):
            bench.experiment(self.args, self.root)
        self.assertNotIn("swap", self.events)

    def test_stale_dependency_keeps_original(self):
        self.fault = "stale"
        with self.assertRaisesRegex(VerificationError, "artifact reuse"):
            bench.experiment(self.args, self.root)
        self.assertIn("swap", self.events)
        self.assertNotIn("remove", self.events)

    def test_changed_identity_keeps_original_even_if_all_fresh(self):
        self.fault = "identity"
        with self.assertRaisesRegex(VerificationError, "artifact reuse"):
            bench.experiment(self.args, self.root)
        self.assertNotIn("remove", self.events)

    def test_fail_closed_when_rss_is_missing(self):
        self.fault = "rss"
        with self.assertRaisesRegex(VerificationError, "RSS"):
            bench.experiment(self.args, self.root)

    def test_wrong_executable_tag(self):
        self.fault = "wrong-tag"
        with self.assertRaisesRegex(VerificationError, "wrong executable"):
            bench.experiment(self.args, self.root)
