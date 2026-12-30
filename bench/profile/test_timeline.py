"""Synthetic process sweeps and helper requests. No sampler or mount required."""
from io import StringIO
import json
import unittest

import timeline


def proc(stamp, pid=10, parent=1, name="cargo", n=1, mem=100, born=1, disk=True):
    return (stamp, pid, parent, name, n * 10, n * 4, mem,
            100 * n if disk else "", 200 * n if disk else "", 3 * n, n, born)


def request(stamp, op="R", size=10, error=0, elapsed=7):
    return stamp, op, 12345678901234, size, error, elapsed


def report(rows, requests=(), start=100, end=150):
    def stream(header, records):
        return StringIO("".join(",".join(map(str, row)) + "\n" for row in [header, *records]))
    return timeline.summarize(stream(timeline.PROCESSES, rows), stream(timeline.TRACE, requests), start, end)


class TimelineTests(unittest.TestCase):
    def test_journal_requires_a_measurement_per_sweep(self):
        def read(sizes):
            processes = StringIO(",".join(timeline.PROCESSES) + "\n" +
                                 "".join(",".join(map(str, proc(t))) + "\n" for t in (101, 111, 121)))
            data = StringIO("timestamp_ns,logical_bytes,allocated_bytes\n" + sizes)
            return timeline.journal(processes, data, 100, 121)
        sample = "101,12,4096\n111,20,512\n121,82,8192\n"
        self.assertEqual(read(sample), dict(samples=2, logical=20, allocated=4096))
        for changed in [sample.replace("111", "110"), sample.replace("512", "513"),
                        sample.split("121")[0], sample + "131,0,0\n", ""]:
            with self.subTest(sizes=changed), self.assertRaises(ValueError):
                read(changed)

    def test_nested_tools_out_of_order_requests_and_half_open_ranges(self):
        rows = []
        for t in (100, 110, 120, 130, 140, 150):
            rows.append(proc(t, n=t))
            if t < 140:
                rows.append(proc(t, 11, 10, "rustc", t))
            if 110 <= t < 130:
                # Children can be listed before their immediate parent.
                rows.extend([proc(t, 13, 12, "ld", t), proc(t, 12, 11, "clang", t)])
            if t == 130:
                rows.append(proc(t, 14, 11, "rust-objcopy", t))
        result = report(rows, [request(99), request(100), request(130, "W", 120), request(110, "R", 30),
                               request(149, "W", 3, -1, 100), request(129, "W", 21), request(150)])
        self.assertEqual((result["samples"], result["sampled_ns"], result["max_gap_ns"]), (5, 50, 10))
        overlap = result["overlap"]
        self.assertEqual(overlap["rustc"]["requests"], 1)
        self.assertEqual(overlap["ld"]["active_ns"], 20)
        self.assertEqual(overlap["ld"]["read_bytes"], 30)
        self.assertEqual(overlap["ld"]["written_bytes"], 21)
        self.assertEqual(overlap["rust-objcopy"]["written_bytes"], 120)
        self.assertEqual(overlap["cargo"]["errors"], 1)
        self.assertEqual(overlap["cargo"]["elapsed_ns"], 100)
        self.assertNotIn("clang", overlap)
        self.assertEqual(result["requests"]["requests"], 5)
        self.assertEqual(sum(o["active_ns"] for o in overlap.values()), 50)
        for key, total in result["requests"].items():
            self.assertEqual(total, sum(o[key] for o in overlap.values()))

    def test_counter_deltas_and_simultaneous_rss(self):
        rows = [proc(t, pid, 1, "rustc", n, mem) for t, n in ((90, 1), (100, 3), (110, 4), (150, 50))
                for pid, mem in ((10, 80), (11, 100))]
        result = report(rows, [request(110)])
        row = result["processes"]["rustc"]
        self.assertEqual((row["samples"], row["active_samples"], row["active_ns"]), (4, 2, 50))
        self.assertEqual((row["peak_rss_bytes"], row["peak_group_rss_bytes"]), (100, 180))
        self.assertEqual((row["cpu_ns"], row["faults"], row["pageins"]), (28, 6, 2))
        self.assertEqual((row["read_bytes"], row["written_bytes"]), (200, 400))
        self.assertEqual(result["overlap"]["rustc"]["requests"], 1)

    def test_ambiguous_workers_and_unobserved_edges(self):
        rows = [proc(110), proc(110, 11, 10, "ld"), proc(110, 12, 10, "rustc"), proc(130)]
        result = report(rows, [request(t) for t in (100, 110, 129, 130, 149)])
        self.assertEqual(result["sampled_ns"], 20)
        self.assertEqual(result["overlap"]["unobserved"]["requests"], 3)
        self.assertEqual(result["overlap"]["ambiguous"]["requests"], 2)
        for samples in ([], [proc(90)], [proc(150)], [proc(135)]):
            self.assertEqual(report(samples, [request(110)])["overlap"]["unobserved"]["active_ns"], 50)

    def test_missing_disk_counters_reuse_exec_and_gaps(self):
        rows = [proc(100, n=5), proc(105, n=10, born=102), proc(110, n=1, born=102),
                proc(115, name="rustc", n=15, born=102), proc(120, name="rustc", n=16, born=102),
                proc(125, pid=11), proc(130, name="rustc", n=30, born=102),
                proc(135, name="ld", n=2, born="", disk=False), proc(140, name="ld", n=3, born="", disk=False)]
        result = report(rows)["processes"]
        self.assertEqual(result["cargo"]["resets"], 2)
        self.assertEqual(result["rustc"]["cpu_ns"], 14)
        self.assertEqual(result["ld"]["unconfirmed_intervals"], 1)
        self.assertIsNone(result["ld"]["read_bytes"])
        self.assertIsNone(result["ld"]["written_bytes"])

    def test_public_output_has_only_allowlisted_tools_and_relative_metrics(self):
        secret = "/private/example/secret"
        rows = [proc(100, pid=987654321, name=secret), proc(110)]
        result = report(rows, [request(101)])
        self.assertEqual(result["overlap"]["other"]["requests"], 1)
        for value in (secret, "987654321", "12345678901234", "timestamp_ns"):
            self.assertNotIn(value, json.dumps(result))

    def test_invalid_inputs(self):
        for rows, requests in (([proc(110), proc(100)], []), ([proc(100)] * 2, []),
                               ([proc(100, 10, 11), proc(100, 11, 10), proc(120)], []),
                               ([proc(110)[:-1]], []), ([proc(100, n=-1)], []), ([proc(110, born=120)], []),
                               ([], [request(110, "X")]), ([], [request(110, size=-1)])):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                report(rows, requests)
        with self.assertRaises(ValueError):
            report([], end=100)
        with self.assertRaises(ValueError):
            timeline.summarize(StringIO("bad header\n"), StringIO(""), 1, 2)


if __name__ == "__main__":
    unittest.main()
