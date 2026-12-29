"""Exercise a newly generated cache. All projects and homes are disposable."""
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import prepare_cargo as seed


@unittest.skipUnless(sys.platform == "darwin", "requires macOS APFS")
class FreshCache(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.parent = self.tmp / "private user's caches"
        self.parent.mkdir(mode=0o700)
        self.src = self.tmp / "workspace"
        (self.src / "src").mkdir(parents=True)
        (self.src / "Cargo.toml").write_text('[package]\nname="seed-app"\nversion="0.1.0"\nedition="2021"\n')
        (self.src / "Cargo.lock").write_text('version = 4\n\n[[package]]\nname = "seed-app"\nversion = "0.1.0"\n')
        self.previous = self.src / "target/debug/seed-app"
        self.previous.parent.mkdir(parents=True)
        self.previous.write_bytes(b"previous build")
        (self.src / "src/lib.rs").write_text('pub static DATA: [u8; 1000000] = [42; 1000000];\n')
        self.write_source(1)
        self.tool = self.tmp / "toolchain/bin/cargo"
        self.tool.parent.mkdir(parents=True)
        self.tool.touch()
        self.tool.with_name("rustc").touch()
        self.options = SimpleNamespace(package="seed-app", bin=None, parent=self.parent, cargo=self.tool, jobs=2)

    def write_source(self, n):
        (self.src / "src/main.rs").write_text(
            'fn main() { println!("{}", seed_app::DATA[0] + ' + str(n) + '); }\n')

    def mock_seed(self, **callbacks):
        """Fake compilation only. Copy, verification and directory exchange remain real."""
        def compile_once(command, project, env, root, binary, *, reuse):
            if not reuse:
                binary.parent.mkdir(parents=True)
                binary.write_bytes(b"first")
                cache = root / "intermediates"
                cache.mkdir()
                (cache / "large").write_bytes(b"frozen\n" * 100000)
                os.link(cache / "large", cache / "alias")
                if "before_pack" in callbacks:
                    callbacks["before_pack"](root)
            elif "after_pack" in callbacks:
                return callbacks["after_pack"](root)
            return {"item": 1}, b"first"

        with patch.object(seed, "preflight", return_value=self.parent.lstat()), \
                patch.object(seed, "compile_once", side_effect=compile_once):
            return seed.seed(self.options)

    def test_retirement_keeps_the_selected_copy_and_unrelated_entries(self):
        sentinel = self.parent / "another cache"
        sentinel.write_text("unrelated")
        result = self.mock_seed()
        root = Path(result["cache"])
        self.assertLess(result["active_bytes"], result["original_bytes"])
        self.assertEqual({f.name for f in root.iterdir()}, {"target", "intermediates"})
        self.assertEqual((root / "intermediates/large").read_bytes(), b"frozen\n" * 100000)
        self.assertTrue((root / "intermediates/large").samefile(root / "intermediates/alias"))
        self.assertEqual(sentinel.read_text(), "unrelated")
        self.assertEqual(self.previous.read_bytes(), b"previous build")

    def test_different_fresh_output_keeps_original_and_copy(self):
        with self.assertRaisesRegex(ValueError, "different artifacts"):
            self.mock_seed(after_pack=lambda _: ({"item": 1}, b"other"))
        root, = self.parent.iterdir()
        for name in ("intermediates", "staging"):
            self.assertEqual((root / name / "large").read_bytes(), b"frozen\n" * 100000)

    def test_late_file_is_never_removed(self):
        def extra(root):
            (root / "staging/keep").write_bytes(b"new data")
            return {"item": 1}, b"first"

        with self.assertRaisesRegex(ValueError, "temporary build changed"):
            self.mock_seed(after_pack=extra)
        root, = self.parent.iterdir()
        self.assertEqual((root / "staging/keep").read_bytes(), b"new data")
        self.assertTrue((root / "staging/large").exists())

    def test_unexpected_external_link_leaves_existing_work_untouched(self):
        with self.assertRaisesRegex(ValueError, "unsupported link"):
            self.mock_seed(before_pack=lambda r: (r / "intermediates/escape").symlink_to(self.previous))
        self.assertEqual(self.previous.read_bytes(), b"previous build")

    def test_interrupted_copy_does_not_retire_any_source(self):
        with patch.object(seed.apfs, "pack", side_effect=OSError("no space")), self.assertRaises(OSError):
            self.mock_seed()
        root, = self.parent.iterdir()
        self.assertEqual((root / "intermediates/large").read_bytes(), b"frozen\n" * 100000)

    def test_invalid_parent_binary_or_environment_before_any_build(self):
        link = self.tmp / "alias"
        link.symlink_to(self.parent)
        with patch.object(seed.sp, "check_output", side_effect=["cargo 1.100.0", "rustc 1.100.0"]):
            for parent, binary in [(link, "demo"), (self.src, "demo"), (self.src / "src", "demo"),
                                   (self.parent, "../x"), (self.parent, "$x"), (self.parent, "-p")]:
                with self.assertRaises(ValueError):
                    seed.preflight(self.tool, "demo", binary, parent, self.src)
            with patch.dict(os.environ, {"CARGO_TARGET_DIR": str(self.src / "target")}), self.assertRaises(ValueError):
                seed.preflight(self.tool, "demo", "demo", self.parent, self.src)
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_bad_freshness_wrong_path_or_no_build_record(self):
        binary = self.previous
        artifact = dict(reason="compiler-artifact", fresh=True, package_id="local",
                        target=dict(name="seed-app", kind=["bin"]),
                        executable=str(binary), filenames=[str(binary)])
        complete = dict(reason="build-finished", success=True)
        for rec in [[artifact], [dict(artifact, fresh=False), complete],
                    [dict(artifact, filenames=[str(self.tool)]), complete],
                    [dict(artifact, executable=str(self.tool)), complete], [complete],
                    [artifact, dict(complete, success=False)]]:
            response = SimpleNamespace(stdout="\n".join(map(json.dumps, rec)).encode())
            with patch.object(seed.sp, "run", return_value=response), self.assertRaises(ValueError):
                seed.compile_once(["cargo"], self.src, {}, self.src, binary, reuse=True)

    @unittest.skipUnless(os.environ.get("SMARTDISK_SEED_CARGO"), "opt-in installed toolchain test")
    def test_real_reuse_then_rebuild_in_the_seeded_directory(self):
        tool = Path(os.environ["SMARTDISK_SEED_CARGO"])
        env = dict(PATH="/usr/bin:/bin:/usr/sbin:/sbin", HOME=str(self.tmp), CARGO_HOME=str(self.tmp / "cargo"),
                   TMPDIR=str(self.tmp))
        run = sp.run([sys.executable, "-I", "-B", seed.__file__, "--cargo", tool, "--package", "seed-app",
                      "--parent", self.parent, "--jobs", "2", "--json"],
                     cwd=self.src, env=env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        result = json.loads(run.stdout)
        self.assertGreaterEqual(result["fresh"], 2)
        self.assertLess(result["active_bytes"], result["original_bytes"])
        self.assertEqual(self.previous.read_bytes(), b"previous build")
        active = Path(result["cache"])
        for n in (1, 2):
            if n > 1:
                self.write_source(n)
            output = sp.check_output([*result["command"], "--message-format=json"], cwd=self.src,
                                     env=dict(env, **result["settings"]), text=True)
            events = [e for e in map(json.loads, output.splitlines()) if e.get("executable")]
            self.assertEqual([e["fresh"] for e in events], [n == 1])
            binary = active / "target/debug/seed-app"
            self.assertEqual(events[0]["executable"], str(binary))
            self.assertEqual(sp.check_output([binary], text=True), str(42 + n) + "\n")
            self.assertEqual(self.previous.read_bytes(), b"previous build")


if __name__ == "__main__":
    unittest.main()
