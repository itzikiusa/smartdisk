"""Offline checks plus an opt-in, synthetic native APFS run with the compiled reader."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

import run


class LiveReadTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.path = Path(scratch.name).resolve() / "synthetic data"

    def test_short_final_region(self):
        self.path.write_bytes(b"x" * (run.STRIDE + 1))
        source = run.relink.Input(self.path)
        with source.opened():
            digest, distinct = run.sample_reference(source)
            self.assertEqual(distinct, 2)
            self.assertEqual(digest, hashlib.sha256(b"x" * run.SAMPLES).hexdigest())

    def test_protocol_checks_size_stage_and_hash(self):
        line = b"random 123 456 7 8 9000 7 300 abc\n"
        result = run.parse(line, "random", 123, "abc")
        self.assertEqual(result["p95_ns"], 300)
        for invalid in (line[:-1], line.replace(b"random", b"full"), line.replace(b"123", b"124"),
                        line.replace(b"abc", b"abd"), line.replace(b"300", b"2")):
            with self.assertRaises(run.InvalidCorpus):
                run.parse(invalid, "random", 123, "abc")

    def test_after_close_corruption_is_detected(self):
        self.path.write_bytes(bytes(range(256)) * 100)
        source = run.relink.Input(self.path)
        with source.opened(), run.relink.destination(self.path.parent, None) as (folder, _, _):
            fixture = (source, *run.copy_input(folder, "payload", source))
            run.compare(folder, "payload", fixture)
            copied = self.path.parent / "result" / "payload"
            copied.chmod(0o600)
            with copied.open("r+b") as out:
                out.seek(4096)
                out.write(b"x")
            with self.assertRaisesRegex(run.InvalidCorpus, "differs"):
                run.compare(folder, "payload", fixture)

    @unittest.skipUnless(sys.platform == "darwin" and os.environ.get("SMARTDISK_LIVE_READER"),
                         "set SMARTDISK_LIVE_READER to the compiled C reader for the native smoke test")
    def test_native_reader(self):
        self.path.write_bytes(bytes(range(256)) * 4096 + b"partial tail")
        reader = Path(os.environ["SMARTDISK_LIVE_READER"]).resolve(strict=True)
        args = argparse.Namespace(file=self.path, reader=reader, tool=None, independent_scan=True,
                                  scratch=Path(tempfile.gettempdir()).resolve())
        report = run.run(args)
        self.assertTrue(report["verified"], report)
        self.assertEqual(tuple(report["samples"]), run.STAGES)
        self.assertEqual(tuple(report["independent"]["samples"]), run.SCAN_STAGES)
        self.assertGreater(report["independent"]["samples"]["full"]["reader"]["mib_per_s"], 0)
        self.assertEqual(report["first_access"], "after_reopen")
        self.assertNotIn(str(self.path), json.dumps(report))
        self.assertEqual(self.path.read_bytes(), bytes(range(256)) * 4096 + b"partial tail")


if __name__ == "__main__":
    unittest.main()
