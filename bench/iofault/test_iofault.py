"""Runner controls. These do not load either engine or mount a volume."""

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest

import run as probe


class Matrix(unittest.TestCase):
    def test_legacy_and_modern_profiles(self):
        self.assertEqual(probe.CODECS, ("raw", "lz4", "lzfse", "lzbitmap", "lzmesh", "lzraven"))
        for count, total in ((4, 22), (6, 34)):
            matrix = probe.configurations(probe.PHASES, True, count)
            self.assertEqual(len(matrix), total)
            for scenario in ("base", "packed", "recovery"):
                start = 1 if scenario == "packed" else 0
                layouts = {(p, shared) for name, p, shared in matrix if name == scenario}
                self.assertEqual(layouts, {(p, s) for p in range(start, count) for s in (0, 1)})
            self.assertEqual(probe.configurations(["base"], False, count),
                             [("base", 1, 0), ("base", 2, 1)])
        with self.assertRaisesRegex(RuntimeError, "available policies"):
            probe.configurations(["base"], True, 5)

    def test_all_offsets_keeps_repeated_calls(self):
        events = [probe.Event(i, "open", "wal", "xRead", 32, 4120) for i in range(1, 5)]
        self.assertEqual(probe.select(events, "all"), events)
        self.assertEqual(probe.select(events, "quick"), events[:1])

    def test_durability_boundaries(self):
        event = probe.Event(3, "checkpoint", "db", "xWrite", 4096, 4096)
        with self.assertRaisesRegex(RuntimeError, "successfully synced"):
            probe.validate(event, "exit", {"sync": 0}, "old", "packed")
        with self.assertRaisesRegex(RuntimeError, "WAL replay"):
            probe.validate(event, "exit", {}, "new", "recovery")


class RecordSelection(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="smartdisk-iofault-test-")
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name).resolve()

    def fixture(self, policy, shared, scenario="base", damage=None):
        # Only model the fields inspected by the selector. The native probe
        # separately decodes each real record and verifies the full image.
        with closing(sqlite3.connect(self.folder / "image.sqlite")) as db, db:
            db.executescript("""
                CREATE TABLE image(format,policy,shared,block_size);
                CREATE TABLE blocks(slot,digest,payload);
                CREATE TABLE objects(digest,payload);
            """)
            db.execute("INSERT INTO image VALUES ('SmartDisk/3',?,?,4096)", (policy, shared))
            for slot in range(2 if scenario == "base" else 8):
                plain = b"k" * 4096 if scenario == "base" else bytes([slot + 1]) * 4096
                if scenario == "packed" and slot == 6:
                    plain = b"\x07" * 123 + b"k" * 173 + b"\x07" * 3800
                payload = b"stream" + hashlib.sha256(plain).digest() if policy else plain
                if damage and slot == 1:
                    payload = damage
                db.execute("INSERT INTO blocks VALUES (?,?,?)", (slot, slot, None if shared else payload))
                if shared:
                    db.execute("INSERT INTO objects VALUES (?,?)", (slot, payload))

    def test_compressed_partial_update(self):
        self.fixture(4, 0, "packed")
        data = probe.check_encoding(self.folder, "packed", 4, 0)
        self.assertEqual(data["compressed_slots"], 8)

    def test_shared_recovery_and_policy_mismatch(self):
        self.fixture(5, 1, "recovery")
        data = probe.check_encoding(self.folder, "recovery", 5, 1)
        self.assertEqual(data["compressed_slots"], 8)
        with self.assertRaisesRegex(RuntimeError, "configuration"):
            probe.check_encoding(self.folder, "recovery", 4, 1)

    def test_raw_control(self):
        self.fixture(0, 1)
        data = probe.check_encoding(self.folder, "base", 0, 1)
        self.assertEqual(data["compressed_slots"], 0)
        self.assertEqual(data["largest_payload_bytes"], 4096)

    def test_raw_fallback_rejected(self):
        self.fixture(4, 0, damage=b"k" * 4096)
        with self.assertRaisesRegex(RuntimeError, "compressed payload"):
            probe.check_encoding(self.folder, "base", 4, 0)

    def test_digest_alone_rejected(self):
        self.fixture(5, 1, damage=hashlib.sha256(b"k" * 4096).digest())
        with self.assertRaisesRegex(RuntimeError, "compressed payload"):
            probe.check_encoding(self.folder, "base", 5, 1)

    def test_stale_revision_rejected(self):
        self.fixture(5, 1, damage=b"stream" + hashlib.sha256(b"m" * 4096).digest())
        with self.assertRaisesRegex(RuntimeError, "decoded checksum"):
            probe.check_encoding(self.folder, "base", 5, 1)

    def test_missing_shared_object_rejected(self):
        self.fixture(4, 1)
        with closing(sqlite3.connect(self.folder / "image.sqlite")) as db, db:
            db.execute("DELETE FROM objects WHERE digest=1")
        with self.assertRaisesRegex(RuntimeError, "compressed payload"):
            probe.check_encoding(self.folder, "base", 4, 1)
