"""Synthetic attribution tests. No real traces, mounted files or compiler required."""
from collections import Counter, defaultdict
from io import StringIO
import json
import random
import unittest

import attribute as a


HEADER = "start_ns,op,offset,length,error,elapsed_ns\n"


def analyze(rows, before="", after="", start=0, end=100, shift=0):
    return a.analyze(StringIO(HEADER + rows), StringIO(before), StringIO(after), start, end, shift)


class AttributionTests(unittest.TestCase):
    def test_rust_classes(self):
        cases = {
            "deps/libfoo.rlib": ".rlib", "deps/libfoo.rmeta": ".rmeta", "libbar.dylib": ".dylib",
            "incremental/foo/s-id/dep-graph.bin": "incremental/dep-graph.bin",
            "incremental/foo/s-id/query-cache.bin": "incremental/query-cache.bin",
            "incremental/foo/s-id/work-products.bin": "incremental/work-products.bin",
            "incremental/foo/s-id/x.o": ".o", "incremental/lock": "incremental/other",
            "target/debug/ottod": "ottod", "target/debug/deps/ottod-c54308e1": "ottod",
            "intermediates/debug/build/ottod/5bea6/out/ottod": "ottod",
            "build/ottod/5bea6/out/generated.rs": "build", "debug/.fingerprint/abc/lib-x": "fingerprint",
            "deps/ottod-42.d": ".d", "file with spaces": "other",
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                self.assertEqual(a.classify(path), expected)

    def test_snapshot_conflicts_overlaps_and_holes(self):
        before = ("10\t10\tfoo.rmeta\n0\t10\tSECRET1.rlib\n5\t10\tSECRET2.rlib\n"
                  "20\t2\tprivate.dylib\n")
        after = "16\t6\tnew.o\n22\t3\tnew.dylib\n"
        data = analyze("1,R,0,30,0,300\n2,W,0,30,0,30\n", before, after)
        self.assertNotIn("SECRET", json.dumps(data))
        self.assertNotIn("new.o", json.dumps(data))
        read, write = data["R"], data["W"]
        self.assertEqual(read["ambiguity"], dict(single_class_bytes=6, same_class_overlap_bytes=5,
                         multi_class_overlap_bytes=5, snapshot_conflict_bytes=6,
                         other_snapshot_only_bytes=3, neither_snapshot_bytes=5))
        self.assertEqual({k: v["bytes"] for k, v in read["classes"].items()},
                         {".rlib": 10, ".rmeta": 1, "ambiguous": 11, "unmatched": 8})
        self.assertEqual(read["classes"]["ambiguous"]["elapsed_ns_proxy"], 110)
        self.assertEqual(read["unknown_bytes"], 19)
        self.assertEqual(write["classes"]["unmatched"]["bytes"], 21)
        self.assertEqual(write["classes"]["ambiguous"]["bytes"], 6)
        self.assertEqual(write["classes"][".dylib"]["bytes"], 3)
        self.assertEqual(data["combined_unique_bytes"], 30)
        self.assertEqual(data["combined_repeated_bytes"], 30)

    def test_scope_shift_and_failures(self):
        rows = ("9,R,101,2,0,15\n10,R,101,2,0,100\n11,R,101,4,-5,41\n12,R,0,0,0,13\n"
                "13,R,101,4,0,10\n")
        data = analyze(rows, "1\t2\tottod\n", start=10, end=13, shift=100)
        r = data["R"]
        self.assertEqual((r["requests"], r["bytes"], r["elapsed_ns"]), (1, 2, 100))
        self.assertEqual(r["classes"]["ottod"]["elapsed_ns_proxy"], 100)
        self.assertEqual((r["failed_requests"], r["failed_requested_bytes"], r["failed_elapsed_ns"]), (1, 4, 41))
        self.assertEqual((r["zero_byte_requests"], r["zero_byte_elapsed_ns"]), (1, 13))
        self.assertEqual(data["W"]["requests"], 0)
        shifted = analyze("0,W,0,1,0,0\n", after="5\t1\tottod\n", shift=-5)
        self.assertEqual(shifted["W"]["classes"]["ottod"]["bytes"], 1)

    def test_disjoint_extents_tiny_durations_and_repetition(self):
        before = "0\t3\ta.rlib\n4\t4\tb.rlib\n9\t1\tc.o\n"
        result = analyze("20,R,0,10,0,1\n10,R,1,8,0,1\n12,R,0,10,0,1\n", before)["R"]
        group = result["classes"][".rlib"]
        self.assertEqual((group["bytes"], group["unique_bytes"], group["repeated_bytes"]), (20, 7, 13))
        self.assertEqual(group["requests_touched"], 3)
        self.assertEqual((result["unique_bytes"], result["repeated_bytes"]), (10, 18))
        self.assertEqual(sum(v["elapsed_ns_proxy"] for v in result["classes"].values()), 3)

    def test_bad_values(self):
        for row in ("1,Z,0,25,0,1\n", "1,R,0,25,0\n", "1,R,-1,1,0,1\n", "1,R,0,25,0,-1\n",
                    f"1,R,{a.LIMIT - 1},2,0,1\n"):
            with self.subTest(row=row), self.assertRaises(ValueError):
                analyze(row)
        for before in ("0\t0\tx\n", "-1\t1\tx\n", "1\t1\t/absolute\n", "1\t2\t../outside\n", "no tabs\n"):
            with self.subTest(before=before), self.assertRaises(ValueError):
                analyze("", before)
        with self.assertRaises(ValueError):
            analyze("", start=99, end=99)
        with self.assertRaises(ValueError):
            a.analyze(StringIO("broken\n"), StringIO(), StringIO(), 1, 2)

    def test_against_per_byte_oracle(self):
        rng = random.Random(71)
        maps, owners = [], []
        for _ in range(2):
            snapshot = []
            owner = defaultdict(set)
            for i in range(36):
                begin, length = rng.randrange(200), rng.randrange(1, 12)
                category = rng.choice([".rlib", ".rmeta", ".o"])
                snapshot.append(f"{begin}\t{length}\titem{i}{category}\n")
                for pos in range(begin, begin + length):
                    owner[pos].add(category)
            maps.append("".join(snapshot))
            owners.append(owner)
        for side, op in enumerate(("R", "W")):
            counts = Counter()
            visited = defaultdict(set)
            rows = []
            for _ in range(120):
                begin, length = rng.randrange(220), rng.randrange(1, 50)
                rows.append(f"1,{op},{begin},{length},0,{length}\n")
                for pos in range(begin, begin + length):
                    primary = owners[side][pos]
                    both = primary | owners[1 - side][pos]
                    name = "unmatched" if not primary else "ambiguous" if len(both) > 1 else next(iter(primary))
                    counts[name] += 1
                    visited[name].add(pos)
            result = analyze("".join(rows), *maps)[op]
            self.assertEqual(result["bytes"], sum(counts.values()))
            for category, total in counts.items():
                item = result["classes"][category]
                self.assertEqual((item["bytes"], item["elapsed_ns_proxy"]), (total, total))
                self.assertEqual(item["unique_bytes"], len(visited[category]))
                self.assertEqual(item["repeated_bytes"], total - len(visited[category]))


if __name__ == "__main__":
    unittest.main()
