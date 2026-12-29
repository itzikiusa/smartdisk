import unittest
import apfs_cost


class EstimateTests(unittest.TestCase):
    def test_legacy_and_adjusted_totals(self):
        self.assertEqual(apfs_cost.host(dict(stat_allocated_bytes=8192)), 8192)
        row = dict(stat_allocated_bytes=8192, apfs_unique_bytes=4096, full_clone_bytes=4096,
                   full_clone_count=1, files=2, logical_bytes=8000, apfs_clone_tracking=True)
        self.assertEqual(apfs_cost.host(row), 4096)
        for key, value in (("apfs_unique_bytes", 4095), ("full_clone_bytes", -1), ("stat_allocated_bytes", 9000),
                           ("full_clone_count", 0), ("full_clone_count", 2), ("apfs_clone_tracking", False)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                apfs_cost.host(dict(row, **{key: value}))
        item = dict(native_allocation=row, native_bytes=4096, native_files=2, native_logical=8000)
        apfs_cost.check_split(item)
        with self.assertRaises(ValueError):
            apfs_cost.check_split(dict(item, native_bytes=8192))
        with self.assertRaises(ValueError):
            apfs_cost.host(dict(stat_allocated_bytes=4096, apfs_unique_bytes=4096))
