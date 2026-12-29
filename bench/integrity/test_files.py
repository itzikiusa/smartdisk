"""Native APFS control tests only. Never invoke a volume helper or mount a disk."""
import os
import random
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

import files


@unittest.skipUnless(sys.platform == "darwin", "macOS APFS controls")
class FileLifecycle(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="smartdisk native control ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.a, self.b = self.root / "reference", self.root / "second"
        self.seed = 1729
        files.prepare(self.a, self.seed)
        files.prepare(self.b, self.seed)

    def assertMismatch(self, detail):
        with self.assertRaisesRegex(ValueError, detail):
            files.compare(files.snapshot(self.a), files.snapshot(self.b))

    def test_deck_is_deterministic_and_complete(self):
        count = len(files.CASES) * 10
        actions = list(files.plan(self.seed, count))
        self.assertEqual(actions, list(files.plan(self.seed, count)))
        self.assertNotEqual(actions, list(files.plan(self.seed + 1, count)))
        self.assertEqual(Counter(op.kind for op in actions), {name: 10 for name in files.CASES})
        self.assertEqual([op.number for op in actions], list(range(1, count + 1)))

    def test_all_cases_replay_and_snapshot(self):
        report = {"checks": []}
        initial = files.checkpoint(self.a, self.b, report, 0, "native")
        count = len(files.CASES) * len(files.BOUNDARIES)
        for op in files.plan(self.seed, count):
            with self.subTest(op=op):
                files.compare(files.apply(self.a, op), files.apply(self.b, op))
                if op.number % len(files.CASES) == 0:
                    files.checkpoint(self.a, self.b, report, op.number, "native")
        self.assertEqual(len(report["checks"]), len(files.BOUNDARIES) + 1)
        self.assertNotEqual(initial, report["checks"][-1]["sha256"])
        self.assertGreater(report["checks"][-1]["bytes_hashed"], 0)

    def test_single_flipped_bit_is_detected(self):
        name = files.SLOTS[10]
        content = bytearray((self.b / name).read_bytes())
        content[len(content) // 2] ^= 1
        (self.b / name).write_bytes(content)
        self.assertMismatch("sha256")

    def test_wrong_link_topology_even_for_identical_data(self):
        for root in (self.a, self.b):
            for name in ("one", "two"):
                (root / name).write_bytes(b"same")
        os.link(self.a / "one", self.a / "A")
        os.link(self.a / "two", self.a / "B")
        os.link(self.b / "one", self.b / "B")
        os.link(self.b / "two", self.b / "A")
        self.assertMismatch("aliases")

    def test_dangling_symlinks_are_compared_without_traversal(self):
        (self.a / "alias").symlink_to("./missing")
        (self.b / "alias").symlink_to("missing")
        self.assertMismatch("target")

    def test_permissions_timestamps_and_binary_xattrs(self):
        a, b = self.a / "clock.txt", self.b / "clock.txt"
        b.chmod(a.stat().st_mode ^ 0o100)
        self.assertMismatch("mode")
        b.chmod(a.stat().st_mode)
        stamp = a.stat().st_mtime_ns
        os.utime(b, ns=(stamp, stamp + 1))
        self.assertMismatch("mtime_ns")
        os.utime(b, ns=(stamp, stamp))
        files.checked(files.set_attr(os.fsencode(b), files.KEY, b"a\0b", 3, 0, files.NOFOLLOW))
        self.assertMismatch("attributes")

    def test_extra_and_missing_entries(self):
        (self.b / "leftover").touch()
        self.assertMismatch("unexpected")
        (self.b / "leftover").unlink()
        (self.b / files.SLOTS[1]).unlink()
        self.assertMismatch("missing")

    def test_reject_existing_root_and_replaced_slot(self):
        with self.assertRaises(FileExistsError):
            files.prepare(self.b, self.seed)
        op = files.Operation(1, "empty", 353)
        slot = self.b / random.Random(op.seed).sample(files.SLOTS, 2)[0]
        slot.unlink()
        slot.symlink_to(self.a / "clock.txt")
        with self.assertRaisesRegex(Exception, "regular fixture"):
            files.apply(self.b, op)
        self.assertEqual((self.a / "clock.txt").read_bytes(), b"preserve the timestamp")


if __name__ == "__main__":
    unittest.main()
