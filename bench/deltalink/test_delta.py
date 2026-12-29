"""Exercise publication with mock Rust and patch processes inside private temporary roots."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "real"))
from delta import DeltaBinary
from deltalink import wrapper
from deltalink.wrapper import compile_native
from run import MAIN, GIB

SUFFIX = "-0123456789abcdef"


class DeltaTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="smart disk "))).resolve()
        self.helper = root / "patch"
        self.helper.write_bytes(b"mock patch")
        self.helper.chmod(0o700)
        self.args = SimpleNamespace(tool=None, jobs=2, edits=3, incremental=True, patch=self.helper,
                                    cargo=root / "cargo")
        self.trial = DeltaBinary(self.args, root)
        self.trial.wrapper = self.control
        self.trial.root.mkdir(parents=True)
        self.trial.src.mkdir()
        stack.enter_context(redirect_stderr(io.StringIO()))
        stack.enter_context(patch.dict(os.environ, dict(self.trial.env, CARGO_BIN_NAME="ottod"), clear=True))
        self.trial.snapshot("before")
        self.deps = self.trial.intermediate / "debug/deps"
        self.deps.mkdir(parents=True)
        self.public = self.trial.binary
        self.public.parent.mkdir()
        self.expected = self.deps / ("ottod" + SUFFIX)
        self.home = self.trial.intermediate / wrapper.MANAGED
        self.stage = self.trial.native
        self.payload = b"first"
        self.fault = None
        self.calls = []
        self.compile = stack.enter_context(patch.object(wrapper, "compile_native", side_effect=self.compiler))
        stack.enter_context(patch.object(wrapper.sp, "check_output", side_effect=self.helper_or_executable))
        stack.enter_context(patch("optional.shutil.disk_usage", return_value=SimpleNamespace(free=50 * GIB)))

    def control(self, action):
        output = io.StringIO()
        with redirect_stdout(output):
            wrapper.main([action, self.trial.target, self.trial.intermediate, "ottod"])
        return output.getvalue()

    def compiler(self, command, stage):
        self.assertEqual(stage.parent, self.stage)
        self.assertFalse(list(stage.iterdir()))
        source = stage / self.expected.name
        self.assertIn("--emit=dep-info,link=" + str(source), command)
        self.assertIn("argument with spaces", command)
        source.write_bytes(self.payload)
        source.chmod(0o700)
        self.expected.with_name(self.expected.name + ".d").write_text("dependency")
        if self.fault == "extra":
            (stage / "extra").touch()
        return (3 if self.fault == "compiler" else 0,
                dict(stage_ns=20, native_peak_bytes=len(self.payload), native_peak_allocated_bytes=4096))

    def helper_or_executable(self, args, **_kwargs):
        if args[0] == self.public:
            if args[1] == "prewarm-exec":
                return b""
            self.assertEqual(args[1], "smartdisk-benchmark")
            return self.public.read_bytes() + b"\n"
        helper, source, old, dest = args
        self.assertEqual(helper, self.helper)
        self.assertEqual(dest.parent.parent, self.home)
        self.assertFalse(os.path.lexists(dest))
        self.assertEqual(dest.parent.stat().st_mode & 0o777, 0o700)
        self.calls.append(old)
        prior = b"" if old == "-" else old.read_bytes()
        if old != "-":
            self.assertTrue(old.samefile(self.expected))
        if self.fault == "patch":
            dest.write_bytes(b"partial")
            raise subprocess.CalledProcessError(3, ["patch"])
        if self.fault == "symlink":
            dest.symlink_to(source)
        else:
            dest.write_bytes(source.read_bytes())
            dest.chmod(0o600 if self.fault == "mode" else 0o700)
        if self.fault == "post-sync":
            # The helper reports its successful pre-sync comparison. Simulate
            # a damaged last byte becoming visible only after sync.
            dest.write_bytes(self.payload[:-1] + bytes([self.payload[-1] ^ 1]))
        if self.fault == "public-swap":
            self.public.rename(self.public.with_name("previous"))
            self.public.write_bytes(prior)
            self.public.chmod(0o700)
        stats = dict.fromkeys(wrapper.PATCH_COUNTS, 1)
        stats.update(bytes=len(self.payload), old_bytes=len(prior), block_bytes=16384,
                     changed_bytes=len(self.payload), cloned=bool(prior), verified=self.fault != "rejected",
                     private_path=str(dest))
        return json.dumps(stats).encode()

    def invoke(self, suffix=SUFFIX, emit="dep-info,link", out=None):
        extra = ["-C", "extra-filename=" + suffix] if suffix is not None else []
        return wrapper.main(["mock-rustc", "--crate-name", "ottod", "--crate-type", "bin",
                             "--out-dir", str(out or self.deps), "--emit=" + emit, *extra, "argument with spaces"])

    def unit(self):
        os.environ["CARGO_PKG_NAME"] = "cli-package"
        self.deps = self.deps.parent / "build/cli-package" / SUFFIX[1:] / "out"
        self.deps.mkdir(parents=True)
        self.expected = self.deps / "ottod"

    def test_unit_layout_can_reuse_relink_and_reject_hash_change(self):
        self.unit()
        self.assertEqual(self.invoke(None), 0)
        os.link(self.expected, self.public)
        self.assertEqual(self.trial.verify_link(linked=True)["generation"], 1)
        self.assertEqual(self.trial.verify_link(linked=False)["generation"], 1)
        other = self.deps.parents[1] / "fedcba9876543210/out"
        other.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "changed Cargo output"):
            self.invoke(None, out=other)
        self.expected.unlink()
        self.payload = b"new"
        self.assertEqual(self.invoke(None), 0)
        self.public.unlink()
        os.link(self.expected, self.public)
        self.assertEqual(self.trial.verify_link(linked=True)["generation"], 2)
        self.assertEqual(self.public.read_bytes(), b"new")

    def test_reject_mixed_or_redirected_unit_layout_before_link(self):
        with self.assertRaises(ValueError):
            self.invoke(None)
        self.unit()
        with self.assertRaises(ValueError):
            self.invoke()
        for bad in ("tool", "cli-package/sub", "", ".."):
            with self.subTest(bad=bad), patch.dict(os.environ, CARGO_PKG_NAME=bad), self.assertRaises(ValueError):
                self.invoke(None)
        self.deps.rename(self.deps.with_name("foreign"))
        self.deps.symlink_to(self.deps.with_name("foreign"))
        with self.assertRaises(ValueError):
            self.invoke(None)
        self.compile.assert_not_called()

    def build(self, payload, *, copy=False):
        self.payload = payload
        self.assertEqual(self.invoke(), 0)
        # Only Cargo refreshes the public copy or hard link after rustc exits.
        if self.public.exists():
            self.public.unlink()
        if copy:
            self.public.write_bytes(self.expected.read_bytes())
            self.public.chmod(0o700)
        else:
            os.link(self.expected, self.public)
        return self.trial.verify_link(linked=True)

    def test_native_digest_is_per_generation_and_stays_out_of_reports(self):
        for index, tail in enumerate((b"first", b"other"), start=1):
            payload = b"x" * (1024 * 1024) + tail
            row = self.build(payload, copy=True)
            state = json.loads((self.home / "generation.json").read_text())
            self.assertEqual(state["generation"], index)
            self.assertEqual(state["native_sha256"], hashlib.sha256(payload).hexdigest())
            self.assertIs(type(row["delta"]["post_sync_verify_ns"]), int)
            self.assertGreaterEqual(row["delta"]["post_sync_verify_ns"], 0)
            self.assertEqual(row["delta"]["verify_ns"], 1)
            report = json.dumps(self.trial.publications)
            self.assertNotIn(state["native_sha256"], report)
            self.assertNotIn(str(self.stage), report)

    def test_post_sync_damage_preserves_previous_generation_and_blocks_retry(self):
        self.build(b"old", copy=True)
        state = self.home / "generation.json"
        before = state.read_bytes()
        self.payload = b"new"
        self.fault = "post-sync"
        with self.assertRaisesRegex(ValueError, "post-sync verification failed, private stage retained"):
            self.invoke()
        self.assertEqual(state.read_bytes(), before)
        self.assertEqual(self.public.read_bytes(), b"old")
        self.assertEqual(self.expected.read_bytes(), b"old")
        self.assertFalse((self.home / "2").exists())
        self.assertFalse(list(self.stage.iterdir()))
        rejected = self.home / "failed-stage"
        self.assertEqual(rejected.stat().st_mode & 0o777, 0o700)
        self.assertEqual((rejected / "candidate").read_bytes(), b"nev")
        self.assertEqual((rejected / "candidate").stat().st_nlink, 1)
        with self.assertRaisesRegex(ValueError, "failed stage retained"):
            self.invoke()
        self.assertEqual(self.compile.call_count, 2)

    def test_redirected_failure_is_never_adopted_or_retained(self):
        other = self.trial.work / "unrelated"
        other.write_bytes(b"preserve")

        def replace_before_failure(_native, stage, _label):
            stage.unlink()
            stage.symlink_to(other)
            raise OSError("changed stage")

        with patch.object(wrapper, "verified_digest", side_effect=replace_before_failure):
            with self.assertRaisesRegex(ValueError, "could not safely retain"):
                self.invoke()
        self.assertFalse((self.home / "failed-stage").exists())
        self.assertFalse(self.expected.exists())
        self.assertEqual(other.read_bytes(), b"preserve")
        self.assertEqual(other.stat().st_nlink, 1)

    def overwrite_preserving_mtime(self, path, data):
        before = path.stat()
        self.assertEqual(len(data), before.st_size)
        path.write_bytes(data)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    def test_equal_damage_in_private_and_distinct_public_copy_before_first_verify(self):
        self.assertEqual(self.invoke(), 0)
        state = self.home / "generation.json"
        before = state.read_bytes()
        self.overwrite_preserving_mtime(self.expected, b"stale")
        self.public.write_bytes(b"stale")
        self.public.chmod(0o700)
        for action in ("--verify", "--verify-cargo"):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "differs from the native candidate"):
                self.control(action)
        self.assertEqual(state.read_bytes(), before)
        self.assertEqual(self.public.read_bytes(), b"stale")
        self.assertEqual((self.home / "1").read_bytes(), b"stale")
        with self.assertRaisesRegex(ValueError, "has not been verified"):
            self.invoke()

    def test_shared_inode_corruption_is_checked_against_native_bytes_on_every_verify(self):
        self.build(b"right")
        self.assertTrue(self.public.samefile(self.expected))
        self.overwrite_preserving_mtime(self.expected, b"wrong")
        for action in ("--verify", "--verify-cargo"):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "differs from the native candidate"):
                self.control(action)

    def test_refreshed_public_clone_cannot_legitimize_damaged_private_bytes(self):
        self.build(b"right", copy=True)
        state = self.home / "generation.json"
        before = state.read_bytes()
        st = self.public.stat()
        self.public.rename(self.public.with_name("previous"))
        self.public.write_bytes(b"wrong")
        self.public.chmod(st.st_mode & 0o777)
        os.utime(self.public, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.overwrite_preserving_mtime(self.expected, b"wrong")
        with self.assertRaisesRegex(ValueError, "differs from the native candidate"):
            self.control("--verify-cargo")
        self.assertEqual(state.read_bytes(), before)

    def test_missing_or_invalid_native_digest_requires_a_new_trial(self):
        self.build(b"valid")
        state = self.home / "generation.json"
        metadata = json.loads(state.read_text())
        del metadata["native_sha256"]
        for override in ({}, {"native_sha256": 42}, {"native_sha256": "a" * 63}, {"native_sha256": "x" * 64}):
            state.write_text(json.dumps(dict(metadata, **override)))
            with self.subTest(override=override), self.assertRaisesRegex(ValueError, "invalid native digest"):
                self.control("--verify")
        state.write_text(json.dumps(dict(metadata, native_sha256="0" * 64)))
        with self.assertRaisesRegex(ValueError, "differs from the native candidate"):
            self.control("--verify")

    def test_cargo_public_copy_counts_separately_and_survives_reuse(self):
        row = self.build(b"one", copy=True)
        self.assertFalse(row["same_inode"])
        self.assertEqual(row["public_bytes"], 3)
        self.assertEqual(row["public_allocated_bytes"], self.public.stat().st_blocks * 512)
        self.assertEqual(self.public.stat().st_nlink, 1)
        self.assertEqual(self.expected.stat().st_nlink, 2)
        self.assertEqual(self.trial.verify_link(linked=False)["generation"], 1)
        first = self.public.stat()
        self.expected.unlink()
        self.payload = b"two"
        self.assertEqual(self.invoke(), 0)
        self.assertTrue(os.path.samestat(first, self.public.stat()))
        self.assertEqual(self.public.read_bytes(), b"one")
        self.assertEqual(self.expected.read_bytes(), b"two")
        with self.assertRaisesRegex(ValueError, "bytes differ"):
            self.trial.verify_link(linked=True)
        with self.assertRaisesRegex(ValueError, "has not been verified"):
            self.invoke()
        self.public.write_bytes(b"two")
        row = self.trial.verify_link(linked=True)
        self.assertEqual(row["generation"], 2)
        self.assertFalse(row["same_inode"])
        self.assertEqual(self.trial.verify_link(linked=False)["public_bytes"], 3)

    def test_replacement_copy_with_identical_bytes_is_refused_before_compiling(self):
        self.build(b"same", copy=True)
        self.public.rename(self.public.with_name("original"))
        self.public.write_bytes(b"same")
        self.public.chmod(0o700)
        with self.assertRaisesRegex(ValueError, "changed public output"):
            self.invoke()
        with self.assertRaisesRegex(ValueError, "changed public output"):
            self.control("--verify")
        self.assertEqual(self.compile.call_count, 1)

    def test_fresh_cargo_copy_must_preserve_all_bytes_and_metadata(self):
        self.build(b"same", copy=True)
        before = self.public.stat()
        self.public.rename(self.public.with_name("previous"))
        self.public.write_bytes(b"else")
        self.public.chmod(before.st_mode & 0o777)
        os.utime(self.public, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, "bytes differ"):
            self.control("--verify-cargo")
        self.public.write_bytes(b"same")
        os.utime(self.public, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.control("--verify-cargo")
        self.control("--verify")

    def test_distinct_copy_pins_change_time_even_if_mtime_is_restored(self):
        self.build(b"same", copy=True)
        before = self.public.stat()
        self.public.write_bytes(b"else")
        os.utime(self.public, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.assertRaisesRegex(ValueError, "changed public output"):
            self.invoke()
        self.assertEqual(self.public.read_bytes(), b"else")
        self.assertEqual(self.compile.call_count, 1)

    def test_public_replacement_during_patch_blocks_publication(self):
        self.build(b"one", copy=True)
        self.fault = "public-swap"
        self.payload = b"two"
        with self.assertRaisesRegex(ValueError, "changed public output"):
            self.invoke()
        self.assertEqual(self.expected.read_bytes(), b"one")
        self.assertEqual(self.public.read_bytes(), b"one")
        self.assertFalse((self.home / "2").exists())

    def test_absent_public_path_is_left_to_cargo(self):
        self.build(b"one", copy=True)
        self.public.unlink()
        self.payload = b"two"
        self.assertEqual(self.invoke(), 0)
        self.assertFalse(os.path.lexists(self.public))
        with self.assertRaisesRegex(ValueError, "missing public executable"):
            self.control("--verify")

    def test_distinct_public_copy_must_be_a_single_owned_regular_file(self):
        self.assertEqual(self.invoke(), 0)
        self.public.symlink_to(self.expected)
        with self.assertRaises(ValueError):
            self.control("--verify")
        self.public.unlink()
        self.public.write_bytes(self.payload)
        self.public.chmod(0o700)
        os.link(self.public, self.public.with_name("other"))
        with self.assertRaises(ValueError):
            self.control("--verify")

    def test_seed_reuse_relink_and_clean_scratch(self):
        row = self.build(b"one")
        self.assertEqual(row["generation"], 1)
        self.assertFalse(row["delta"]["cloned"])
        self.assertEqual(row["delta"]["changed_bytes"], 3)
        self.assertEqual(self.trial.verify_link(linked=False)["generation"], 1)
        original = self.expected.stat().st_ino
        self.expected.unlink()
        row = self.build(b"second")
        self.assertEqual(self.calls, ["-", self.home / "1"])
        self.assertTrue(row["same_inode"] and row["delta"]["cloned"])
        self.assertEqual(row["delta"]["old_bytes"], 3)
        self.assertEqual(self.public.read_bytes(), b"second")
        self.assertNotEqual(original, self.public.stat().st_ino)
        self.assertEqual(self.public.stat().st_nlink, 3)
        self.assertFalse((self.home / "1").exists())
        self.assertFalse(list(self.stage.iterdir()))
        self.assertNotIn(str(self.trial.work), json.dumps(self.trial.publications))
        self.assertNotIn("sha256", json.dumps(self.trial.publications))
        self.assertEqual(self.trial.scratch_summary(),
                         dict(native_final_bytes=0, native_peak_bytes=6, native_peak_allocated_bytes=4096))
        self.assertFalse(self.stage.exists())

    def test_failures_retain_previous_generation_and_recover(self):
        self.build(b"baseline")
        self.payload = b"changed"
        for fault in ["compiler", "patch", "rejected", "extra", "mode", "symlink"]:
            with self.subTest(fault=fault):
                self.fault = fault
                self.expected.unlink()
                if fault == "compiler":
                    self.assertEqual(self.invoke(), 3)
                else:
                    with self.assertRaises((subprocess.CalledProcessError, ValueError)):
                        self.invoke()
                self.assertEqual(self.trial.verify_link(linked=False)["generation"], 1)
                self.assertEqual(self.public.read_bytes(), b"baseline")
                self.assertFalse(list(self.stage.iterdir()))
                self.assertFalse(list(self.home.glob("publish-*")))
        self.fault = None
        self.assertEqual(self.build(b"recovery")["generation"], 2)

    def test_state_publication_failure_rolls_back_only_our_new_inode(self):
        self.build(b"first")
        self.payload = b"changed"
        replace = os.replace

        def fail_manifest(source, dest):
            if dest == self.home / "generation.json":
                raise OSError("manifest write failed")
            replace(source, dest)

        with patch.object(wrapper.os, "replace", side_effect=fail_manifest):
            with self.assertRaisesRegex(OSError, "manifest write failed"):
                self.invoke()
        self.assertEqual(self.public.read_bytes(), b"first")
        self.assertEqual(self.trial.verify_link(linked=False)["generation"], 1)
        self.assertFalse((self.home / "2").exists())

    def test_unmanaged_files_or_links_are_never_replaced(self):
        other = self.trial.work / "unrelated"
        other.write_bytes(b"keep")
        for path in (self.expected, self.public, self.deps / (self.expected.name + ".d")):
            with self.subTest(path=path.name):
                path.symlink_to(other)
                with self.assertRaises(ValueError):
                    self.invoke()
                self.assertEqual(other.read_bytes(), b"keep")
                self.assertTrue(path.is_symlink())
                path.unlink()
        self.compile.assert_not_called()
        self.build(b"old")
        self.expected.unlink()
        self.expected.write_bytes(b"foreign")
        with self.assertRaises(ValueError):
            self.invoke()
        self.assertEqual(self.expected.read_bytes(), b"foreign")
        self.assertEqual(self.public.read_bytes(), b"old")

    def test_foreign_owner_and_changed_layout_refused(self):
        with self.assertRaises(ValueError):
            self.control("--init")
        for kwargs in (dict(emit="link"), dict(out=self.trial.target), dict(suffix="-../file")):
            with self.assertRaises(ValueError):
                self.invoke(**kwargs)
        self.compile.assert_not_called()
        self.build(b"old")
        with self.assertRaises(ValueError):
            self.invoke(suffix="-fedcba9876543210")
        self.stage.rename(self.stage.with_name("old-scratch"))
        self.stage.mkdir(mode=0o700)
        with self.assertRaises(ValueError):
            self.invoke()
        self.assertEqual(self.public.read_bytes(), b"old")

    def test_replaced_dependency_output_is_refused_before_the_compiler_can_write(self):
        self.build(b"first")
        dep = self.expected.with_name(self.expected.name + ".d")
        dep.rename(dep.with_name("original.d"))
        dep.write_bytes(b"unrelated")
        with self.assertRaisesRegex(ValueError, "unmanaged dependency output"):
            self.invoke()
        self.assertEqual(self.compile.call_count, 1)
        self.assertEqual(dep.read_bytes(), b"unrelated")
        self.assertEqual(self.public.read_bytes(), b"first")

    def test_relaxed_permissions_block_publication(self):
        self.stage.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "private"):
            self.invoke()
        self.compile.assert_not_called()

    def test_cargo_copies_stale_outputs_and_leaked_scratch_are_refused(self):
        self.build(b"old")
        self.public.unlink()
        self.public.write_bytes(b"old")
        with self.assertRaises(ValueError):
            self.trial.verify_link(linked=False)
        self.public.unlink()
        os.link(self.expected, self.public)
        (self.stage / "leftover").touch()
        with self.assertRaises(ValueError):
            self.trial.verify_link(linked=False)

    def test_full_remount_check_exercises_reuse_edit_warm_and_restore(self):
        self.build(b"base")
        self.trial.original = MAIN + "\n}\n"
        self.trial.entry.parent.mkdir(parents=True)
        self.trial.entry.write_text(self.trial.original)
        self.trial.log.touch()

        def probe(*, fresh):
            if not fresh:
                self.payload = b"base" if self.trial.entry.read_text() == self.trial.original else b"edit-3"
                self.assertEqual(self.invoke(), 0)
                self.public.unlink()
                os.link(self.expected, self.public)
            return 1

        self.trial.cargo_probe = probe
        # The mock compiler emits the revision tag as plain bytes. Record what
        # would be submitted to codesign at each step of a real remount.
        checked = []
        with patch.object(self.trial, "check_signature", side_effect=lambda: checked.append(self.public.read_bytes())):
            self.trial.check_reopen()
        self.assertEqual(checked, [b"base", b"base", b"edit-3", b"edit-3", b"base"])
        rows = self.trial.samples[1:]
        self.assertEqual([r["phase"] for r in rows],
                         ["reopen-reuse", "reopen-edit", "reopen-warm", "reopen-restore"])
        self.assertEqual([r["generation"] for r in rows], [1, 2, 2, 3])
        self.assertEqual(self.trial.entry.read_text(), self.trial.original)
        self.assertEqual(self.public.read_bytes(), b"base")
        self.assertFalse(list(self.stage.iterdir()))

    def test_reopened_signature_failure_stops_before_running_the_binary_or_cargo(self):
        self.build(b"base")
        with patch.object(self.trial, "check_signature", side_effect=subprocess.CalledProcessError(1, ["codesign"])), \
                patch.object(self.trial, "cargo_probe") as probe, patch.object(wrapper.sp, "check_output") as execute:
            with self.assertRaises(subprocess.CalledProcessError):
                self.trial.check_reopen()
        probe.assert_not_called()
        execute.assert_not_called()
        self.assertEqual(self.public.read_bytes(), b"base")

    def test_reject_false_patch_counts(self):
        row = self.build(b"first")["delta"]
        for bad in [dict(bytes=-1), dict(old_bytes=1), dict(cloned=True), dict(verified=1),
                    dict(stage_ns="secret"), dict(changed_bytes=4), dict(native_final_bytes=5),
                    dict(block_bytes=0)]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wrapper.counters(dict(row, **bad), 5, 0, published=True)

    def test_scratch_accounting_samples_linker_temporary(self):
        staged = self.stage / "temporary"
        staged.write_bytes(b"temporary")
        with patch.object(wrapper.sp, "Popen") as popen:
            child = popen.return_value.__enter__.return_value
            child.poll.side_effect = [None, 0]
            child.returncode = 0
            child.wait.side_effect = lambda **_kw: staged.unlink()
            self.assertEqual(compile_native(["mock"], self.stage)[1]["native_peak_bytes"], 9)


if __name__ == "__main__":
    unittest.main()
