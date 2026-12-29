"""Wrapper contract checks with a stand-in for rustc. No volume or compiler required."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent
HASH = "-0123456789abcdef"
DRIVER = """
import pathlib, sys
assert sys.argv[-1] == 'argument with spaces'
emits = [a for a in sys.argv if a.startswith('--emit=dep-info,link=')]
assert len(emits) == 1
stage = pathlib.Path(emits[0].split('=', 2)[2])
assert not stage.exists() and not stage.is_symlink()
stage.write_bytes(sys.argv[1].encode())
stage.chmod(0o700)
deps = pathlib.Path(sys.argv[sys.argv.index('--out-dir') + 1])
(deps / (stage.name + '.d')).write_text('dependency')
sys.exit(int(sys.argv[2]))
"""


class HotlinkTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="smart disk ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.target = self.root / "target"
        self.build = self.root / "intermediates"
        self.deps = self.build / "debug/deps"
        self.hashed = self.deps / ("example" + HASH)
        self.binary = self.target / "debug/example"
        self.env = dict(PATH=os.environ["PATH"], CARGO_TARGET_DIR=str(self.target),
                        CARGO_BUILD_BUILD_DIR=str(self.build), CARGO_BIN_NAME="example",
                        SMARTDISK_HOTLINK_BIN="example")
        self.control("--init")
        self.deps.mkdir(parents=True)
        self.binary.parent.mkdir()

    def call(self, command, status=0):
        result = subprocess.run(command, env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, status, result.stderr)
        return result.stdout

    def control(self, action, status=0):
        return self.call([sys.executable, "-B", ROOT / "wrapper.py", action,
                          self.target, self.build, "example"], status)

    def compile(self, contents, result=0, status=0, suffix=HASH):
        extra = ["-C", "extra-filename=" + suffix] if suffix is not None else []
        self.call([ROOT / "wrapper.sh", sys.executable, "-B", "-c", DRIVER, contents,
                   str(result), "--crate-name", "example", "--crate-type", "bin",
                   "--emit=dep-info,link", *extra,
                   "--out-dir", self.deps, "argument with spaces"], status)

    def test_unit_output_directory_layout(self):
        self.env["CARGO_PKG_NAME"] = "example-package"
        self.deps = self.build / "debug/build/example-package" / HASH[1:] / "out"
        self.deps.mkdir(parents=True)
        self.hashed = self.deps / "example"
        self.compile("extra tag", status=2)
        self.compile("first", suffix=None)
        shutil.copy2(self.hashed, self.binary)
        original = json.loads(self.control("--verify"))
        self.assertEqual((original["generation"], original["suffix"]), (1, ""))
        self.hashed.unlink()
        self.compile("refused", result=23, status=23, suffix=None)
        self.assertEqual(original, json.loads(self.control("--verify")))
        self.compile("second", suffix=None)
        shutil.copy2(self.hashed, self.binary)
        self.assertEqual(json.loads(self.control("--verify"))["generation"], 2)

    def test_relink_error_recovery_and_stale_copy(self):
        self.compile("first")
        shutil.copy2(self.hashed, self.binary)
        original = json.loads(self.control("--verify"))
        self.assertEqual(original["sha256"], hashlib.sha256(b"first").hexdigest())
        self.assertEqual(original["generation"], 1)
        self.assertFalse(original["same_inode"])
        # Simulate Cargo removing the previous hashed name before rustc runs.
        self.hashed.unlink()
        self.compile("unsuccessful", result=23, status=23)
        self.assertEqual(json.loads(self.control("--verify")), original)
        self.compile("second")
        self.control("--verify", status=2)
        shutil.copy2(self.hashed, self.binary)
        current = json.loads(self.control("--verify"))
        self.assertEqual(current["generation"], 2)
        self.assertNotEqual(current["sha256"], original["sha256"])
        self.assertEqual(len(list(self.hashed.resolve().parent.iterdir())), 3)
        self.compile("other hash", status=2, suffix="-abcdef0123456789")
        self.assertEqual(json.loads(self.control("--verify")), current)

    def test_refuse_foreign_or_dangling_links(self):
        unrelated = self.root / "other"
        self.hashed.symlink_to(unrelated)
        self.compile("refused", status=2)
        self.assertFalse(unrelated.exists())
        unrelated.write_bytes(b"keep")
        self.compile("refused", status=2)
        self.assertEqual(unrelated.read_bytes(), b"keep")
        self.control("--init", status=2)

    def test_other_workspace_members_bypass_the_wrapper(self):
        self.env["CARGO_BIN_NAME"] = "another"
        text = self.call([ROOT / "wrapper.sh", sys.executable, "-c", "print('unmodified')"])
        self.assertEqual(text.strip(), "unmodified")
        self.assertFalse(self.hashed.exists())

    def test_refuse_redirected_public_and_dependency_outputs(self):
        self.compile("first")
        original = self.hashed.read_bytes()
        external = self.root / "external"
        self.binary.symlink_to(external)
        self.compile("refused", status=2)
        self.assertFalse(external.exists())
        self.binary.unlink()
        os.link(self.hashed.with_suffix(".d"), external)
        self.compile("refused", status=2)
        self.assertEqual(external.read_text(), "dependency")
        self.assertEqual(self.hashed.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
