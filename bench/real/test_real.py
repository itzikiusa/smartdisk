from pathlib import Path
import tempfile
import unittest
from run import MAIN, revision, tree
from workloads import VerificationError


class ProjectTests(unittest.TestCase):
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
