from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from run import Build, MAIN, revision, tree
from feedback import validate
from workloads import VerificationError


class ProjectTests(unittest.TestCase):
    def test_wait4_collects_one_commands_rss_and_preserves_status(self):
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryFile() as log:
            builder = SimpleNamespace(src=Path(folder), env=dict(os.environ))
            def run(code):
                return Build.compile_logged(builder, [sys.executable, "-I", "-B", "-c", code], log)
            peak = run("print(len(bytearray(8 * 1024**2)))")
            self.assertGreater(peak, 0)
            log.seek(0)
            self.assertEqual(log.read(), b"8388608\n")
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                run("raise SystemExit(41)")
            self.assertEqual(raised.exception.returncode, 41)
            self.assertGreater(run("pass"), 0)

    def test_diagnostics_must_refer_to_the_current_failed_edit(self):
        event = dict(reason="compiler-message", message=dict(level="error", message="edit-2"))
        done = dict(reason="build-finished", success=False)
        output = "\n".join(map(json.dumps, [event, done]))
        validate(output, 101, False, "edit-2")
        for code, error in [(101, "edit-1"), (0, "edit-2"), (101, None)]:
            with self.assertRaises(VerificationError):
                validate(output, code, False, error)

    def test_check_must_distinguish_reused_and_rechecked_outputs(self):
        event = dict(reason="compiler-artifact", target=dict(name="ottod", kind=["bin"]), fresh=True)
        done = dict(reason="build-finished", success=True)
        output = "\n".join(map(json.dumps, [event, done]))
        validate(output, 0, True)
        for text, fresh in ((output, False), (json.dumps(done), True), (json.dumps(event), True)):
            with self.assertRaises(VerificationError):
                validate(text, 0, fresh)

    def test_edits_only_on_a_known_entrypoint(self):
        text = revision(MAIN + "\n}", "edit-2")
        self.assertIn('println!("edit-2")', text)
        self.assertEqual(text.count(MAIN), 1)
        for src, tag in (("", "edit-1"), (MAIN * 2, "edit-1"), (MAIN, "x")):
            with self.assertRaises(VerificationError):
                revision(src, tag)

    def test_manifest_detects_bytes_permissions_and_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            p = work / "target"
            p.mkdir()
            binary = p / "file"
            binary.write_bytes(b"x")
            states = [tree(work, True)]
            binary.write_bytes(b"z")
            states.append(tree(work, True))
            binary.chmod(0o700)
            states.append(tree(work, True))
            binary.rename(p / "other")
            states.append(tree(work, True))
            self.assertEqual(len({row["sha256"] for row in states}), 4)
            self.assertEqual({row["logical_bytes"] for row in states}, {1})
