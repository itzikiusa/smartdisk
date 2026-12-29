"""Split-layout contract tests. Cargo, executable probes and mounts are all mocked."""
from contextlib import ExitStack, redirect_stderr
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import optional
import smoke
from workloads import VerificationError


def linked(generation, **changes):
    metadata = dict(verified=True, generation=generation, same_inode=False, binary_bytes=123,
                    suffix="-0123456789abcdef", sha256=f"{generation:064x}")
    return json.dumps(dict(metadata, **changes)).encode()


def cargo(fresh, error=None):
    if error:
        event = dict(reason="compiler-message", message=dict(level="error", message=error))
    else:
        event = dict(reason="compiler-artifact", fresh=fresh, executable="/private/target/debug/ottod",
                     target=dict(name="ottod", kind=["bin"]))
    done = dict(reason="build-finished", success=not error)
    output = "\n".join(map(json.dumps, (event, done))).encode()
    return SimpleNamespace(returncode=101 if error else 0, stdout=output)


class SplitTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        args = SimpleNamespace(tool=root / "tool", cargo=root / "cargo", jobs=2, incremental=True)
        self.trial = optional.NativeBinary(args, root)
        self.trial.volume = Mock()
        self.trial.snapshot = Mock()
        self.trial.wrapper = Mock()
        self.trial.check_signature = Mock()
        self.trial.compile_logged = Mock(return_value=5000)
        stack.enter_context(redirect_stderr(io.StringIO()))
        stack.enter_context(patch.object(optional, "check_online"))
        stack.enter_context(patch.object(optional.shutil, "disk_usage",
                                        return_value=SimpleNamespace(free=50 * optional.GIB)))
        self.run_cargo = stack.enter_context(patch.object(optional.sp, "run"))
        self.execute = stack.enter_context(patch.object(optional.sp, "check_output"))
        self.clock = stack.enter_context(patch.object(optional.time, "perf_counter"))
        self.clock.side_effect = [n / 4 for n in range(100)]

    def test_cargo_and_wrapper_times_stay_separate(self):
        self.trial.wrapper.side_effect = [linked(1), linked(2), linked(2)]
        self.trial.tool = None
        self.trial.binary.parent.mkdir(parents=True)
        self.trial.binary.write_bytes(b"example")
        self.execute.return_value = b""
        for phase in ("cold", "edit", "warm"):
            self.trial.build(phase)
            row = self.trial.samples[-1]
            self.assertEqual(row["seconds"], .25)
            self.assertEqual(row["wrapper_verify_seconds"], .25)
            self.assertFalse(row["same_inode"])
        self.assertEqual([r["generation"] for r in self.trial.samples], [1, 2, 2])

    def test_bad_generation_prevents_execution(self):
        self.trial.tool = None
        self.trial.wrapper.return_value = linked(2)
        with self.assertRaises(VerificationError):
            self.trial.build("cold")
        self.execute.assert_not_called()

    def test_reopen_requires_reuse_and_probes_before_and_after_cargo(self):
        self.trial.previous = json.loads(linked(3))
        self.trial.wrapper.return_value = linked(3)
        self.execute.return_value = b""
        self.run_cargo.return_value = cargo(True)
        self.clock.side_effect = [1, 2, 3, 5, 6, 9]
        self.trial.check_reopen()
        self.assertEqual(self.execute.call_count, 2)
        self.assertEqual(self.trial.check_signature.call_count, 2)
        self.assertEqual(self.trial.samples, [dict(phase="reopen-reuse", seconds=2, fresh=True,
                         verified=True, before_wrapper_verify_seconds=1, wrapper_verify_seconds=3,
                         generation=3, same_inode=False)])
        self.assertIn("--locked", self.run_cargo.call_args.args[0])
        self.assertNotIn("/private", json.dumps(self.trial.samples))

    def test_changed_reattached_output_fails_before_running_it_or_cargo(self):
        self.trial.previous = json.loads(linked(3))
        self.trial.wrapper.return_value = linked(3, sha256="f" * 64)
        with self.assertRaises(VerificationError):
            self.trial.check_reopen()
        self.execute.assert_not_called()
        self.run_cargo.assert_not_called()

    def test_reopen_rejects_a_recompile_or_a_changed_binary(self):
        for fresh, result in ((False, linked(3)), (True, linked(4)), (True, linked(3, verified=False))):
            with self.subTest(fresh=fresh, result=result):
                self.trial.previous = json.loads(linked(3))
                self.trial.wrapper.side_effect = [linked(3), result]
                self.execute.return_value = b""
                self.run_cargo.return_value = cargo(fresh)
                with self.assertRaises(VerificationError):
                    self.trial.check_reopen()
        self.assertFalse(self.trial.samples)

    def exercise(self, *, changed=None, tag="fourth", final_fresh=True):
        reports = [linked(n) for n in (1, 1, 2, 2, 3, 3, 3, 3, 4, 4)]
        if changed:
            reports[8] = changed
        self.trial.wrapper.side_effect = reports
        tags = ("first", "first", "second", "second", "third", "third", "third", "third", tag, "fourth")
        self.execute.side_effect = [s + "\n" for s in tags]
        self.run_cargo.side_effect = [cargo(False), cargo(True), cargo(False), cargo(False, "invalid edit"),
                                      cargo(False), cargo(True), cargo(True), cargo(False), cargo(final_fresh)]
        return smoke.exercise(self.trial)

    def test_smoke_reuses_then_edits_and_reuses_the_remounted_cache(self):
        report = self.exercise()
        self.assertEqual(self.trial.check_signature.call_count, 10)
        self.assertEqual(report, dict(verified=True, generations=[1, 1, 2, 2, 3, 3],
                                      post_remount_generations=[3, 4, 4], same_inode=False))
        calls = [c.args[0] for c in self.run_cargo.call_args_list]
        self.assertEqual(["--locked" in cmd for cmd in calls], [False] + [True] * 8)
        self.assertTrue(all("--offline" in cmd and "--message-format=json" in cmd for cmd in calls))
        self.assertEqual([c.args[0] for c in self.trial.volume.call_args_list],
                         ["create", "mount", "eject", "verify", "mount", "eject", "verify"])
        self.assertIn('println!("fourth")', (self.trial.src / "src/main.rs").read_text())

    def test_smoke_rejects_relink_with_stale_bytes(self):
        with self.assertRaises(VerificationError):
            self.exercise(changed=linked(4, sha256=f"{3:064x}"))
        self.trial.volume.assert_called_with("eject")

    def test_smoke_requires_exactly_one_link_for_edit_after_remount(self):
        with self.assertRaises(VerificationError):
            self.exercise(changed=linked(5))
        self.trial.volume.assert_called_with("eject")

    def test_smoke_ejects_on_remount_validation_error(self):
        self.trial.volume.side_effect = [None, None, None, None, VerificationError("bad mount"), None]
        with self.assertRaisesRegex(VerificationError, "bad mount"):
            self.exercise()
        self.trial.volume.assert_called_with("eject")
        self.assertEqual(self.run_cargo.call_count, 6)

    def test_smoke_rejects_stale_running_executable(self):
        with self.assertRaises(VerificationError):
            self.exercise(tag="third")
        self.trial.volume.assert_called_with("eject")

    def test_smoke_rejects_final_cache_miss(self):
        with self.assertRaises(VerificationError):
            self.exercise(final_fresh=False)
        self.trial.volume.assert_called_with("eject")
