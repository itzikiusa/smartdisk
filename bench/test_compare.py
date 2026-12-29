import unittest
import compare
from workloads import VerificationError


class ComparisonTests(unittest.TestCase):
    def test_round_balance(self):
        for start in (0, 3):
            rows = compare.ORDERS[start:start+3]
            for i in range(3):
                self.assertEqual({t[i] for t in rows}, set(compare.SIDES))
        self.assertEqual(len(set(compare.ORDERS)), 6)

    def test_absolute_median_includes_new_image_allocation(self):
        base = dict(timings_ms=dict(total=4), logical_bytes=200, file_blocks_bytes=240)
        candidate = dict(base, timings_ms=dict(total=5), metrics=dict(cpu_ms=3, peak_rss_bytes=100),
                         checkpoints=[dict(physical_bytes=80), dict(physical_bytes=100, used_bytes=210)])
        row = dict(native=base, blood=candidate, rust=candidate)
        summary = compare.summarize([row], False)["blood"]
        self.assertEqual(summary["apfs_ratio"], 2.4)
        self.assertEqual(summary["logical_ratio"], 2)
        self.assertEqual(summary["inner_apfs_ratio"], 2.1)
        self.assertEqual(summary["overhead_pct"]["total"], 25)
        self.assertEqual(summary["paired_overhead_pct"]["total"], 25)

    def test_peak_is_absolute_cpu_is_incremental(self):
        before = dict(peak_rss_bytes=60, user_cpu_us=300, system_cpu_us=200, errors=0)
        after = dict(peak_rss_bytes=100, user_cpu_us=600, system_cpu_us=900, errors=0)
        result = compare.metric_delta(before, after)
        self.assertEqual(result["peak_rss_bytes"], 100)
        self.assertEqual(result["cpu_ms"], 1)
        for invalid in (dict(after, errors=1), dict(after, user_cpu_us=1)):
            with self.assertRaises(VerificationError):
                compare.metric_delta(before, invalid)

    def test_heap_gauges_are_absolute_and_can_decrease(self):
        before = dict(peak_rss_bytes=60, user_cpu_us=200, system_cpu_us=300, errors=0,
                      heap_bytes_in_use=8500, heap_bytes_allocated=16000, heap_blocks_in_use=33)
        after = dict(before, heap_bytes_in_use=4200, heap_bytes_allocated=12000, heap_blocks_in_use=17)
        result = compare.metric_delta(before, after)
        for field in ("heap_bytes_in_use", "heap_bytes_allocated", "heap_blocks_in_use"):
            self.assertEqual(result[field], after[field])


if __name__ == "__main__":
    unittest.main()
