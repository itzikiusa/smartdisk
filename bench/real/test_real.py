from pathlib import Path
import json
import tempfile
import unittest
from run import MAIN, revision, tree
from feedback import validate
from workloads import VerificationError


class ProjectTests(unittest.TestCase):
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
