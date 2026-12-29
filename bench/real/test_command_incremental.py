"""Reject misleading placement evidence before comparing build times."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from commands import Command
from workloads import VerificationError


class IncrementalPlacement(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.run_case = object.__new__(Command)
        root = self.run_case.work = Path(temp.name).resolve()
        self.run_case.native = root / "native"
        self.run_case.cache = root / "volume"
        self.session = self.run_case.native / "incremental/ottod-abcd/s-session"
        self.session.mkdir(parents=True)
        self.graph = self.session / "dep-graph.bin"
        self.query = self.session / "query-cache.bin"
        self.graph.write_bytes(b"graph")
        self.query.write_bytes(b"query cache")
        self.deps = self.run_case.cache / "intermediates/debug/incremental"
        (self.deps / "dependency-hash").mkdir(parents=True)

    def test_measures_only_selected_compiler_files(self):
        (self.session / "extra").write_bytes(b"excluded")
        self.assertEqual(self.run_case.incremental_files(), 16)

    def test_rejects_second_cache_even_if_primary_is_valid(self):
        (self.deps / "ottod-1234").mkdir()
        with self.assertRaisesRegex(VerificationError, "on SmartDisk"):
            self.run_case.incremental_files()

    def test_rejects_missing_empty_or_redirected_evidence(self):
        self.query.write_bytes(b"")
        with self.assertRaisesRegex(VerificationError, "invalid native"):
            self.run_case.incremental_files()
        self.query.unlink()
        self.query.symlink_to(self.graph)
        with self.assertRaisesRegex(VerificationError, "invalid native"):
            self.run_case.incremental_files()
        self.graph.unlink()
        with self.assertRaisesRegex(VerificationError, "dependency graph"):
            self.run_case.incremental_files()


if __name__ == "__main__":
    unittest.main()
