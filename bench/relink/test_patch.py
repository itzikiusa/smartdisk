"""Exercise the Darwin staging tool only inside disposable APFS directories."""
import json
import os
from pathlib import Path
import select
import stat
import subprocess
import sys
import tempfile
import unittest


SOURCE = Path(__file__).resolve().with_name("patch.c")
BLOCK = 16 * 1024
WINDOW = 1024 * 1024

# Compile a separate test binary. The regular tool has no test switches.
# Simulate a storage layer reporting success while damaging an unchanged
# byte, a short read/write, a refused clone and a failed flush.
FAULTS = r"""
#include <sys/types.h>
#include <sys/clonefile.h>
#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
static int fault(const char *name) {
    const char *selected = getenv("PATCH_TEST_ERROR");
    return selected && !strcmp(selected, name);
}
static ssize_t test_read(int fd, void *dst, size_t n, off_t off) {
    if (fault("short_read")) return 0;
    static int paused = 0;
    if (!paused && fault("pause")) {
        paused = 1;
        char byte = 'R';
        if (write(STDERR_FILENO, &byte, 1) != 1 || read(STDIN_FILENO, &byte, 1) != 1)
            return -1;
    }
    return pread(fd, dst, n, off);
}
static ssize_t test_write(int fd, const void *src, size_t n, off_t off) {
    if (fault("short_write")) return (ssize_t)n - 1;
    ssize_t written = pwrite(fd, src, n, off);
    if (written > 0 && fault("damage")) {
        unsigned char byte = 0xac;
        if (pwrite(fd, &byte, 1, 0) != 1) return -1;
    }
    return written;
}
#define pwrite test_write
#define pread test_read
#define fclonefileat(...) (fault("clone") ? (errno = ENOTSUP, -1) : fclonefileat(__VA_ARGS__))
#define fsync(...) (fault("sync") ? (errno = EIO, -1) : fsync(__VA_ARGS__))
"""


def snapshot(path):
    info = path.lstat()
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_nlink, info.st_mtime_ns,
            info.st_ctime_ns, path.read_bytes())


