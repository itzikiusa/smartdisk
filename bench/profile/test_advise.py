"""Run against the opt-in macOS advisor on fresh APFS test files."""
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import unittest


@unittest.skipUnless(sys.platform == "darwin" and os.environ.get("SMARTDISK_ADVISE"),
                     "set SMARTDISK_ADVISE to the compiled APFS helper")
class AdviceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve(strict=True)
        self.folder = self.root / "debug"
        self.folder.mkdir(mode=0o700)
        self.a = self.folder / "a.rlib"
        self.data = bytes(range(256)) * 8192 + b"end"
        self.a.write_bytes(self.data)
        self.a.chmod(0o600)

    def invoke(self, rows, mib=1, fails=False):
        p = sp.run([os.environ["SMARTDISK_ADVISE"], self.root, str(mib)],
                   input=rows, capture_output=True)
        self.assertEqual(self.a.read_bytes(), self.data)
        if fails:
            self.assertEqual(p.returncode, 2, p.stdout)
            self.assertFalse(p.stdout)
            return
        self.assertEqual(p.returncode, 0, p.stderr)
        report = json.loads(p.stdout)
        self.assertEqual(report["errors"], 0)
        self.assertLessEqual(report["advised_bytes"], report["issued_bytes"])
        self.assertLessEqual(report["issued_bytes"], mib * 2**20)
        self.assertLessEqual(report["preflight_ns"], report["elapsed_ns"])
        return report

    def test_page_budget_charges_duplicates_and_clips_at_eof(self):
        tail = b"debug/a.rlib\t2097152\t4096\n"
        row = self.invoke(tail * 2)
        self.assertEqual((row["files"], row["ranges"], row["hints"]), (1, 2, 2))
        self.assertEqual(row["issued_bytes"], os.sysconf("SC_PAGESIZE") * 2)
        self.assertEqual(row["advised_bytes"], 6)
        row = self.invoke(b"debug/a.rlib\t1\t2097152\n" + tail)
        self.assertEqual(row["issued_bytes"], 2**20)
        self.assertEqual(row["hints"], 1)
        self.assertEqual(row["ranges"], 2)

    def test_bad_input_even_beyond_budget(self):
        prefix = b"debug/a.rlib\t0\t2097152\n"
        for bad in (b"", b"\0", b"\n", b"bad", b"debug/a.rlib\t-1\t1\n", b"debug/a.rlib\t1\t0\n",
                    b"debug/a.rlib\t2097155\t10\n", b"debug/a.rlib\t1\t9223372036854775807\n",
                    b"debug/missing.rlib\t1\t1\n", b"debug/a.so\t1\t1\n", b"../a.rlib\t0\t1\n",
                    b"/a.rlib\t0\t1\n", b"debug//a.rlib\t0\t1\n", b"debug/a.rlib\t0\t1\t1\n"):
            with self.subTest(bad=bad):
                self.invoke(prefix + bad if bad else b"", fails=True)
        for invalid in ("", 0, "1.5", 1025, "+1", -1):
            self.invoke(prefix, invalid, fails=True)

    def test_reject_aliases_and_shared_writable_files(self):
        link = self.folder / "b.rlib"
        link.symlink_to(self.a)
        self.invoke(b"debug/b.rlib\t0\t1\n", fails=True)
        link.unlink()
        os.link(self.a, link)
        self.invoke(b"debug/a.rlib\t0\t1\n", fails=True)
        link.unlink()
        self.a.chmod(0o666)
        self.invoke(b"debug/a.rlib\t0\t1\n", fails=True)
