"""Small offline fixtures only. No project data, mounted volumes or installed build tools."""

import contextlib
import ctypes as c
import hashlib
import io
import json
import os
import random
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run
from records import InvalidCorpus, select


class ToyCodec:
    """Exercise the measurement loop on any host with an independent Python codec."""

    def encode(self, dst, capacity, src, length):
        frame = zlib.compress(c.string_at(src, length))
        if len(frame) > capacity:
            return 0
        c.memmove(dst, frame, len(frame))
        return len(frame)

    def decode(self, dst, capacity, src, length):
        block = zlib.decompress(c.string_at(src, length))
        if len(block) > capacity:
            return 0
        c.memmove(dst, block, len(block))
        return len(block)

    def scratch_stats(self):
        return {}


def measure(data, codec):
    rows = {64: [run.Measurement("toy", 64, codec)]}
    return run.sweep([memoryview(bytearray(data))], rows, {})[0]


class Density(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name).resolve()

    def test_midpoints_are_evenly_spaced_and_block_aligned(self):
        indexes = run.window_indexes(5790000000, 64)
        self.assertEqual(len(indexes), 64)
        self.assertEqual(len(set(indexes)), 64)
        gaps = {right - left for left, right in zip(indexes, indexes[1:])}
        self.assertEqual(gaps, {86, 87})
        self.assertTrue(all((i * run.CHUNK) % (k * 1024) == 0 for i in indexes for k in run.BLOCK_KIB))
        self.assertEqual(list(run.window_indexes(19, None, 8)), [0, 1, 2])
        self.assertEqual(list(run.window_indexes(19, 64, 8)), [0, 1, 2])

    def test_spans_file_boundaries_skips_gaps_and_handles_tail(self):
        (self.source / "a").write_bytes(b"abc")
        (self.source / "b").touch()
        (self.source / "c").write_bytes(b"defghijklmnopq")
        (self.source / "d").write_bytes(b"rs")
        os.link(self.source / "a", self.source / "e")
        (self.source / "link").symlink_to(self.source / "c")
        items, report = select(self.source)
        self.assertEqual(report["logical_bytes"], 19)
        self.assertEqual(report["skipped"]["hardlink_duplicates"], 1)
        stats = {"files_read": 0}
        selected = run.read_windows(items, [0, 2], 19, stats, 8)
        self.assertEqual([bytes(view) for view in selected], [b"abcdefgh", b"qrs"])
        self.assertEqual(stats["files_read"], 3)
        full = run.read_windows(items, range(3), 19, stats, 8)
        self.assertEqual(b"".join(bytes(view) for view in full), b"abcdefghijklmnopqrs")

    def test_replaced_source_is_rejected(self):
        original = self.source / "source"
        original.write_bytes(b"old")
        items, _ = select(self.source)
        original.write_bytes(b"changed")
        with self.assertRaisesRegex(InvalidCorpus, "source changed"):
            list(run.read_windows(items, [0], 3, {"files_read": 0}))

    def test_holes_raw_fallback_digests_and_duplicates_are_separate(self):
        block = b"a" * 65536
        frame = len(zlib.compress(block))
        zero = bytes(65536)
        encoded_zero = len(zlib.compress(zero))
        result = measure(block + zero + block + b"tail", ToyCodec())
        self.assertEqual(result["blocks"], 4)
        self.assertEqual(result["zero_saved_bytes"], encoded_zero + 32)
        self.assertEqual(result["zero_logical_bytes"], 65536)
        self.assertEqual(result["raw_bytes"], 4)
        self.assertEqual(result["digest_bytes"], 64)
        self.assertEqual(result["duplicate_blocks"], 1)
        self.assertEqual(result["dedup_saved_bytes"], frame + 32)
        self.assertEqual(result["payload_bytes"], 2 * (frame + 32) + 4)
        self.assertEqual(result["unique_payload_bytes"], frame + 32 + 4)
        self.assertEqual(result["unique_digest_bytes"], 32)
        self.assertEqual(result["logical_per_unique_payload_byte"], (65536 * 3 + 4) / (frame + 36))
        self.assertIsNone(measure(zero, ToyCodec())["logical_per_payload_byte"])

    def test_bad_decodes_and_encoder_failure_are_fatal_even_for_raw_fallback(self):
        class WrongByte(ToyCodec):
            def decode(self, dst, capacity, src, length):
                n = super().decode(dst, capacity, src, length)
                dst[0] = b"x"
                return n

        class Clipped(ToyCodec):
            def decode(self, dst, capacity, src, length):
                return capacity

        with self.assertRaisesRegex(InvalidCorpus, "bytes differ"):
            measure(b"abc", WrongByte())
        with self.assertRaisesRegex(InvalidCorpus, "length mismatch"):
            measure(b"abc", Clipped())
        with patch.object(ToyCodec, "encode", return_value=0):
            with self.assertRaisesRegex(InvalidCorpus, "encoder failed"):
                measure(b"abc", ToyCodec())

    def invoke(self, *options):
        output = io.StringIO()
        with patch.object(sys, "argv", ["run.py", "--source", str(self.source), *options]):
            with contextlib.redirect_stdout(output):
                code = run.main()
        self.assertNotIn(str(self.source), output.getvalue())
        return code, json.loads(output.getvalue())

    def test_empty_source_reports_sanitized_failure(self):
        code, result = self.invoke("--full")
        self.assertEqual(code, 1)
        self.assertFalse(result["verified"])
        self.assertNotIn("rows", result)

    @unittest.skipUnless(sys.platform == "darwin", "requires Apple Compression")
    def test_installed_codecs_round_trip_a_tiny_mixed_sample(self):
        content = random.Random(832).randbytes(65536) + b"abc" * 256 + b"private-content"
        original = self.source / "private-name"
        original.write_bytes(content)
        code, result = self.invoke()
        self.assertEqual(code, 0, result)
        self.assertTrue(result["verified"])
        self.assertFalse(result["model"]["store_metadata_included"])
        self.assertEqual(result["sample"]["logical_bytes"], len(content))
        available = set(run.ALGORITHMS) - set(result["unavailable"])
        if int(result["macos"].split(".")[0]) >= 27:
            self.assertTrue({"lz4", "lzbitmap", "lzfse", "lzmesh", "lzraven"} <= available)
        self.assertEqual({(row["algorithm"], row["block_kib"]) for row in result["rows"]},
                         {(name, kib) for name in available for kib in run.BLOCK_KIB})
        for row in result["rows"]:
            if row["block_kib"] == 64:
                self.assertGreaterEqual(row["raw_bytes"], 65536)
            self.assertEqual(row["blocks"], 2 if row["block_kib"] == 64 else 1)
            self.assertGreater(row["encode"]["wall_seconds"], 0)
            self.assertGreater(row["decode"]["wall_seconds"], 0)
            self.assertGreaterEqual(row["scratch"]["allocated_bytes"], 0)
        self.assertEqual(original.read_bytes(), content)
        self.assertEqual(list(self.source.iterdir()), [original])
        for secret in (original.name, "private-content", hashlib.sha256(content[:65536]).hexdigest()):
            self.assertNotIn(secret, json.dumps(result))

    @unittest.skipUnless(sys.platform == "darwin", "requires Apple Compression")
    def test_one_byte_tail_uses_raw_fallback_for_every_codec(self):
        (self.source / "tail").write_bytes(b"x")
        code, result = self.invoke("--block-kib", "64", "--full")
        self.assertEqual(code, 0, result)
        for row in result["rows"]:
            self.assertEqual(row["raw_bytes"], 1)
            self.assertEqual(row["digest_bytes"], 0)
            self.assertEqual(row["logical_per_unique_payload_byte"], 1)


if __name__ == "__main__":
    unittest.main()