@unittest.skipUnless(sys.platform == "darwin", "Darwin clonefile and local APFS required")
class PatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tools = tempfile.TemporaryDirectory(prefix="relink-tools-")
        cls.addClassCleanup(tools.cleanup)
        build = Path(tools.name).resolve()
        cls.tool = build / "patch"
        cls.fault_tool = build / "faults"
        shim = build / "faults.h"
        shim.write_text(FAULTS)
        cc = ["clang", "-O3", "-Wall", "-Wextra", "-Werror"]
        subprocess.run([*cc, SOURCE, "-o", cls.tool], check=True)
        subprocess.run([*cc, "-include", shim, SOURCE, "-o", cls.fault_tool], check=True)

    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix="relink-files-")
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name).resolve()
        self.folder = self.root / "private stage"
        self.folder.mkdir(mode=0o700)
        self.stage = self.folder / "artifact"
        self.old, self.new = self.root / "old", self.root / "new"

    @staticmethod
    def write(path, data, mode=0o700):
        path.write_bytes(data)
        path.chmod(mode)

    def invoke(self, *, seed=False, fail=False, fault=None, new=None, old=None, stage=None):
        tool = self.fault_tool if fault else self.tool
        argv = [tool, new or self.new, "-" if seed else (old or self.old), stage or self.stage]
        result = subprocess.run(argv, capture_output=True, timeout=20, text=True,
                                env=dict(os.environ, PATCH_TEST_ERROR=fault or ""))
        if fail:
            self.assertGreater(result.returncode, 0, result)
            self.assertFalse(result.stdout, result)
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertIs(report["verified"], True)
        self.assertIs(report["cloned"], not seed)
        self.assertEqual(report["bytes"], self.new.stat().st_size)
        self.assertEqual(report["old_bytes"], 0 if seed else self.old.stat().st_size)
        self.assertEqual(report["block_bytes"], BLOCK)
        for key in ("compare_ns", "copy_ns", "clone_ns", "sync_ns", "verify_ns"):
            self.assertIs(type(report[key]), int)
            self.assertGreaterEqual(report[key], 0)
        self.assertEqual(self.stage.read_bytes(), self.new.read_bytes())
        self.assertEqual(self.stage.stat().st_mode, self.new.stat().st_mode)
        self.assertEqual(self.stage.stat().st_nlink, 1)
        self.assertFalse(self.stage.samefile(self.new))
        if not seed:
            self.assertFalse(self.stage.samefile(self.old))
        return report

    def test_first_generation_is_an_independent_complete_copy(self):
        self.write(self.new, b"x" * (WINDOW + 17), 0o751)
        before = snapshot(self.new)
        report = self.invoke(seed=True)
        self.assertEqual(report["write_calls"], 2)
        self.assertEqual(report["changed_bytes"], WINDOW + 17)
        self.assertEqual(report["clone_ns"], 0)
        self.assertEqual(report["compare_ns"], 0)
        self.assertEqual(before, snapshot(self.new))

    def test_identical_read_only_hardlinked_old(self):
        self.write(self.old, b"a" * (WINDOW + 5), 0o500)
        os.link(self.old, self.root / "cargo-link")
        self.write(self.new, self.old.read_bytes(), 0o755)
        before = snapshot(self.old)
        report = self.invoke()
        self.assertEqual((report["write_calls"], report["changed_bytes"]), (0, 0))
        self.assertEqual(before, snapshot(self.old))
        self.assertEqual(before, snapshot(self.root / "cargo-link"))

    def test_adjacent_and_sparse_changes_include_short_final_block(self):
        content = bytearray(b"a" * (WINDOW + 11))
        self.write(self.old, content)
        os.link(self.old, self.root / "cargo-link")
        for index in (BLOCK, 3 * BLOCK - 1, 4 * BLOCK, WINDOW + 10):
            content[index] ^= 1
        self.write(self.new, content, 0o555)
        before = snapshot(self.old), snapshot(self.new)
        report = self.invoke()
        self.assertEqual(report["write_calls"], 3)
        self.assertEqual(report["changed_bytes"], 3 * BLOCK + 11)
        self.assertEqual(before, (snapshot(self.old), snapshot(self.new)))

    def test_grow_and_shrink_across_window_boundary(self):
        for suffix in (1, 177, WINDOW + 7):
            for growing in (True, False):
                with self.subTest(suffix=suffix, growing=growing):
                    short = b"s" * (WINDOW - 1)
                    long = short + b"e" * suffix
                    self.write(self.old, short if growing else long)
                    self.write(self.new, long if growing else short)
                    before = snapshot(self.old)
                    report = self.invoke()
                    self.assertEqual(report["changed_bytes"], suffix if growing else 0)
                    self.assertEqual(before, snapshot(self.old))
                    self.stage.unlink()

    def test_signed_binaries_keep_distinct_code_and_signatures(self):
        # Only these two locally compiled, disposable fixtures are executed.
        # Prime the old inode's signature cache before producing its clone.
        for path, code in ((self.old, 10), (self.new, 11)):
            subprocess.run(["clang", "-x", "c", "-", "-o", path], text=True, check=True,
                           input=f"int main(void) {{ return {code}; }}\n")
            subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", path], check=True,
                           capture_output=True)
        self.assertEqual(subprocess.run([self.old]).returncode, 10)
        self.invoke()
        for path, code in ((self.stage, 11), (self.old, 10), (self.new, 11)):
            subprocess.run(["/usr/bin/codesign", "--verify", "--strict", path], check=True)
            self.assertEqual(subprocess.run([path]).returncode, code)

    def test_never_replace_existing_destination_or_follow_a_link(self):
        self.write(self.old, b"previous")
        self.write(self.new, b"complete")
        previous = snapshot(self.old), snapshot(self.new)
        for seed in (False, True):
            self.write(self.stage, b"unrelated")
            before = snapshot(self.stage)
            self.invoke(seed=seed, fail=True)
            self.assertEqual(snapshot(self.stage), before)
            self.stage.unlink()
            for target in (self.old, self.new, self.root / "missing"):
                self.stage.symlink_to(target)
                self.invoke(seed=seed, fail=True)
                self.assertEqual(os.readlink(self.stage), str(target))
                self.stage.unlink()
        self.assertEqual(previous, (snapshot(self.old), snapshot(self.new)))

    def test_reject_symlink_components_and_nonprivate_directory(self):
        self.write(self.new, b"new")
        self.write(self.old, b"old")
        link = self.root / "redirect"
        link.symlink_to(self.root)
        for key, path in (("stage", self.stage), ("new", self.new), ("old", self.old)):
            with self.subTest(key=key):
                self.invoke(fail=True, **{key: link / path.relative_to(self.root)})
        link.unlink()
        link.symlink_to(self.old)
        self.invoke(old=link, fail=True)
        self.invoke(new=link, fail=True)
        self.folder.chmod(0o755)
        self.invoke(fail=True)
        self.assertFalse(self.stage.exists())

    def test_reject_empty_special_or_linked_new_input(self):
        self.write(self.new, b"new")
        self.write(self.old, b"old")
        empty, fifo = self.root / "empty", self.root / "fifo"
        self.write(empty, b"")
        os.mkfifo(fifo)
        for path in (empty, fifo, self.root):
            self.invoke(new=path, fail=True)
            self.invoke(old=path, fail=True)
        self.invoke(old=self.new, fail=True)
        os.link(self.new, self.root / "unexpected-link")
        self.invoke(fail=True)
        self.assertFalse(self.stage.exists())

    def test_reject_elevated_and_nonexecutable_modes(self):
        self.write(self.new, b"new")
        self.write(self.old, b"old")
        for path in (self.new, self.old):
            for mode in (0o600, 0o4700, 0o2700, 0o1700):
                path.chmod(mode)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
                self.invoke(fail=True)
            path.chmod(0o700)
        self.assertFalse(self.stage.exists())

    def test_unsupported_xattrs_and_quarantine(self):
        self.write(self.new, b"new")
        self.write(self.old, b"old")
        for key in ("new", "old"):
            for name in ("example.extra", "com.apple.quarantine"):
                path = self.root / (key + "-" + name)
                self.write(path, b"with attributes")
                mark = "0081;12345678;Test;"
                subprocess.run(["/usr/bin/xattr", "-w", name, mark, path], check=True)
                self.invoke(fail=True, **{key: path})
                value = subprocess.check_output(["/usr/bin/xattr", "-p", name, path], text=True)
                self.assertEqual(value.strip(), mark)
        self.assertFalse(self.stage.exists())

    def test_concurrent_truncation_and_same_byte_replacements(self):
        # The separate fault binary pauses at its first pread. Only this
        # test process changes the disposable files while they are pinned.
        for action in ("truncate", "old", "new", "stage"):
            with self.subTest(action=action):
                self.write(self.old, b"a" * BLOCK)
                self.write(self.new, b"b" * BLOCK)
                proc = subprocess.Popen([self.fault_tool, self.new, self.old, self.stage],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        env=dict(os.environ, PATCH_TEST_ERROR="pause"))
                try:
                    self.assertTrue(select.select([proc.stderr], [], [], 10)[0])
                    self.assertEqual(proc.stderr.read(1), b"R")
                    if action == "truncate":
                        os.truncate(self.new, 1)
                    else:
                        victim = getattr(self, action)
                        replacement = self.root / "replacement"
                        self.write(replacement, victim.read_bytes(), stat.S_IMODE(victim.stat().st_mode))
                        os.replace(replacement, victim)
                        unchanged = snapshot(victim)
                    stdout, stderr = proc.communicate(b"C", timeout=20)
                    self.assertGreater(proc.returncode, 0, stderr)
                    self.assertFalse(stdout)
                    if action != "truncate":
                        self.assertEqual(snapshot(victim), unchanged)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    proc.communicate()
                self.stage.unlink()

    def test_no_fallback_on_clone_error_or_cleanup_on_io_failure(self):
        self.write(self.new, b"a" * BLOCK + b"new")
        self.write(self.old, b"a" * BLOCK + b"old")
        before = snapshot(self.old), snapshot(self.new)
        self.invoke(fail=True, fault="clone")
        self.assertFalse(self.stage.exists())
        for fault in ("short_write", "short_read", "sync", "damage"):
            with self.subTest(fault=fault):
                detail = self.invoke(fail=True, fault=fault)
                if fault == "damage":
                    self.assertIn("staged bytes differ", detail)
                self.assertEqual(before, (snapshot(self.old), snapshot(self.new)))
                self.assertTrue(self.stage.is_file())
                self.stage.unlink()


if __name__ == "__main__":
    unittest.main()
