"""Tiny synthetic fixtures. The byte-copy codec and fixed clocks avoid any performance run."""

import contextlib
import ctypes
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bytype
import native
import run


class Echo:
    @staticmethod
    def encode(dst, capacity, src, length):
        if length > capacity:
            return 0
        ctypes.memmove(dst, src, length)
        return length

    decode = encode

    def scratch_stats(self):
        return {"allocated_bytes": 0}


class FixedTimer:
    def call(self, method, *args):
        return method(*args)

    def report(self, size):
        return dict(wall_seconds=1, cpu_seconds=1, mib_per_s=size / run.CHUNK)


class TypeSweepTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.builds, self.sources, self.cache = [self.root / k for k in ("artifacts", "sources", "cache")]
        for path in (self.builds, self.sources, self.cache):
            path.mkdir()
        for suffix in ("rlib", "rmeta", "dylib", "a", "o"):
            (self.builds / ("private-name." + suffix)).write_bytes(b"private-input")
        binary = self.builds / "private-binary"
        binary.write_bytes(b"abc")
        binary.chmod(0o700)
        os.link(binary, self.builds / "private-hardlink")
        (self.builds / "readme").write_bytes(b"ignored")
        (self.builds / "link.o").symlink_to(binary)
        for extension in ("rs", "swift", "ts", "png", "txt"):
            (self.sources / ("private-file." + extension)).write_bytes(b"code")
        self.bucket = self.cache / "ab"
        self.bucket.mkdir()
        self.cache_file = self.key("0", "a")
        self.cache_file.write_bytes(b"action")
        self.modules = self.root / "private-modules"
        self.registry = self.root / "private-registry"

    def key(self, digit, suffix="d"):
        return self.bucket / ("ab" + digit * 62 + "-" + suffix)

    def dependencies(self):
        module = "git.example/private-lib"
        files = {
            "go_module_source": self.modules / (module + "@v1.2.3") / "src/private-file.go",
            "go_module_zip": self.modules / "cache/download" / module / "@v/v1.2.3.zip",
            "cargo_registry_source": self.registry / "src/private-index/private-crate-1.0/src/lib.rs",
            "cargo_registry_crate": self.registry / "cache/private-index/private-crate-1.0.crate",
        }
        for index, path in enumerate(files.values(), start=1):
            path.parent.mkdir(parents=True)
            path.write_bytes(b"private-content" * index)
        return files

    def invoke(self, major=27, cache=True, modules=False, registry=False):
        args = ["bytype.py", "--sources", str(self.sources), "--builds", str(self.builds)]
        if cache:
            args.extend(["--go-cache", str(self.cache)])
        if modules:
            args.extend(["--go-modules", str(self.modules)])
        if registry:
            args.extend(["--cargo-registry", str(self.registry)])
        output = io.StringIO()
        with patch.object(sys, "argv", args), patch.object(sys, "platform", "darwin"), \
                patch.object(bytype.platform, "mac_ver", return_value=(str(major), "", "")), \
                patch.object(native.c, "CDLL", return_value=None), patch.object(native, "Apple", return_value=Echo()), \
                patch.object(run, "Timer", FixedTimer), contextlib.redirect_stdout(output):
            code = bytype.main()
        for token in (str(self.root), "private-", self.cache_file.name, "git.example", "v1.2.3"):
            self.assertNotIn(token, output.getvalue())
        report = json.loads(output.getvalue())
        self.assertEqual(report["verified"], code == 0)
        return report

    def test_groups_and_older_codec_availability(self):
        result = self.invoke(26, cache=False)
        self.assertTrue(result["verified"], result)
        self.assertEqual(set(result["groups"]), set(bytype.BUILD_TYPES) | {"source"})
        self.assertNotIn("go_modules_requested", result)
        self.assertNotIn("cargo_registry_requested", result)
        self.assertEqual(result["groups"]["source"]["source"]["logical_bytes"], 12)
        self.assertEqual(result["groups"]["executable"]["source"]["logical_bytes"], 3)
        self.assertEqual(result["groups"]["o"]["source"]["files"], 1)
        self.assertEqual(set(result["unavailable"]), {"lzmesh", "lzraven"})
        for group in result["groups"].values():
            self.assertEqual(len(group["rows"]), 6)
            self.assertEqual(group["sample"]["method"], "full")

    def test_cache_layout_skips_links_duplicates_placeholders_and_non_cache_files(self):
        os.link(self.cache_file, self.key("1"))
        self.key("2").symlink_to(self.cache_file)
        self.key("3").mkdir()
        executable = self.key("3") / "private-executable"
        executable.write_bytes(b"binary")
        self.key("4").write_bytes(b"data")
        self.key("5").write_bytes(b"placeholder")
        inode = self.key("5").stat().st_ino
        (self.bucket / "private-name").write_bytes(b"ignored")
        (self.bucket / ("c" * 64 + "-a")).write_bytes(b"wrong prefix")
        before = {file: file.stat().st_mtime_ns for file in (self.cache_file, executable)}
        with patch.object(bytype, "dataless", side_effect=lambda info: info.st_ino == inode):
            result = self.invoke()
        self.assertTrue(result["verified"], result)
        go = result["groups"]["go"]
        self.assertEqual(go["source"]["files"], 3)
        self.assertEqual(go["sample"]["logical_bytes"], 16)
        self.assertEqual(len(go["rows"]), 10)
        self.assertEqual(before, {file: file.stat().st_mtime_ns for file in before})
        self.assertEqual(self.cache_file.read_bytes(), b"action")

    def test_cache_changes_between_passes_fail_closed(self):
        original = bytype.go_items
        calls = []

        def changing_cache(path, digest):
            if calls:
                os.utime(self.cache_file, (20, 20))
            calls.append(path)
            return original(path, digest)

        with patch.object(bytype, "go_items", side_effect=changing_cache):
            result = self.invoke()
        self.assertFalse(result["verified"])
        self.assertIn("cache changed", result["error"])
        self.assertNotIn("groups", result)

    def test_refuses_linked_cache_root(self):
        link = self.root / "alias"
        link.symlink_to(self.cache)
        self.cache = link
        result = self.invoke()
        self.assertFalse(result["verified"])
        self.assertIn("symbolic link", result["error"])

    def test_dependency_sources_and_archives_are_separate_and_read_only(self):
        files = self.dependencies()
        go = files["go_module_source"].parent
        rust = files["cargo_registry_source"].parent
        for path in (
            self.modules / "cache/vcs/private@v1/secret.go", self.modules / "cache/vcs/private.zip",
            self.modules / "cache/download/private@v1/secret.go", self.modules / "private.go",
            self.modules / "other/private.zip", go / "other.zip", go / ".git/secret.go",
            go / "config/secret.go", go / "credentials.go", go / "vcs/private.go",
            self.registry / "index/private.rs", self.registry / "index/private.crate",
            self.registry / "credentials.toml", self.registry / "config.toml",
            self.registry / "cache/other.rs", rust / "other.crate", rust / ".cargo/config.rs",
            rust / ".hg/secret.rs", rust / "credentials/secret.rs", rust / "private.toml",
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"private-decoy")
        (go / "other.go").symlink_to(self.modules / "private.go")
        (rust / "other").symlink_to(self.registry / "index")
        os.link(self.modules / "private.go", go / "hardlink.go")
        os.mkfifo(rust / "pipe.rs")
        placeholder = go / "placeholder.go"
        placeholder.write_bytes(b"private-placeholder")
        placeholder_id = placeholder.stat().st_ino
        before = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in files.values()}
        opened = []
        original = bytype.Item.open

        def observe(item):
            if self.modules in item.path.parents or self.registry in item.path.parents:
                opened.append(item.path)
            return original(item)

        with patch.object(bytype.Item, "open", observe), \
                patch.object(bytype, "dataless", side_effect=lambda info: info.st_ino == placeholder_id):
            result = self.invoke(modules=True, registry=True)
        self.assertTrue(result["verified"], result)
        self.assertEqual(result["sample_mib"], 16)
        self.assertTrue(result["go_modules_requested"])
        self.assertTrue(result["cargo_registry_requested"])
        self.assertCountEqual(opened, files.values())
        for key, path in files.items():
            group = result["groups"][key]
            self.assertEqual(group["source"]["files"], 1)
            self.assertEqual(group["sample"]["requested_mib"], 16)
            self.assertEqual(group["sample"]["logical_bytes"], len(before[path][1]))
            self.assertEqual(group["sample"]["files_read"], 1)
            self.assertEqual(len(group["rows"]), 10)
            self.assertEqual((path.stat().st_mtime_ns, path.read_bytes()), before[path])

    def test_optional_dependency_switches_do_not_read_the_other_cache(self):
        files = self.dependencies()
        for modules in (False, True):
            with self.subTest(modules=modules):
                result = self.invoke(major=26, cache=False, modules=modules, registry=not modules)
                self.assertTrue(result["verified"], result)
                selected = {k for k in files if k.startswith("go_") == modules}
                self.assertEqual(set(result["groups"]), set(bytype.BUILD_TYPES) | {"source"} | selected)
                for key in selected:
                    self.assertEqual(len(result["groups"][key]["rows"]), 6)

    def test_linked_dependency_scopes_and_empty_inputs_fail_closed(self):
        files = self.dependencies()
        outside = self.root / "private-other"
        (self.modules / "cache/download").rename(outside)
        (self.modules / "cache/download").symlink_to(outside)
        with patch.object(bytype, "dependency_items") as scan:
            result = self.invoke(modules=True)
            scan.assert_not_called()
        self.assertFalse(result["verified"])
        self.assertNotIn("groups", result)
        files["cargo_registry_crate"].write_bytes(b"")
        result = self.invoke(registry=True)
        self.assertFalse(result["verified"])
        self.assertNotIn("groups", result)
        alias = self.root / "private-alias"
        alias.symlink_to(self.registry)
        self.registry = alias
        result = self.invoke(registry=True)
        self.assertFalse(result["verified"])
        self.assertIn("symbolic link", result["error"])

    def test_dependency_changes_between_passes_discard_the_report(self):
        files = self.dependencies()
        original = bytype.dependency_items
        calls = []

        def changing(path, digest, **scope):
            if calls:
                os.utime(files["go_module_source"], (20, 20))
            calls.append(path)
            return original(path, digest, **scope)

        with patch.object(bytype, "dependency_items", side_effect=changing):
            result = self.invoke(modules=True)
        self.assertFalse(result["verified"])
        self.assertIn("cache changed", result["error"])
        self.assertNotIn("groups", result)


if __name__ == "__main__":
    unittest.main()
