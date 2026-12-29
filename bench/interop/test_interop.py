"""Negative controls on disposable local directories. No volume helper is started."""
import hashlib
import os
import random
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import run as interop


class EngineProtocol(unittest.TestCase):
    def test_requires_correct_engine_and_unchanged_geometry(self):
        data = dict(engine="blood", engine_build="a" * 64, id="builds", codec="lz4", block_bytes=32768,
                    shared_blocks=True, cleanup_pending=False, verification_required=False)
        config = ("builds", None, None)
        builds = {}
        layout = interop.validate(data, "blood", config, None, builds)
        with self.assertRaisesRegex(Exception, "identical engine archives"):
            interop.validate(dict(data, engine="rust"), "rust", config, layout, builds.copy())
        rust = dict(data, engine="rust", engine_build="b" * 64)
        self.assertEqual(layout, interop.validate(rust, "rust", config, layout, builds))
        for changed in (dict(engine="rust"), dict(engine_build="c" * 64), dict(engine_build=None),
                        dict(block_bytes=4096), dict(codec="lzfse"), dict(shared_blocks=False),
                        dict(cleanup_pending=True), dict(verification_required=True),
                        dict(storage_error="failed"), dict(recovery_notice="interrupted"),
                        dict(metrics={"errors": 1})):
            with self.subTest(changed=changed), self.assertRaises(Exception):
                interop.validate(dict(data, **changed), "blood", config, layout, builds)
        with self.assertRaisesRegex(Exception, "override ignored"):
            interop.validate(data, "blood", ("builds", "raw", 32), None, builds)

    def test_layout_coverage(self):
        defaults = interop.configurations(False)
        self.assertEqual(defaults, [(name, None, None) for name in interop.EXTENSIONS])
        base = {"lz4", "lzbitmap", "lzfse", "raw"}
        for major in (26, 27, 28):
            codecs = base if major == 26 else base | {"lzmesh", "lzraven"}
            configs = interop.configurations(True, major)
            self.assertEqual(configs[:len(defaults)], defaults)
            extra = configs[len(defaults):]
            self.assertEqual(len(extra), 2 * len(codecs))
            self.assertEqual({kib for _, _, kib in extra}, {4, 8, 16, 32, 64, 128})
            self.assertEqual({(codec, profile == "builds") for profile, codec, _ in extra},
                             {(codec, shared) for codec in codecs for shared in (True, False)})

    def test_one_missing_action_invalidates_a_run(self):
        counts = dict(generations_written=4, deck_operations=104, tree_checks=8, sqlite_checks=8,
                      blood_to_rust=2, rust_to_blood=2, create_calls=1, checkpoint_calls=2,
                      status_calls=4, verify_calls=5, mount_calls=5, eject_calls=5)
        interop.require_complete(counts, 2)
        for field, count in counts.items():
            with self.subTest(field=field), self.assertRaisesRegex(Exception, field):
                interop.require_complete({**counts, field: count - 1}, 2)

    def test_storage_probe_distinguishes_raw_and_compressed_revisions(self):
        # This checks only the record selector. The mounted suite also runs
        # the engine's full decode and integrity verification before selection.
        block = 16384
        self.assertEqual(len({interop.sentinel(i, 16) for i in range(256)}), 256)
        with tempfile.TemporaryDirectory() as parent:
            root = Path(parent).resolve()
            for table, shared in (("blocks", False), ("objects", True)):
                with closing(sqlite3.connect(root / "image.sdb")) as db, db:
                    db.execute(f"CREATE TABLE {table}(payload BLOB)")
                    db.execute(f"INSERT INTO {table} VALUES(?)", (interop.sentinel(0, block),))
                    digest = hashlib.sha256(interop.sentinel(1, block)).digest()
                    db.execute(f"INSERT INTO {table} VALUES(?)", (b"encoded" + digest,))
                interop.check_encoding(root, ("raw", block, shared), 0)
                interop.check_encoding(root, ("lzmesh", block, shared), 1)
                with self.assertRaisesRegex(Exception, "sentinel missing"):
                    interop.check_encoding(root, ("lzraven", block, shared), 0)
                with self.assertRaisesRegex(Exception, "sentinel missing"):
                    interop.check_encoding(root, ("raw", block, shared), 1)


@unittest.skipUnless(sys.platform == "darwin", "Requires Darwin xattr and APFS")
class NativeOracle(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="smartdisk-interop-control-")
        self.addCleanup(temp.cleanup)
        parent = Path(temp.name).resolve()
        self.reference, self.other = parent / "native", parent / "other"
        self.roots = self.reference, self.other
        self.rows = [(0, random.Random(12).randbytes(8193)), (1, b"test row")]
        self.line, self.attr = b'{"revision":0}\n', b"a\0b"
        for tree in self.roots:
            interop.prepare(tree, 193)
            interop.ledger(tree, 0, self.rows, self.line, self.attr, 32768)
        _, counts = self.verify()
        self.assertGreater(counts["bytes_compared"], 2 * 1024 * 1024)
        self.assertGreaterEqual(counts["attributes_compared"], 1)

    def verify(self):
        return interop.check_contents(*self.roots, self.rows, self.line, self.attr)

    def test_opposite_generations_diverge_then_restore_duplicates(self):
        def same():
            return (self.other / "archive.rlib").read_bytes() == (self.other / "duplicate.rlib").read_bytes()

        self.assertTrue(same())
        for generation in (1, 2):
            batch = [(generation + 1, b"write" * 4096)]
            line = str(generation).encode() + b"\n"
            self.rows.extend(batch)
            self.line += line
            self.attr += bytes([generation])
            for tree in self.roots:
                interop.ledger(tree, generation, batch, line, self.attr, 32768)
            self.verify()
            self.assertEqual(same(), generation % 2 == 0)

    def test_gap_bit_flip(self):
        with (self.other / "gap.bin").open("r+b") as out:
            out.seek(4096)
            out.write(b"\x01")
        with self.assertRaisesRegex(ValueError, "sha256"):
            self.verify()

    def test_missing_name(self):
        (self.other / "empty").unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            self.verify()

    def test_equal_but_incorrect_log(self):
        for tree in self.roots:
            with (tree / "ledger.jsonl").open("ab") as out:
                out.write(b"spurious line\n")
        with self.assertRaisesRegex(Exception, "Log differs"):
            self.verify()

    def test_equal_but_incorrect_attribute(self):
        for tree in self.roots:
            f = interop.files
            f.checked(f.set_attr(os.fsencode(tree / "ledger.jsonl"), interop.ATTR, b"bad", 3, 0, f.NOFOLLOW))
        with self.assertRaisesRegex(Exception, "Ledger attribute differs"):
            self.verify()

    def test_equal_but_incorrect_rows(self):
        for tree in self.roots:
            with closing(sqlite3.connect(tree / "ledger.sqlite")) as db:
                with db:
                    db.execute("DELETE FROM events WHERE id=0")
        with self.assertRaisesRegex(Exception, "database rows differ"):
            self.verify()


if __name__ == "__main__":
    unittest.main()
