"""Reject misleading placement evidence before comparing build times."""
from argparse import Namespace
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from commands import Command, helper_digests, participants
from paired import command_schedule
from workloads import VerificationError


class IncrementalPlacement(unittest.TestCase):
    def test_compare_two_codecs_and_two_helpers_in_one_balanced_rotation(self):
        rust, blood = self.run_case.work / "rust", self.run_case.work / "blood"
        rust.write_bytes(b"one")
        blood.write_bytes(b"two")
        args = Namespace(tool=rust, compare_active=blood, codec="lzmesh", mode=["active"])
        choices = list(participants(args))
        names = [row[0] for row in choices]
        self.assertEqual(names, ["native", "rust-lzmesh", "blood-lzmesh", "blood-lzbitmap", "rust-lzbitmap"])
        self.assertEqual({(m, p, c) for _, m, p, c in choices[1:]},
                         {("active", p, c) for p in (rust, blood) for c in ("lzmesh", "lzbitmap")})
        for phase in ("edit", "warm"):
            orders = [order for kind, _, order in command_schedule(names, 10, "interleaved") if phase == kind]
            self.assertEqual(len(orders), 10)
            for position in zip(*orders):
                self.assertEqual([position.count(name) for name in names], [2] * 5)
        before = helper_digests(args)
        blood.write_bytes(b"change")
        self.assertNotEqual(before, helper_digests(args))
        args.compare_active = None
        self.assertEqual(helper_digests(args), dict(helper_sha256=before["helpers"]["rust"]))
        self.assertEqual(list(participants(args)), [("native", "native", None, "lzmesh"),
                                                  ("active", "active", rust, "lzmesh")])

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
