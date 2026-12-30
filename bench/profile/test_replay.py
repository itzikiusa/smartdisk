"""Opt-in tests of SMARTDISK_REPLAY, an absolute path to the compiled replay binary."""
import csv
from io import StringIO
from itertools import product
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


HEADER = "start_ns,op,offset,length,error,elapsed_ns\n"
MIB = 1 << 20
CONTROL = (0, 0, 0, "none", "invalidate")
DIRECT = (MIB, 4096, 1, "all", "invalidate")


class ReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        path = os.environ.get("SMARTDISK_REPLAY")
        if not path:
            raise unittest.SkipTest("SMARTDISK_REPLAY is unset")
        cls.binary = Path(path)
        if not cls.binary.is_absolute():
            raise ValueError("SMARTDISK_REPLAY must be an absolute path")
        if not cls.binary.is_file():
            raise unittest.SkipTest("SMARTDISK_REPLAY binary is missing")

    def invoke(self, rows, start=0, end=100):
        with tempfile.TemporaryDirectory() as directory:
            trace = Path(directory) / "synthetic.csv"
            trace.write_text(HEADER + rows, encoding="ascii")
            return subprocess.run([self.binary, trace, str(start), str(end)], stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=15)

    def replay(self, *args):
        result = self.invoke(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        cases = {}
        for row in csv.DictReader(StringIO(result.stdout)):
            key = (int(row.pop("capacity_bytes")), int(row.pop("line_bytes")), int(row.pop("ways")),
                   row.pop("read_policy"), row.pop("write_policy"))
            self.assertNotIn(key, cases)
            cases[key] = {k: int(v) for k, v in row.items()}
        return cases

    def test_grid_cold_window_partial_hits_and_byte_reuse(self):
        # Completion order differs from start order. Neither the warm-up nor
        # the read exactly at the end belongs to the selected interval.
        cases = self.replay("9,R,0,8192,0,999\n11,R,2048,4096,0,20\n10,R,0,4096,0,10\n"
                            "12,W,1,1,0,30\n13,R,0,8192,0,40\n14,R,0,8192,0,50\n15,R,0,8192,0,999\n", 10, 15)
        expected = {(MIB << n, 4096 << b, ways, read, write)
                    for n, b, ways, read, write in product(range(11), range(6), (1, 2, 4, 8),
                                                         ("all", "le64k", "none"), ("invalidate", "complete"))
                    if (read, write) != ("none", "invalidate")}
        self.assertEqual(len(cases), 1321)
        self.assertEqual(cases.keys(), expected | {CONTROL})
        for row in cases.values():
            # The one-byte write splits the prior 6144-byte read extent.
            self.assertEqual(row["repeat_bytes"], 2048 + 6143 + 8192)
            self.assertEqual((row["reads"], row["read_ns"], row["read_bytes"]), (4, 120, 24576))
            self.assertEqual(row["full_hit_reads"] + row["partial_hit_reads"] + row["full_miss_reads"], 4)
            self.assertEqual(row["hit_bytes"], row["full_hit_bytes"] + row["partial_hit_bytes"])
            self.assertEqual(row["hit_bytes"] + row["miss_bytes"], 24576)
            self.assertLessEqual(row["avoided_ns"], row["read_ns"])
        control = cases[CONTROL]
        self.assertEqual((control["full_miss_reads"], control["hit_bytes"], control["read_fill_bytes"]), (4, 0, 0))
        direct = cases[DIRECT]
        self.assertEqual((direct["full_hit_reads"], direct["partial_hit_reads"], direct["full_miss_reads"]), (1, 2, 1))
        self.assertEqual((direct["full_hit_bytes"], direct["partial_hit_bytes"], direct["avoided_ns"]), (8192, 6144, 50))
        self.assertEqual((direct["invalidations"], direct["read_fill_bytes"], direct["extra_read_bytes"]), (1, 12288, 2048))
        # An 8 KiB fill also covers previously unread bytes in the second read.
        larger = cases[MIB, 8192, 1, "all", "invalidate"]
        self.assertEqual((larger["full_hit_reads"], larger["avoided_ns"]), (2, 70))

    def test_write_fill_partial_overlap_and_errors(self):
        cases = self.replay("1,W,0,8192,0,1\n2,R,0,8192,0,2\n3,W,4095,2,0,3\n4,R,0,8192,0,4\n"
                            "5,W,0,4096,0,5\n6,W,0,4096,5,6\n7,R,0,4096,-5,7\n8,R,0,4096,0,8\n9,R,0,0,0,9\n")
        row = cases[MIB, 4096, 1, "none", "complete"]
        self.assertEqual((row["reads"], row["writes"], row["errors"], row["write_bytes"]), (3, 3, 2, 12290))
        # Two lines invalidated by a boundary write, then one by a failed
        # write. A failed read must never populate the cache.
        self.assertEqual((row["invalidations"], row["write_fill_bytes"], row["read_fill_bytes"]), (3, 12288, 0))
        self.assertEqual((row["full_hit_reads"], row["avoided_ns"], row["repeat_bytes"]), (1, 2, 8190))
        self.assertEqual((cases[DIRECT]["full_miss_reads"], cases[DIRECT]["write_fill_bytes"]), (3, 0))

    def test_admission_boundary_and_hit_lookup_on_bypassed_reads(self):
        cases = self.replay("1,R,0,65537,0,1\n2,R,0,65536,0,2\n3,R,0,65537,0,3\n4,R,65536,1,0,4\n")
        small = cases[MIB, 4096, 1, "le64k", "invalidate"]
        self.assertEqual((small["partial_hit_reads"], small["hit_bytes"], small["avoided_ns"]), (1, 65536, 0))
        self.assertEqual((cases[DIRECT]["full_hit_reads"], cases[DIRECT]["avoided_ns"]), (3, 9))

    def test_conflicts_and_lru_promotion(self):
        # All offsets map to the same set. Refreshing A before adding C
        # ensures that a two-way cache evicts B.
        cases = self.replay("".join(f"{i},R,{slot * MIB},1,0,{i}\n"
                                    for i, slot in enumerate((0, 1, 0, 2, 0, 1), 1)))
        for ways, hits, evictions, ns in ((1, 0, 5, 0), (2, 2, 2, 8), (4, 3, 0, 14)):
            row = cases[MIB, 4096, ways, "all", "invalidate"]
            self.assertEqual((row["full_hit_reads"], row["evictions"], row["avoided_ns"]), (hits, evictions, ns))

    def test_invalid_inputs_fail_before_emitting_results(self):
        good = "1,R,0,1,0,10\n"
        for rows, start, end in ((good, 2, 2), (good, 2, 3), ("1,Z,0,1,0,10\n", 0, 2),
                                 ("1,R,0,1,0\n", 0, 2), (f"1,R,{2**64 - 1},2,0,10\n", 0, 2)):
            with self.subTest(rows=rows, start=start, end=end):
                result = self.invoke(rows, start, end)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
