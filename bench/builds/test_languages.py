"""Synthetic checks for languages.py. No compiler, external source, mount or Git command."""

import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile
import zlib

import languages as lang


class LanguageTests(unittest.TestCase):
    def setUp(self):
        tree = tempfile.TemporaryDirectory(prefix="smartdisk-languages-")
        self.addCleanup(tree.cleanup)
        self.root = Path(tree.name).resolve()
        self.device = self.root.stat().st_dev
        self.stores = {profile: self.root / profile for profile in lang.PROFILES}

    def test_volume_policy_controls_creation_and_rejects_drift(self):
        row = dict(id="go", engine="rust", engine_build="abc", codec="lzbitmap", block_bytes=65536,
                   shared_blocks=True, capacity_bytes=2**31, cleanup_pending=False, physical_bytes=100,
                   verification_required=False)
        helper = Mock()
        helper.check.return_value = row
        target = self.root / "store"
        lang.Volume(helper, target, "go")
        helper.check.assert_called_once_with("create", target, "go", False, "go", "2")
        with self.assertRaises(lang.Failure):
            lang.Volume(helper, target, "go", ("lzmesh", 128, False))
        row.update(codec="lzmesh", block_bytes=131072, shared_blocks=False)
        volume = lang.Volume(helper, target, "go", ("lzmesh", 128, False))
        helper.check.assert_called_with("create", target, "go", False, "go", "2",
                                        "--codec", "lzmesh", "--block-kib", "128", "--dedup", "off")
        helper.check.side_effect = [dict(row, shared_blocks=True), row]
        with self.assertRaises(lang.Failure), volume.attached("build"):
            self.fail("ignored the measured storage settings")
        helper.check.assert_called_with("eject", target, "go", False)
        self.assertEqual(volume.verifications, [])

    def test_dedicated_defaults_and_overrides_preserve_unselected_keys(self):
        def keys(profile, *flags):
            env = lang.redirects(self.root, self.root, profile, *flags)
            self.assertEqual(env.pop("SMARTDISK_VOLUME"), str(self.root))
            return set(env)

        cargo = {"CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR"}
        self.assertEqual(keys("go"), {"GOCACHE", "GOMODCACHE"})
        self.assertEqual(keys("rust"), cargo)
        self.assertEqual(keys("builds"), cargo | {"GOCACHE"})
        for profile in ("builds", "go"):
            self.assertEqual(keys(profile, "go", "modules"), {"GOMODCACHE"})
            self.assertEqual(keys(profile, "go", "build"), {"GOCACHE"})
            self.assertEqual(keys(profile, "go", "both"), keys("go"))
        for profile in ("builds", "rust"):
            self.assertEqual(keys(profile, "rust", "home"), {"CARGO_HOME"})
            self.assertEqual(keys(profile, "rust", "build"), cargo)
            self.assertEqual(keys(profile, "rust", "both"), cargo | {"CARGO_HOME"})
        for args in (("go", "rust", "both"), ("rust", "go", "both"), ("builds", "rust", "modules")):
            with self.assertRaises(lang.Failure):
                keys(*args)

    def test_cargo_paths_are_per_project_and_download_paths_are_shared(self):
        a, b = (lang.cache_paths(self.root, self.root / name) for name in ("a", "b"))
        digest = hashlib.sha256(os.fsencode(self.root / "a")).hexdigest()[:32]
        self.assertEqual(a["CARGO_TARGET_DIR"], self.root / "cargo" / digest / "target")
        self.assertEqual(a["CARGO_BUILD_BUILD_DIR"], self.root / "cargo" / digest / "intermediates")
        self.assertNotEqual(a["CARGO_TARGET_DIR"], b["CARGO_TARGET_DIR"])
        for key in ("CARGO_HOME", "GOCACHE", "GOMODCACHE"):
            self.assertEqual(a[key], b[key])

    def test_launch_arguments_and_folder_override(self):
        folders = {name: self.root / ("with spaces " + name) for name in lang.LANGUAGES}
        document = lang.rule_document(folders)
        self.assertEqual({item["extension"] for item in document["rules"] if "folder" in item}, {"go", "rust"})
        prefix = lang.route("tool", self.stores, "rules", "rust", True, ("--rust-caches", "both"), True)
        self.assertEqual(prefix, ["tool", "run-build", "rules", "out/test.legacy", *self.stores.values(),
                                  "--rust-caches", "both", "--"])
        for profile in lang.LANGUAGES:
            self.assertEqual(lang.route("tool", self.stores, "rules", profile),
                             ["tool", "run", self.stores[profile], "--"])

    def test_local_proxy_and_git_objects_are_deterministic(self):
        proxy = self.root / "proxy"
        archive = lang.go_proxy(proxy)
        self.assertEqual(archive, lang.go_proxy(self.root / "other"))
        expected = f"{lang.MODULE}@{lang.VERSION}/"
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            self.assertEqual(z.read(expected + "catalog.txt"), lang.CATALOG)
            self.assertEqual(z.read(expected + "library.go"), lang.GO_LIB)
            self.assertEqual(z.read(expected + "go.mod"),
                             (proxy / lang.MODULE / "@v" / (lang.VERSION + ".mod")).read_bytes())
        repo = self.root / "fixture.git"
        lang.rust_origin(repo)

        def read(oid, kind):
            data = zlib.decompress((repo / "objects" / oid[:2] / oid[2:]).read_bytes())
            self.assertEqual(hashlib.sha1(data).hexdigest(), oid)
            header, body = data.split(b"\0", 1)
            self.assertEqual(header, f"{kind} {len(body)}".encode())
            return body

        commit = read((repo / "refs/heads/main").read_text().strip(), "commit")
        tree = read(commit.splitlines()[0].split()[1].decode(), "tree")
        files = {}
        while tree:
            entry, tail = tree.split(b"\0", 1)
            files[entry] = read(tail[:20].hex(), "blob")
            tree = tail[20:]
        self.assertEqual(files, {b"100644 Cargo.toml": lang.MANIFEST, b"100644 catalog.txt": lang.CATALOG,
                                 b"100644 lib.rs": lang.RUST_LIB})

    def test_only_local_fixtures_can_supply_dependencies(self):
        tools = dict(go="go", rustc="rustc", cargo="cargo")
        with patch.dict(os.environ, {"CARGO_REGISTRY_TOKEN": "unused", "GOPRIVATE": "unused"}):
            for name in lang.LANGUAGES:
                trial = lang.Trial(self.root, name, 1, tools)
                with patch.object(lang, "execute") as invoke:
                    trial.command("a", ["fetch"], fetch=True)
                    trial.command("b", ["build"])
                    fetch, build = [call.args[2] for call in invoke.call_args_list]
                    self.assertNotIn("CARGO_REGISTRY_TOKEN", build)
                    self.assertNotIn("GOPRIVATE", build)
                    self.assertEqual(fetch["GIT_ALLOW_PROTOCOL"], "file")
                    self.assertEqual(build["CARGO_NET_OFFLINE"], "true")
                    self.assertEqual(build["GOPROXY"], "off")
                    if name == "go":
                        self.assertEqual(fetch["GOPROXY"], trial.origin.as_uri())
                        self.assertEqual(fetch["GOSUMDB"], "off")
                    else:
                        self.assertNotIn("GOSUMDB", fetch)
                        self.assertIn(trial.origin.as_uri(), (trial.trees["a"] / "Cargo.toml").read_text())

    def test_compiler_status_and_isolated_dependency_rebuild(self):
        go = (lang.APP + "\n" + lang.MODULE + "\n").encode()
        self.assertEqual(lang.go_status(go), (False, False))
        self.assertEqual(lang.go_status(lang.APP.encode()), (False, True))
        self.assertEqual(lang.go_status(b""), (True, True))
        events = [
            dict(reason="compiler-artifact", target=dict(name="cache_dep"), fresh=True, filenames=["dep.rlib"]),
            dict(reason="compiler-artifact", target=dict(name="cache-app"), fresh=False, executable="app"),
            dict(reason="build-finished", success=True)]
        actual = lang.cargo_artifacts("\n".join(map(json.dumps, events)).encode())
        self.assertEqual(actual, (False, True, Path("app"), Path("dep.rlib")))
        lang.check_fresh("switch", "go", False, True)
        lang.check_fresh("switch", "rust", False, False)
        for args in (("switch", "go", False, False), ("switch", "rust", False, True),
                     ("final_a", "go", False, True), ("edit_b", "rust", True, True)):
            with self.assertRaises(lang.Failure):
                lang.check_fresh(*args)

    def test_sizes_avoid_counting_hard_links_twice_and_detect_corruption(self):
        paths = {key: self.root / key for key in ("a", "b")}
        for path in paths.values():
            path.mkdir()
        file = paths["a"] / "cache"
        file.write_bytes(b"abcd")
        os.link(file, paths["b"] / "other")
        sizes = lang.sizes(paths, self.device)
        self.assertEqual(sizes["logical_bytes"], 4)
        self.assertEqual(sizes["caches"]["b"]["files"], 0)
        token = lang.fingerprint(file, self.device)
        file.write_bytes(b"abce")
        self.assertNotEqual(lang.fingerprint(file, self.device), token)
        (paths["b"] / "link").symlink_to(file)
        with self.assertRaises(lang.Failure):
            lang.sizes(paths, self.device)

    def test_sharing_is_verified_separately_from_physical_bytes(self):
        sharing = dict(slots=10, objects=8, stored_bytes=2000, unshared_bytes=2500)
        self.assertEqual(lang.sharing(dict(sharing=sharing, physical_bytes=12345)), sharing)
        for changed in (dict(slots=7), dict(objects=10), dict(stored_bytes=2800), dict(stored_bytes=False)):
            with self.assertRaises(lang.Failure):
                lang.sharing({"sharing": dict(sharing, **changed)})

    def test_cleanup_does_not_chmod_before_unmount_or_follow_a_link(self):
        marker = self.root / "host-go/cache/go/pkg/mod"
        marker.mkdir(parents=True)
        identity = self.device, self.root.stat().st_ino
        marker.chmod(0o500)
        try:
            with patch.object(lang, "check_offline", side_effect=RuntimeError), self.assertRaises(RuntimeError):
                lang.cleanup(self.root, identity)
            self.assertFalse(marker.stat().st_mode & 0o200)
            with patch.object(lang, "check_offline"), patch.object(lang, "remove_verified_scratch") as cleaner:
                with self.assertRaises(lang.Failure):
                    lang.cleanup(self.root, (self.device, 0))
                cleaner.assert_not_called()
                lang.cleanup(self.root, identity)
                cleaner.assert_called_once_with(self.root, identity)
                self.assertTrue(marker.stat().st_mode & 0o200)
                marker.rmdir()
                marker.symlink_to(self.root)
                with self.assertRaises(lang.Failure):
                    lang.cleanup(self.root, identity)
                cleaner.assert_called_once()
        finally:
            if marker.is_dir() and not marker.is_symlink():
                marker.chmod(0o700)


if __name__ == "__main__":
    unittest.main()
