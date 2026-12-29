"""Launcher contract tests with a stand-in compiler and ordinary temporary directories."""
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("cargo_edit_launcher", Path(__file__).with_name("run.py"))
launcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(launcher)


class LaunchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = root = Path(temporary.name).resolve()
        self.project = root / "two words"
        self.project.mkdir()
        (self.project / "Cargo.toml").touch()
        (self.project / "Cargo.lock").touch()
        self.volume = root / "store" / "Volume"
        self.volume.mkdir(parents=True)
        (self.volume.parent / "image.sdb").touch()
        self.native = root / "scratch"
        self.cargo = root / "bin/cargo"
        self.helper = root / "patch"
        self.cargo.parent.mkdir()
        for path in (self.cargo, self.cargo.with_name("rustc"), self.helper):
            path.write_text("mock")
            path.chmod(0o700)
        self.pin = os.open(self.volume, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.pin)
        os.set_inheritable(self.pin, True)
        self.key = hashlib.sha256(os.fsencode(self.project)).hexdigest()[:32]
        self.base = self.volume / "cargo" / self.key
        env = dict(HOME=str(root), CARGO_HOME=str(root / "cargo-home"),
                   CARGO_TARGET_DIR=str(self.base / "target"), CARGO_BUILD_BUILD_DIR=str(self.base / "intermediates"),
                   SMARTDISK_VOLUME=str(self.volume))
        self.env = env.copy()
        self.online = self.mock(patch.object(launcher, "check_online"))
        self.mock(patch.dict(os.environ, env, clear=True))
        self.mock(patch.object(Path, "cwd", return_value=self.project))
        self.mock(patch.object(launcher.sp, "check_output", side_effect=self.helper_command))
        self.cargo_run = self.mock(patch.object(launcher.sp, "run", side_effect=self.compiler))
        self.mode = "compressed-final"
        self.version = "1.99.1"
        self.state = "new"
        self.generation = 0
        self.hash_override = None
        self.verifies = 0

    def mock(self, p):
        result = p.start()
        self.addCleanup(p.stop)
        return result

    def launch(self, command, *flags):
        argv = [command, "--cargo", str(self.cargo), "--bin", "sample-bin",
                "--native", str(self.native), "--mode", self.mode, *flags]
        if self.mode == "compressed-final":
            argv += ["--patch", str(self.helper)]
        return launcher.Launch(launcher.parse(argv))

    def helper_command(self, args, **kwargs):
        if args[-1] == "--version":
            return args[0].name + " " + self.version + " (mock)"
        target, build, name = args[-3:]
        env = kwargs["env"]
        self.assertEqual(str(target), env["CARGO_TARGET_DIR"])
        self.assertEqual(str(build), env["CARGO_BUILD_BUILD_DIR"])
        self.assertEqual(name, "sample-bin")
        if "--init" in args:
            if self.mode == "compressed-final":
                for path in (self.native, target, build):
                    path.mkdir(mode=0o700)
            self.assertTrue(all(p.is_dir() for p in (build, target)))
            return b""
        self.assertTrue("--verify" in args or "--verify-cargo" in args)
        self.verifies += 1
        data = (target / "debug" / name).read_bytes()
        return json.dumps(dict(verified=True, generation=self.generation, binary_bytes=len(data),
                               sha256=self.hash_override or hashlib.sha256(data).hexdigest(),
                               same_inode=False)).encode()

    def compiler(self, args, *, stdout, env, pass_fds):
        self.assertEqual(args[:4], [self.cargo, "build", "--offline", "--locked"])
        self.assertIn(self.pin, pass_fds)
        self.assertEqual(env["CARGO_HOME"], os.environ["CARGO_HOME"])
        self.assertEqual(env["RUSTC"], str(self.cargo.with_name("rustc")))
        self.assertEqual(env["RUSTC_WRAPPER"], "")
        target, build = Path(env["CARGO_TARGET_DIR"]), Path(env["CARGO_BUILD_BUILD_DIR"])
        self.assertEqual(build.parent.parent, self.volume)
        if self.mode == "compressed-final":
            self.assertEqual(env["SMARTDISK_DELTA_SCRATCH"], str(self.native))
            self.assertEqual(env["SMARTDISK_DELTA_PATCH"], str(self.helper))
            self.assertEqual(target.parent, build.parent)
        else:
            self.assertEqual(target, self.native)
            self.assertEqual(env["SMARTDISK_HOTLINK_BIN"], "sample-bin")
        (build / "debug/deps").mkdir(parents=True, exist_ok=True)
        public = target / "debug/sample-bin"
        public.parent.mkdir(exist_ok=True)
        if self.state == "error":
            return SimpleNamespace(stdout=b"", returncode=101)
        if self.state == "new":
            self.generation += 1
            public.write_text(f"generation {self.generation}")
            public.chmod(0o700)
        if self.state.startswith("reclone"):
            old = public.stat()
            copy = public.with_suffix(".replacement")
            copy.write_bytes(public.read_bytes())
            copy.chmod(0o755 if self.state == "reclone-mode" else 0o700)
            os.utime(copy, ns=(old.st_atime_ns, old.st_mtime_ns))
            copy.replace(public)
        artifact = dict(reason="compiler-artifact", target=dict(name="sample-bin", kind=["bin"]),
                        executable=str(public), fresh=self.state == "reuse" or self.state.startswith("reclone"))
        return SimpleNamespace(stdout=json.dumps(artifact).encode(), returncode=0)

    def workflow(self):
        self.assertEqual(self.launch("init").run()[0], 0)
        code, first = self.launch("build").run()
        self.assertEqual((code, first["generation"]), (0, 1))
        self.assertGreaterEqual(first["verify_seconds"], 0)
        self.assertGreaterEqual(first["cargo_seconds"], 0)
        self.state = "reuse"
        self.assertTrue(self.launch("build").run()[1]["reused"])
        self.state = "error"
        self.assertEqual(self.launch("build").run()[0], 101)
        self.state = "new"
        self.assertEqual(self.launch("build").run()[1]["generation"], 2)
        self.assertEqual(self.verifies, 4)
        self.assertFalse(self.base.exists())
        self.assertEqual(dict(os.environ), self.env)

    def test_compressed_final(self):
        self.workflow()
        self.assertFalse(list(self.native.iterdir()))

    def test_native_final(self):
        self.mode = "native-final"
        self.version = "1.100.0"
        self.workflow()

    def test_repinned_public_copy_accepted_only_with_verified_bytes(self):
        self.launch("init").run()
        self.launch("build").run()
        self.state = "reclone"
        for _ in range(2):
            self.assertTrue(self.launch("build").run()[1]["reused"])
        self.hash_override = "0" * 64
        with self.assertRaisesRegex(ValueError, "changed on failure or reuse"):
            self.launch("build").run()

    def test_split_republication_pins_metadata_too(self):
        self.mode = "native-final"
        self.launch("init").run()
        self.launch("build").run()
        self.state = "reclone"
        self.assertTrue(self.launch("build").run()[1]["reused"])
        self.state = "reclone-mode"
        with self.assertRaisesRegex(ValueError, "changed on failure or reuse"):
            self.launch("build").run()

    def test_pin_and_both_cache_paths_required(self):
        os.set_inheritable(self.pin, False)
        with self.assertRaisesRegex(ValueError, "volume pin"):
            self.launch("init")
        os.set_inheritable(self.pin, True)
        for key in ("CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR"):
            with patch.dict(os.environ, {key: str(self.root)}), self.assertRaisesRegex(ValueError, "rust-caches"):
                self.launch("init")

    def test_refuse_legacy_and_mismatched_settings(self):
        self.version = "1.98.0"
        with self.assertRaisesRegex(ValueError, "1.99.1"):
            self.launch("init")
        self.version = "1.99.1"
        for key in ("RUSTC_WRAPPER", "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER", "CARGO_BUILD_TARGET"):
            with patch.dict(os.environ, {key: "foreign"}), self.assertRaisesRegex(ValueError, "conflicting"):
                self.launch("init")
        config = self.project / ".cargo"
        config.mkdir()
        (config / "config.toml").write_text('[build]\nrustc-wrapper = "custom"\n')
        with self.assertRaisesRegex(ValueError, "wrapper"):
            self.launch("init")
        self.assertFalse(self.native.exists())

    def test_wrong_session_or_helper_never_runs_cargo(self):
        self.launch("init").run()
        with self.assertRaisesRegex(ValueError, "session"):
            self.launch("build", "--package", "different").run()
        self.helper.write_text("changed")
        with self.assertRaisesRegex(ValueError, "session"):
            self.launch("build").run()
        self.cargo_run.assert_not_called()

    def test_does_not_adopt_existing_paths(self):
        self.native.mkdir()
        with self.assertRaisesRegex(ValueError, "new native"):
            self.launch("init").run()
        self.assertFalse(list(self.native.iterdir()))

    def test_preexisting_output_and_concurrent_writers(self):
        first = self.launch("init")
        first.run()
        with (first.root / "session.json").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                self.launch("build").run()
        first.public.parent.mkdir()
        first.public.write_text("unmanaged")
        with self.assertRaisesRegex(ValueError, "unexpected outputs"):
            self.launch("build").run()
        self.assertEqual(first.public.read_text(), "unmanaged")
        self.cargo_run.assert_not_called()

    def test_tampered_public_file_fails_before_compiling(self):
        first = self.launch("init")
        first.run()
        self.launch("build").run()
        first.public.rename(self.root / "keep")
        first.public.write_bytes((self.root / "keep").read_bytes())
        first.public.chmod(0o700)
        with self.assertRaisesRegex(ValueError, "replaced"):
            self.launch("build").run()
        self.assertEqual(self.cargo_run.call_count, 1)

    def test_stale_verification_leaves_uncertain_session_closed(self):
        self.launch("init").run()
        self.launch("build").run()
        self.hash_override = "0" * 64
        self.state = "reuse"
        with self.assertRaisesRegex(ValueError, "changed on failure or reuse"):
            self.launch("build").run()
        with self.assertRaisesRegex(ValueError, "interrupted session"):
            self.launch("build").run()
        self.assertEqual(self.cargo_run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
