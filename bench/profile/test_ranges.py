"""Synthetic archive advice plans. No device access or real file names."""
from collections import defaultdict
from io import StringIO
import json
import random
import unittest
from unittest.mock import patch

import ranges


HEADER = "start_ns,op,offset,length,error,elapsed_ns\n"


def plan(extents, trace, page=4, **options):
    return ranges.plan(StringIO(HEADER + trace), StringIO(extents), 10, 30, page=page, **options)


class RangeTests(unittest.TestCase):
    def test_logical_order_across_physical_fragments_and_short_tail(self):
        extents = "100\t3\tdep/a.rlib\n300\t5\tdep/a.rlib\n40\t2\tdep/a.rlib\n"
        rows = ("21,R,303,1,0,7\n10,R,41,1,0,10\n20,R,300,1,0,4\n"
                "22,R,100,3,0,2\n23,R,300,5,0,3\n")
        tsv, stats = plan(extents, rows)
        self.assertEqual(tsv, b"dep/a.rlib\t8\t2\ndep/a.rlib\t0\t8\n")
        self.assertEqual(stats["requested_bytes"], 10)
        self.assertEqual(stats["aligned_bytes"], 12)
        self.assertEqual(stats["successful_reads"], 5)
        self.assertEqual(stats["files"], 1)
        self.assertNotIn("a.rlib", json.dumps(stats))

    def test_ambiguous_single_byte_excludes_whole_page(self):
        extents = ("0\t12\ta.rlib\n3\t1\tclone.rlib\n7\t1\tunsupported?.rlib\n"
                   "12\t8\tb.rlib\n16\t4\tmetadata.bin\n")
        output, stats = plan(extents, "10,R,0,20,0,1\n")
        self.assertEqual(output, b"a.rlib\t8\t4\nb.rlib\t0\t4\n")
        self.assertEqual(stats["aligned_bytes"], 8)

    def test_ambiguous_byte_on_another_fragment_of_same_page(self):
        before = "100\t3\ta.rlib\n8\t5\ta.rlib\n101\t1\tother.rlib\n"
        output, _ = plan(before, "10,R,8,5,0,1\n")
        self.assertEqual(output, b"a.rlib\t4\t4\n")

    def test_window_errors_writes_stable_ties_and_signed_shift(self):
        extents = "100\t20\tx.rlib\n200\t4\ty.rlib\n"
        rows = ("9,R,0,4,0,1\n10,W,0,4,0,1\n11,R,0,4,5,1\n30,R,12,4,0,1\n"
                "10,R,100,4,0,1\n10,R,4,4,0,1\n29,R,8,4,0,1\n11,R,16,0,0,1\n")
        output, stats = plan(extents, rows, shift=-100)
        self.assertEqual(output, b"y.rlib\t0\t4\nx.rlib\t4\t8\n")
        self.assertEqual(stats["successful_reads"], 3)

    def test_prefix_whitelist_and_other_roots_still_block_shared_pages(self):
        before = ("0\t8\tbase/debug/lib-X_0+1.rlib\n4\t4\telsewhere/shared.rlib\n"
                  "8\t4\tbase2/miss.rlib\n12\t4\tbase/../private.rlib\n")
        output, _ = plan(before, "10,R,5,20,0,1\n", prefix="base", shift=5)
        self.assertEqual(output, b"debug/lib-X_0+1.rlib\t0\t4\n")
        self.assertTrue(ranges.valid_path("some dir/lib_hello.rlib"))
        for path in ("a/./a.rlib", "a/../a.rlib", "/a.rlib", " leading.rlib", "dir /x.rlib",
                     ".rlib", "a.RLIB", "a.rmeta", "β.rlib", "a\tb.rlib", "x//b.rlib",
                     "s" * 251 + ".rlib", "path/" * 210 + "a.rlib"):
            with self.subTest(path=path):
                self.assertFalse(ranges.valid_path(path))

    def test_page_charges_truncate_at_budget_in_chronological_order(self):
        before = "1\t1\tthird.rlib\n2\t1\tsecond.rlib\n3\t1\tfirst.rlib\n"
        rows = "22,R,1,1,0,1\n21,R,2,1,0,1\n10,R,3,1,0,1\n"
        output, stats = plan(before, rows, page=ranges.MIB // 2, budget_mib=1)
        self.assertEqual(output, b"first.rlib\t0\t1\nsecond.rlib\t0\t1\n")
        self.assertEqual(stats["aligned_bytes"], ranges.MIB)
        self.assertEqual(stats["requested_bytes"], 2)
        size = (1 << 30) + 1
        output, _ = plan(f"0\t{size}\tx.rlib\n", f"10,R,0,{size},0,1\n", page=ranges.MIB)
        self.assertEqual(output, b"x.rlib\t0\t1073741824\n")

    def test_advise_input_limits(self):
        for key, limit in (("MAX_ROWS", 1), ("MAX_INPUT", len(b"a.rlib\t0\t4\n"))):
            with self.subTest(key=key), patch.object(ranges, key, limit):
                output, stats = plan("0\t4\ta.rlib\n4\t4\tb.rlib\n", "10,R,0,8,0,0\n")
                self.assertEqual(output, b"a.rlib\t0\t4\n")
                self.assertTrue(stats["advise_input_truncated"])

    def test_empty_unsupported_and_invalid_data(self):
        self.assertEqual(plan("1\t1\tprivate.rmeta\n", "10,R,1,1,0,1\n")[0], b"")
        for options in (dict(budget_mib=0), dict(budget_mib=1025), dict(prefix="../x"), dict(shift=-1)):
            with self.subTest(options=options), self.assertRaises(ValueError):
                plan("0\t8\ta.rlib\n", "", **options)
        with self.assertRaises(ValueError):
            plan("", "10,R,0,5,no,1\n")
        with self.assertRaises(ValueError):
            plan("1\t0\ta.rlib\n", "")

    def test_matches_small_byte_oracle(self):
        rng = random.Random(113)
        owners = defaultdict(list)
        device_bytes = defaultdict(list)
        snapshot, reads = [], []
        for _ in range(70):
            name = rng.choice(["x.rlib", "y.rlib", "a.rlib", "unknown.o"])
            start, length = rng.randrange(2000), rng.randrange(1, 17)
            snapshot.append(f"{start}\t{length}\t{name}\n")
            for address in range(start, start + length):
                owners[address].append((name, len(device_bytes[name])))
                device_bytes[name].append(address)
        for _ in range(80):
            reads.append((rng.randrange(10, 30), rng.randrange(2000), rng.randrange(1, 90)))
        trace = "".join(f"{t},R,{address},{length},0,5\n" for t, address, length in reads)
        output, _ = plan("".join(snapshot), trace, page=8)
        expected = {}
        for _, start, size in sorted(reads, key=lambda entry: entry[0]):
            for address in range(start, start + size):
                if len(owners[address]) != 1:
                    continue
                name, logical = owners[address][0]
                base = logical // 8 * 8
                page = device_bytes[name][base:base + 8]
                if name.endswith(".rlib") and all(len(owners[b]) == 1 for b in page):
                    expected[(name, base)] = None
        actual = []
        for row in output.decode("ascii").splitlines():
            name, start, length = row.split("\t")
            actual.extend((name, i) for i in range(int(start), int(start) + int(length), 8))
        self.assertTrue(expected)
        self.assertEqual(actual, list(expected))


if __name__ == "__main__":
    unittest.main()
