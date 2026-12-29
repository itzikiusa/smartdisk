"""Check what the APFS probe charges for independent and shared file data."""
import ctypes
from itertools import permutations
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import apfs_usage as probe


class DataForkTests(unittest.TestCase):
    def test_linker_overallocation_is_kept_in_either_order(self):
        # Each file also owns 4 KiB outside the data fork. A reservation
        # beyond logical EOF differs across otherwise identical clones.
        for order in permutations((4096, 8192, 16384)):
            usage = probe.Allocation()
            with self.subTest(order=order), patch.object(probe.sys, "platform", "darwin"), \
                    patch.object(probe, "data_fork", side_effect=[(42, n) for n in order]):
                for n in order:
                    info = SimpleNamespace(st_blocks=n // 512 + 8, st_size=3900, st_mode=stat.S_IFREG, st_dev=1)
                    usage.visit("clone", info)
                self.assertEqual(usage.fields(), dict(stat_allocated_bytes=40960, apfs_unique_bytes=28672,
                                                      full_clone_count=2, full_clone_bytes=12288,
                                                      apfs_clone_tracking=True))

    def test_short_incomplete_wrong_inode_or_negative_return_is_rejected(self):
        def fill(_name, _attrs, buf, _length, _opts):
            ctypes.memmove(buf, raw, len(raw))
            return 0
        valid = [probe.RESPONSE.size, *probe.BITMAP, 42, 4096, 35]
        info = SimpleNamespace(st_ino=42)
        with patch.object(probe, "_attributes", fill, create=True):
            raw = probe.RESPONSE.pack(*valid)
            self.assertEqual(probe.data_fork("file", info), (35, 4096))
            for index, value in ((0, 12), (1, 0), (4, 0), (5, 0), (6, 41), (7, -1)):
                record = valid[:]
                record[index] = value
                raw = probe.RESPONSE.pack(*record)
                with self.subTest(index=index), self.assertRaises(ValueError):
                    probe.data_fork("file", info)

    def test_different_devices_and_nondata_forks_are_charged(self):
        a = probe.Allocation()
        info = SimpleNamespace(st_blocks=16, st_size=256, st_mode=stat.S_IFREG, st_dev=1)
        with patch.object(probe.sys, "platform", "darwin"), patch.object(probe, "data_fork", return_value=(44, 4096)):
            a.visit("first", info)
            a.visit("clone", info)
            info.st_dev = 2
            a.visit("different-device", info)
            self.assertEqual(a.fields(), dict(stat_allocated_bytes=24576, apfs_unique_bytes=20480,
                                              full_clone_count=1, full_clone_bytes=4096, apfs_clone_tracking=True))
            info.st_size += 1
            with self.assertRaises(ValueError):
                a.visit("raced", info)

    @unittest.skipUnless(sys.platform == "darwin", "APFS")
    def test_native_clone_independent_copy_hardlink_and_diverged_clone(self):
        from run import tree
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "target"
            target.mkdir()
            original, clone = target / "original", target / "clone"
            original.write_bytes(os.urandom(1048576))
            os.link(original, target / "hardlink")
            (target / "independent").write_bytes(original.read_bytes())
            subprocess.run(["/bin/cp", "-c", original, clone], check=True)
            cost = tree(root)
            self.assertEqual((cost["full_clone_count"], cost["files"]), (1, 3))
            self.assertEqual(cost["full_clone_bytes"], original.stat().st_size)
            self.assertEqual(cost["apfs_unique_bytes"], cost["stat_allocated_bytes"] - original.stat().st_size)
            with clone.open("r+b") as changed:
                changed.seek(8192)
                changed.write(bytes((original.read_bytes()[8192] ^ 1,)))
                changed.flush()
                os.fsync(changed.fileno())
            changed = tree(root)
            self.assertEqual(changed["full_clone_count"], 0)
            self.assertEqual(changed["apfs_unique_bytes"], changed["stat_allocated_bytes"])
