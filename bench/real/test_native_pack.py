"""Exercise only new private directories on local APFS."""
import os
import json
from pathlib import Path
import random
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import native_pack as np
import native_edit
from apfs_usage import Allocation


@unittest.skipUnless(sys.platform == "darwin", "requires macOS APFS")
class NativePack(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.source = self.tmp / "input"
        self.source.mkdir(mode=0o700)
        self.nested = self.source / "lib"
        self.nested.mkdir()
        self.dest = self.tmp / "packed"
        self.file = self.nested / "build.rlib"
        self.data = b"frozen crate\n" * 12800
        self.file.write_bytes(self.data)

    def test_reads_keep_compression_writes_leave_source_unchanged(self):
        self.file.chmod(0o700)
        ns = 1734112222333444555
        os.utime(self.file, ns=(ns, ns))
        result = np.pack(self.source, self.dest)
        target = self.dest / self.file.relative_to(self.source)
        self.assertTrue(result["verified"])
        self.assertLess(result["packed_bytes"], result["source_bytes"])
        self.assertEqual(result["logical_bytes"], len(self.data))
        self.assertEqual((result["compressed_files"], result["cloned_files"]), (1, 0))
        self.assertAlmostEqual(result["copy_wall_ms"] + result["verify_wall_ms"], result["wall_ms"])
        self.assertEqual(target.stat().st_mtime_ns, ns)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
        self.assertEqual(target.read_bytes(), self.data)
        self.assertTrue(target.stat().st_flags & np.COMPRESSED)
        with target.open("r+b") as writer:
            writer.seek(91)
            writer.write(b"!")
            writer.flush()
            os.fsync(writer.fileno())
        self.assertEqual(target.read_bytes(), self.data[:91] + b"!" + self.data[92:])
        self.assertEqual(self.file.read_bytes(), self.data)
        self.assertEqual(self.file.stat().st_mtime_ns, ns)
        self.assertEqual(set(self.tmp.iterdir()), {self.source, self.dest})

    def test_mapped_read_and_one_byte_edit_in_a_disposable_copy(self):
        work = self.tmp / "fixture"
        work.mkdir()
        record = native_edit.exercise(work, self.file)
        self.assertTrue(record["verified"])
        self.assertEqual(record["edit_bytes"], 1)
        self.assertEqual(record["checked_bytes"], len(self.data))
        self.assertEqual(record["states"]["mapped"], record["states"]["read"])
        self.assertTrue(record["states"]["read"]["compressed"])
        self.assertEqual(self.file.read_bytes(), self.data)

    def test_clone_zero_sparse_and_unsuitable_files(self):
        huge = self.source / "large"
        with huge.open("xb") as f:
            f.truncate(8 * np.CHUNK)
        self.file.write_bytes(random.Random(719).randbytes(12288))
        (self.source / "δ\n文件").write_bytes(b"small")
        (self.source / "nothing").touch()
        (self.source / "empty-dir").mkdir()
        result = np.pack(self.source, self.dest)
        self.assertEqual(result["files"], 4)
        self.assertEqual(result["cloned_files"], 4)
        self.assertEqual(result["compressed_files"], 0)
        self.assertEqual((self.dest / "large").stat().st_blocks, huge.stat().st_blocks)
        self.assertEqual((self.dest / "δ\n文件").read_bytes(), b"small")
        self.assertTrue((self.dest / "empty-dir").is_dir())

    def test_oversize_preserves_shared_stream_with_public_target(self):
        with patch.object(np, "MAX_CANDIDATE", len(self.data)):
            result = np.pack(self.source, self.dest)
        other = self.dest / "lib/build.rlib"
        self.assertEqual((result["cloned_files"], result["compressed_files"]), (1, 0))
        self.assertNotEqual(self.file.stat().st_ino, other.stat().st_ino)
        allocation = Allocation()
        for f in (self.file, other):
            allocation.visit(f, f.stat())
        self.assertEqual(allocation.copies, 1)
        self.assertEqual(allocation.fields()["apfs_unique_bytes"], result["source_bytes"])

    def test_never_replace_a_destination_or_follow_a_redirect(self):
        self.dest.write_bytes(b"keep")
        alias = self.tmp / "alias"
        alias.symlink_to(self.source)
        broken = self.tmp / "dangling"
        broken.symlink_to(self.tmp / "uncreated")
        for source, dest in ((self.source, self.dest), (alias, self.tmp / "new"),
                             (self.source, broken), (self.source, self.source / "nested"),
                             (self.source, alias / "test"), (self.source, self.source)):
            with self.subTest(source=source, dest=dest), self.assertRaises(ValueError):
                np.pack(source, dest)
        self.assertEqual(self.dest.read_bytes(), b"keep")
        self.assertTrue(broken.is_symlink())
        self.assertFalse((self.tmp / "uncreated").exists())

    def test_no_special_entries_or_cross_directory_links(self):
        outsider = self.tmp / "outside"
        outsider.write_bytes(b"preserve this")
        name = self.nested / "redirect"
        for create in (lambda: name.symlink_to(outsider), lambda: name.symlink_to(self.tmp),
                       lambda: os.link(outsider, name), lambda: os.mkfifo(name)):
            create()
            try:
                with self.assertRaises(ValueError):
                    np.pack(self.source, self.dest)
                self.assertFalse(self.dest.exists())
            finally:
                name.unlink()
        self.assertEqual(outsider.read_bytes(), b"preserve this")

    def test_cargo_metadata_aliases_stay_linked_only_inside_the_new_tree(self):
        one = self.source / "build/metadata.rmeta"
        one.parent.mkdir()
        os.link(self.file, one)
        os.link(self.file, self.source / "second")
        result = np.pack(self.source, self.dest)
        self.assertEqual((result["files"], result["hard_link_aliases"]), (1, 2))
        self.assertEqual(result["logical_bytes"], len(self.data))
        self.assertEqual(result["source_bytes"], self.file.stat().st_blocks * 512)
        outputs = [self.dest / p for p in ("build/metadata.rmeta", "lib/build.rlib", "second")]
        self.assertEqual(len({p.stat().st_ino for p in outputs}), 1)
        self.assertFalse(outputs[0].samefile(self.file))
        self.assertEqual(outputs[0].stat().st_nlink, 3)
        self.assertEqual(result["packed_bytes"], outputs[0].stat().st_blocks * 512)
        outputs[1].write_bytes(b"modified")
        self.assertTrue(all(p.read_bytes() == b"modified" for p in outputs))
        self.assertEqual(one.read_bytes(), self.data)
        self.assertEqual(self.file.stat().st_nlink, 3)

    def test_group_with_one_alias_outside_stops_before_copying(self):
        os.link(self.file, self.source / "second")
        os.link(self.file, self.tmp / "outside")
        with self.assertRaisesRegex(ValueError, "hard link outside"):
            np.pack(self.source, self.dest)
        self.assertFalse(self.dest.exists())
        self.assertEqual((self.tmp / "outside").read_bytes(), self.data)

    def test_same_metadata_and_bytes_do_not_hide_changed_link_groups(self):
        import native_apfs
        from workloads import VerificationError
        for root, groups in [(self.source, ("ab", "cd")), (self.dest, ("ac", "bd"))]:
            if root == self.dest:
                root.mkdir()
                (root / "lib").mkdir()
                (root / "lib/build.rlib").write_bytes(self.data)
            for first, second in groups:
                (root / first).write_bytes(b"identical")
                os.link(root / first, root / second)
            for entry in [*root.rglob("*"), root]:
                os.utime(entry, ns=(123456789, 123456789))
        with self.assertRaisesRegex(ValueError, "hard link groups"):
            np.verify(self.source, self.dest, np.inventory(self.source)[0])
        with self.assertRaisesRegex(VerificationError, "hard link group"):
            native_apfs.verify_copy(self.source, self.dest)

    def test_cannot_stage_inside_a_case_alias_or_shared_parent(self):
        alias = self.tmp / "INPUT" / "LIB"
        if alias.is_dir():
            with self.assertRaises(ValueError):
                np.pack(self.source, alias / "new")
            self.assertEqual(list(self.nested.iterdir()), [self.file])
        shared = self.tmp / "shared"
        shared.mkdir()
        shared.chmod(0o770)
        with self.assertRaises(ValueError):
            np.pack(self.source, shared / "new")
        self.assertEqual(list(shared.iterdir()), [])

    def test_file_with_extra_metadata_keeps_it_via_clone(self):
        name = "org.smartdisk.test.attribute"
        subprocess.run(["/usr/bin/xattr", "-w", name, "untouched", self.file], check=True)
        result = np.pack(self.source, self.dest)
        self.assertEqual((result["compressed_files"], result["cloned_files"]), (0, 1))
        for f in (self.file, self.dest / "lib/build.rlib"):
            self.assertEqual(subprocess.check_output(["/usr/bin/xattr", "-p", name, f]).strip(), b"untouched")
            self.assertEqual(f.read_bytes(), self.data)

    def test_isolated_cli_roundtrip_and_existing_name(self):
        def invoke(*extra, success=True):
            program = Path(__file__).resolve().with_name("copy_cache.py")
            result = subprocess.run([sys.executable, "-I", "-B", program, "--json", self.source, self.dest, *extra],
                                    cwd=self.tmp, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0 if success else 1, result.stderr)
            if success:
                return json.loads(result.stdout)
            self.assertFalse(result.stdout)
            self.assertIn("did not complete", result.stderr)

        invoke("--compare", success=False)
        self.assertFalse(self.dest.exists())
        first = invoke()
        self.assertTrue(first["verified"])
        invoke(success=False)
        reread = invoke("--compare")
        self.assertTrue(all(value == first[k] for k, value in reread.items()))
        target = self.dest / "lib/build.rlib"
        target.write_bytes(b"?" + self.data[1:])
        before = self.file.stat()
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
        invoke("--compare", success=False)
        self.assertEqual(self.file.read_bytes(), self.data)

    def test_changed_output_same_length_and_timestamp(self):
        original = np.assemble

        def corrupt(source, entries, names, processed, output):
            count = original(source, entries, names, processed, output)
            file = output / self.file.relative_to(self.source)
            before = file.stat()
            with file.open("r+b") as stream:
                stream.write(b"?")
            os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns))
            return count

        with patch.object(np, "assemble", corrupt), self.assertRaisesRegex(ValueError, "bytes changed"):
            np.pack(self.source, self.dest)
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.file.read_bytes(), self.data)

    def test_late_destination_or_input_change(self):
        original = np.verify

        def race(*args):
            result = original(*args)
            self.dest.mkdir()
            (self.dest / "keep").write_bytes(b"stay")
            return result

        with patch.object(np, "verify", race), self.assertRaises(FileExistsError):
            np.pack(self.source, self.dest)
        self.assertEqual((self.dest / "keep").read_bytes(), b"stay")

        def change(*args):
            self.file.touch()
            (self.nested / "extra").touch()
            return original(*args)

        with patch.object(np, "verify", change), self.assertRaises(ValueError):
            np.pack(self.source, self.tmp / "second")
        self.assertFalse((self.tmp / "second").exists())

    def test_no_publish_if_verified_output_is_replaced(self):
        original = np.verify

        def change(source, output, entries):
            result = original(source, output, entries)
            output.rename(output.with_name("old"))
            output.mkdir()
            return result

        with patch.object(np, "verify", change), self.assertRaisesRegex(ValueError, "output changed"):
            np.pack(self.source, self.dest)
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.file.read_bytes(), self.data)

    def test_no_space_or_failed_system_copier_never_publishes(self):
        with patch.object(np.shutil, "disk_usage", return_value=type("Space", (), dict(free=1024))()):
            with self.assertRaisesRegex(ValueError, "insufficient"):
                np.pack(self.source, self.dest)
        with patch.object(np, "compress", side_effect=OSError("interrupted")):
            with self.assertRaisesRegex(OSError, "interrupted"):
                np.pack(self.source, self.dest)
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.file.read_bytes(), self.data)
