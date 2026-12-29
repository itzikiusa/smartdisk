"""Standard-library unit tests. No mounts, helper binaries or existing project files."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import records
import run


class Fixture(unittest.TestCase):
    def setUp(self):
        tree = tempfile.TemporaryDirectory()
        self.addCleanup(tree.cleanup)
        root = Path(tree.name).resolve()
        self.source = root / "private-source"
        self.scratch = root / "scratch"
        self.source.mkdir()
        self.scratch.mkdir()
        self.device = self.scratch.stat().st_dev
        self.origin = self.source / "secret-input"
        self.origin.write_bytes(b"never publish me")


class Files(Fixture):
    def test_sorted_selection_skips_aliases_links_devices_and_whole_files_over_budget(self):
        sub = self.source / "a"
        sub.mkdir()
        (sub / "x").write_bytes(b"123")
        (self.source / "b").write_bytes(b"1234")
        os.link(sub / "x", self.source / "c")
        (self.source / "d").symlink_to(sub / "x")
        (self.source / "e").symlink_to(sub)
        os.mkfifo(self.source / "f")
        (self.source / "z").write_bytes(b"45")
        items, summary = records.select(self.source, 5)
        self.assertEqual([str(i.path.relative_to(self.source)) for i in items], ["a/x", "z"])
        self.assertEqual(summary["skipped"], dict(links=2, over_limit=2, hardlink_duplicates=1,
                                                 special=1, dataless=0, other_device=0))
        self.assertEqual(summary["allocated_bytes"], sum(i.path.stat().st_blocks * 512 for i in items))
        self.assertEqual(summary["logical_bytes"], 5)
        with self.assertRaisesRegex(records.InvalidCorpus, "no nonempty"):
            records.select(self.source, 1)

    def test_skips_dataless_files_and_folders_without_opening_them(self):
        folder = self.source / "cloud"
        folder.mkdir()
        (folder / "placeholder").touch()
        (self.source / "offline").touch()
        hidden = {folder.stat().st_ino, (self.source / "offline").stat().st_ino}
        with patch.object(records, "dataless", side_effect=lambda info: info.st_ino in hidden):
            files, summary = records.select(self.source)
        self.assertEqual([i.path for i in files], [self.origin])
        self.assertEqual(summary["skipped"]["dataless"], 2)
        self.assertTrue(records.dataless(SimpleNamespace(st_flags=records.DATALESS)))

    def test_prunes_foreign_filesystems(self):
        mount = self.source / "foreign"
        mount.mkdir()
        (mount / "outside").write_bytes(b"other device")
        original_stat = os.stat

        def simulated_stat(name, *args, **kwargs):
            info = original_stat(name, *args, **kwargs)
            if name == "foreign" and kwargs.get("dir_fd") is not None:
                return SimpleNamespace(st_mode=info.st_mode, st_dev=info.st_dev + 1)
            return info

        with patch.object(os, "stat", side_effect=simulated_stat):
            files, summary = records.select(self.source)
        self.assertEqual([i.path for i in files], [self.origin])
        self.assertEqual(summary["skipped"]["other_device"], 1)

    def test_changed_source_and_wrong_destination_device_are_rejected(self):
        sample = records.Corpus(records.select(self.source)[0])
        with self.assertRaisesRegex(records.InvalidCorpus, "filesystem"):
            sample.write(self.scratch, self.device + 1, 0)
        self.assertFalse((self.scratch / "set-0").exists())
        self.origin.write_bytes(b"new")
        with self.assertRaisesRegex(records.InvalidCorpus, "source changed"):
            sample.write(self.scratch, self.device, 0)
        self.assertEqual(self.origin.read_bytes(), b"new")

    def test_native_reference_compared_directly_and_remount_copy_rehashed(self):
        sample = records.Corpus(records.select(self.source)[0])
        for n in (0, 1):
            sample.write(self.scratch, self.device, n)
            self.assertEqual(sample.verify(self.scratch, self.device, n)["files"], 1)
            copy = self.scratch / f"set-{n}" / "0"
            self.assertFalse(copy.samefile(self.origin))
            copy.write_bytes(b"x" * len(b"never publish me"))
            message = "native reference byte mismatch" if n == 0 else "digest mismatch"
            with self.assertRaisesRegex(records.InvalidCorpus, message):
                sample.verify(self.scratch, self.device, n)
        self.assertEqual(self.origin.read_bytes(), b"never publish me")

    def test_replacement_edits_exactly_midpoint_and_leaves_other_copies_intact(self):
        (self.source / "empty").touch()
        for i in range(20):
            (self.source / f"{i:02}").write_bytes(b"12345678")
        sample = records.Corpus(records.select(self.source)[0])
        with patch.object(records, "CHUNK", 4):
            for n in (0, 1, 2):
                sample.write(self.scratch, self.device, n)
            edit = sample.replace_subset(self.scratch, self.device, 2)
            self.assertEqual(edit, dict(files_replaced=2, bytes_rewritten=8 + len(b"never publish me")))
            self.assertEqual((self.scratch / "set-2/0").read_bytes(), b"12344678")
            self.assertEqual((self.scratch / "set-1/0").read_bytes(), b"12345678")
            for n in (0, 1, 2):
                self.assertEqual(sample.verify(self.scratch, self.device, n)["files"], 22)
        with self.assertRaisesRegex(records.InvalidCorpus, "deletion target"):
            sample.remove(self.scratch, self.device, 2)

    def test_deletion_refuses_symbolic_substitution(self):
        sample = records.Corpus(records.select(self.source)[0])
        for n in (0, 1):
            sample.write(self.scratch, self.device, n)
        copied = self.scratch / "set-1/0"
        copied.unlink()
        copied.symlink_to(self.origin)
        with self.assertRaisesRegex(records.InvalidCorpus, "unexpected entry"):
            sample.remove(self.scratch, self.device, 1)
        self.assertEqual(self.origin.read_bytes(), b"never publish me")
        self.assertTrue(copied.is_symlink())


class Lifecycle(Fixture):
    """Fake the volume helper only. Copy, comparison, edit and digest code all use real files."""

    def setUp(self):
        super().setUp()
        (self.source / "zero").touch()
        self.args = SimpleNamespace(tool=Path("unused"), source=self.source, scratch=self.scratch,
                                    copies=3, capacity=1, codec="lz4", block_kib=16, profile="builds",
                                    limit_mib=1, churn=True, reopen_with=None, reserve_gib=0)
        self.reader = {}
        self.calls = []
        self.corrupt_after_remount = False
        self.invalid_usage = False
        self.physical = 16384
        self.stderr = io.StringIO()
        patches = (patch.object(run, "Tool", return_value=self), patch.object(run, "check_online"),
                   patch.object(run, "check_offline"), patch.object(run, "remove_verified_scratch"))
        for p in patches:
            self.cleanup = p.start()
            self.addCleanup(p.stop)

    def invoke(self, action, store, *args):
        self.calls.append(action)
        self.assertEqual(store.parent.parent, self.scratch)
        self.assertEqual(store.parent.stat().st_mode & 0o777, 0o700)
        mount = store / "Volume"
        if action == "create":
            self.assertEqual(args, ("builds", "1", "--codec", "lz4", "--block-kib", "16"))
            self.assertFalse(store.exists())
            self.assertFalse((store.parent / "set-0").exists())
            mount.mkdir(parents=True)
        if self.corrupt_after_remount and action == "mount" and self.calls.count("mount") == 2:
            (mount / "set-1/0").write_bytes(b"z" * self.origin.stat().st_size)
        if action == "checkpoint":
            self.physical += 4096
        if action == "compact":
            self.physical -= 8192
        mounted = action in ("mount", "checkpoint")
        metrics = dict(user_cpu_us=1000, system_cpu_us=200, peak_rss_bytes=1000000, reads=5,
                       writes=2, read_bytes=10000, written_bytes=100, syncs=2, commits=1, errors=0)
        report = dict(path=str(store), mountpoint=str(mount), id="builds", mounted=mounted,
                    capacity_bytes=run.GIB, physical_bytes=self.physical, metrics=metrics if mounted else None,
                    used_bytes=str(self.source) if self.invalid_usage else (100000 if mounted else None),
                    codec="lz4", block_bytes=16384, shared_blocks=True, engine="rust", engine_build="test",
                    cleanup_pending=False, verification_required=False)
        if "verify" in self.calls:
            report.update(self.reader)
        return report

    def exercise(self):
        with contextlib.redirect_stderr(self.stderr):
            result = run.run(self.args)
        report = json.dumps(result, allow_nan=False)
        for token in (str(self.source), str(self.scratch), self.origin.name, "never publish me"):
            self.assertNotIn(token, report)
        self.assertEqual(self.origin.read_bytes(), b"never publish me")
        return result

    def test_churn_and_complete_backing_byte_ratios(self):
        result = self.exercise()
        self.assertTrue(result["verified"], result)
        self.assertEqual(self.calls, ["create", "mount", "checkpoint", "checkpoint", "checkpoint",
                                     "eject", "verify", "mount", "checkpoint", "checkpoint", "checkpoint",
                                     "eject", "verify", "compact", "verify", "mount", "eject", "verify"])
        self.assertEqual(result["remount_readback"]["files"], 6)
        self.assertEqual(result["config"]["engine_build"], "test")
        for number, copy in enumerate(result["copies"], 1):
            ck = copy["checkpoint"]
            self.assertEqual(ck["metrics"]["writes"], 2)
            self.assertEqual(ck["logical_per_physical_byte"],
                             number * self.origin.stat().st_size / (16384 + number * 4096))
            self.assertEqual(ck["projected_native_allocated_bytes"],
                             result["native"]["byte_comparison"]["allocated_bytes"] * number)
        churn = result["churn"]
        self.assertEqual(churn["replacement"]["files_replaced"], 1)
        self.assertEqual(churn["after_delete"]["live_copies"], 2)
        self.assertEqual(churn["remount_readback"]["files"], 4)
        self.assertEqual(churn["reclaimed_bytes"], 8192)
        self.assertEqual(result["final"]["files"], 4)
        self.cleanup.assert_called_once()

    def test_swapped_reader_keeps_the_original_profile_and_checks_every_file(self):
        self.args.reopen_with = Path("other")
        self.reader = dict(engine="blood", engine_build="reader")
        result = self.exercise()
        self.assertTrue(result["verified"], result)
        self.assertEqual(result["config"]["engine"], "rust")
        self.assertEqual(result["reader"]["engine"], "blood")
        self.assertEqual(result["remount_readback"]["files"], 6)
        self.assertEqual(result["after_readback"]["metrics"]["errors"], 0)

    def test_rejects_reader_reusing_the_original_engine(self):
        self.args.reopen_with = Path("other")
        result = self.exercise()
        self.assertFalse(result["verified"])
        self.assertIn("other engine", result["error"])
        self.assertEqual(self.calls[-1], "verify")

    def test_rejects_profile_changes_across_languages(self):
        self.args.reopen_with = Path("other")
        self.reader = dict(engine="blood", engine_build="reader", shared_blocks=False)
        result = self.exercise()
        self.assertFalse(result["verified"])
        self.assertIn("settings changed", result["error"])

    def test_space_guard_stops_before_the_next_copy_and_ejects(self):
        free = [SimpleNamespace(free=run.GIB), SimpleNamespace(free=run.GIB), SimpleNamespace(free=0)]
        with patch.object(run.shutil, "disk_usage", side_effect=free):
            result = self.exercise()
        self.assertFalse(result["verified"])
        self.assertIn("host space", result["error"])
        self.assertEqual(self.calls, ["create", "mount", "checkpoint", "eject"])

    def test_no_churn_uses_one_copy_and_preserves_all_files(self):
        self.args.churn = False
        self.args.copies = 1
        result = self.exercise()
        self.assertTrue(result["verified"], result)
        self.assertEqual(result["final"]["files"], 2)
        self.assertNotIn("churn", result)
        self.assertNotIn("compact", self.calls)
        self.cleanup.assert_called_once()

    def test_digest_failure_preserves_private_fixture_and_ejects(self):
        self.corrupt_after_remount = True
        result = self.exercise()
        self.assertFalse(result["verified"])
        self.assertEqual(result["error"], "copied file digest mismatch")
        self.assertEqual(result["stage"], "first_eject_and_remount")
        self.assertEqual(self.calls[-1], "eject")
        self.cleanup.assert_not_called()
        private, = self.scratch.iterdir()
        self.assertIn(str(private), self.stderr.getvalue())
        self.assertTrue((private / "store/Volume/set-1/0").is_file())

    def test_scratch_under_source_refused_before_any_writes(self):
        self.args.scratch = self.source
        result = self.exercise()
        self.assertFalse(result["verified"])
        self.assertEqual(result["stage"], "source_selection")
        self.assertEqual(self.calls, [])
        self.assertEqual(len(list(self.source.iterdir())), 2)

    def test_invalid_helper_data_rejected_without_including_raw_output(self):
        self.invalid_usage = True
        result = self.exercise()
        self.assertFalse(result["verified"])
        self.assertEqual(result["action"], "create")
        self.assertEqual(result["error"], "invalid volume usage")
        self.cleanup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
