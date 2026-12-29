"""Offline launcher tests with simulated Cargo JSON and an ordinary temporary directory."""

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("cargo_units", Path(__file__).with_name("run.py"))
launcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(launcher)
REFUSED = (launcher.VerificationError, ValueError, RuntimeError, OSError)


def cargo_json(public, fresh=False):
    return b"\n".join(json.dumps(event).encode() for event in (
        dict(reason="compiler-artifact", target=dict(kind=["lib"], name="dep"), fresh=True),
        dict(reason="compiler-artifact", target=dict(kind=["bin"], name="my-thing"),
             executable=str(public), fresh=fresh),
        dict(reason="build-finished", success=True),
    ))


class UnitPlacement(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.project = root / "project"
        self.volume = root / "store" / "volume"
        self.native = root / "private" / "trial"
        self.cargo = root / "bin" / "cargo"
        for path in (self.project, self.volume, self.native.parent, self.cargo.parent):
            path.mkdir(mode=0o700, parents=True)
        for name in ("Cargo.toml", "Cargo.lock"):
            (self.project / name).write_text("")
        for name in ("cargo", "rustc"):
            path = self.cargo.with_name(name)
            path.write_text("test fixture")
            path.chmod(0o700)

        self.pin = os.open(self.volume, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, self.pin)
        self.versions = {t: [t + " 1.100.0 (fixture)", 1, 2] for t in ("cargo", "rustc")}
        for p in (
            patch.dict(os.environ, {"HOME": str(root)}, clear=True),
            patch.object(Path, "cwd", return_value=self.project),
            patch.object(launcher, "placement", return_value=(self.volume / "unused", self.pin)),
            patch.object(launcher, "settings", return_value={}),
            patch.object(launcher, "toolchain", return_value=self.versions),
        ):
            p.start()
            self.addCleanup(p.stop)
        cargo = patch.object(launcher.sp, "run", side_effect=self.compiler)
        self.proc = cargo.start()
        self.addCleanup(cargo.stop)
        self.fresh = self.hardlink = self.corrupt = False
        self.republish = self.compile_error = False

    def session(self, action):
        return launcher.Session(SimpleNamespace(
            action=action, package="my-package", bin="my-thing", jobs=4,
            native=self.native, cargo=self.cargo,
        ))

    def compiler(self, argv, *, env, stdout, pass_fds):
        self.assertEqual([str(a) for a in argv], [
            str(self.cargo), "build", "--offline", "--locked", "--package", "my-package",
            "--bin", "my-thing", "--jobs", "4", "--message-format=json",
        ])
        self.assertIn(self.pin, pass_fds)
        self.assertNotIn("RUSTC_WRAPPER", env)
        self.assertNotIn("RUSTC_WORKSPACE_WRAPPER", env)
        self.assertNotIn("RUSTFLAGS", env)
        self.assertEqual(env["RUSTC"], str(self.cargo.with_name("rustc")))
        target = Path(env["CARGO_TARGET_DIR"])
        self.assertEqual(target, self.native / "target")
        build = Path(env["CARGO_BUILD_BUILD_DIR"])
        self.assertEqual(build.parent.parent, self.volume)
        package = build / "debug" / "build" / "my-package"
        self.assertTrue(package.is_symlink())
        self.assertEqual(package.resolve(), self.native / "package")
        public = target / "debug" / "my-thing"
        unit = package / "90a261021e166477"
        out = unit / "out"
        binary = out / "my_thing"
        if self.compile_error:
            if binary.exists():
                binary.unlink()
            return SimpleNamespace(returncode=101, stdout=b'{"reason":"build-finished","success":false}\n')
        if self.republish:
            old = public.stat()
            clone = public.with_name("new-copy")
            clone.write_bytes(b"broken" if self.corrupt else binary.read_bytes())
            clone.chmod(0o700)
            os.utime(clone, ns=(old.st_atime_ns, old.st_mtime_ns))
            clone.replace(public)
        if not self.fresh:
            unit.mkdir(mode=0o700, exist_ok=True)
            out.mkdir(mode=0o700, exist_ok=True)
            binary.write_bytes(b"result")
            binary.chmod(0o700)
            if self.hardlink:
                os.link(binary, public)
            else:
                public.write_bytes(b"broken" if self.corrupt else b"result")
                public.chmod(0o700)
        return SimpleNamespace(returncode=0, stdout=cargo_json(public, self.fresh))

    def test_build_fresh_and_verify(self):
        self.session("init").run()
        self.proc.assert_not_called()
        status, report = self.session("build").run()
        self.assertEqual(status, 0)
        self.assertFalse(report["fresh"])
        self.assertFalse(report["verified"])
        self.assertNotIn("sha256", report)
        self.assertEqual(report["rebuilt_artifacts"], 1)
        self.assertEqual(report["fresh_artifacts"], 1)
        self.fresh = True
        status, report = self.session("build").run()
        self.assertEqual(status, 0)
        self.assertTrue(report["fresh"])
        self.assertEqual(report["fresh_artifacts"], 2)
        status, report = self.session("verify").run()
        self.assertEqual(status, 0)
        self.assertTrue(report["verified"])
        self.assertFalse(report["same_inode"])
        self.assertEqual(report["sha256"], launcher.sha256(b"result").hexdigest())
        self.assertEqual(self.proc.call_count, 2)

    def test_repin_only_identical_fresh_public_clones(self):
        self.session("init").run()
        self.session("build").run()
        self.fresh = self.republish = True
        with patch.object(launcher, "full_clone", return_value=True), \
                patch.object(launcher.Session, "compare", side_effect=AssertionError("read on clone")):
            self.assertEqual(self.session("build").run()[1]["reuse_check"], "apfs-clone")
        with patch.object(launcher, "full_clone", return_value=False):
            self.assertEqual(self.session("build").run()[1]["reuse_check"], "bytes")
            self.corrupt = True
            with self.assertRaises(REFUSED):
                self.session("build").run()

    def test_missing_unit_can_be_rebuilt_after_compiler_error(self):
        self.session("init").run()
        self.session("build").run()
        self.compile_error = True
        for _ in range(2):
            status, report = self.session("build").run()
            self.assertEqual(status, 101)
            self.assertTrue(report["unit_missing"])
            self.assertFalse(Path(report["unit"]).exists())
            self.assertEqual(Path(report["executable"]).read_bytes(), b"result")
        with self.assertRaises(REFUSED):
            self.session("verify").run()
        self.compile_error = False
        self.assertFalse(self.session("build").run()[1]["unit_missing"])
        self.assertTrue(self.session("verify").run()[1]["verified"])

    def test_refuse_foreign_unit_after_error(self):
        self.session("init").run()
        self.session("build").run()
        self.compile_error = True
        _, report = self.session("build").run()
        foreign = Path(report["unit"])
        foreign.write_bytes(b"result")
        foreign.chmod(0o700)
        self.compile_error = False
        with self.assertRaises(REFUSED):
            self.session("build").run()
        self.assertEqual(self.proc.call_count, 2)

    def test_hardlink_is_supported(self):
        self.hardlink = True
        self.session("init").run()
        self.session("build").run()
        self.assertTrue(self.session("verify").run()[1]["same_inode"])

    def test_same_size_different_copies_detected_by_verify(self):
        self.corrupt = True
        self.session("init").run()
        self.assertFalse(self.session("build").run()[1]["verified"])
        with self.assertRaises(REFUSED):
            self.session("verify").run()

    def test_reject_missing_session_and_existing_native(self):
        with self.assertRaises(REFUSED):
            self.session("build").run()
        self.native.mkdir()
        with self.assertRaises(REFUSED):
            self.session("init").run()
        self.assertFalse(any(self.native.iterdir()))
        self.proc.assert_not_called()

    def test_reject_existing_volume_root(self):
        session = self.session("init")
        session.root.mkdir(mode=0o700)
        with self.assertRaises(REFUSED):
            session.run()
        self.assertFalse(self.native.exists())

    def test_reject_previous_toolchain(self):
        self.versions["rustc"][0] = "rustc 1.99.1 (fixture)"
        with self.assertRaises(REFUSED):
            self.session("init").run()
        self.assertFalse(self.native.exists())

    def test_refuse_changed_symlink_before_build(self):
        session = self.session("init")
        session.run()
        original = session.build / "saved-link"
        session.link.rename(original)
        session.link.symlink_to(session.package, target_is_directory=True)
        with self.assertRaises(REFUSED):
            self.session("build").run()
        self.proc.assert_not_called()

    def test_allow_cargo_metadata_and_refuse_sibling_redirect(self):
        session = self.session("init")
        session.run()
        (session.unit_root / ".cargo-lock").touch()
        (session.unit_root / "dependency").mkdir(mode=0o700)
        self.session("build").run()
        (session.unit_root / "other").symlink_to(session.package, target_is_directory=True)
        with self.assertRaises(REFUSED):
            self.session("build").run()
        self.assertEqual(self.proc.call_count, 1)

    def test_refuse_changed_tool_before_build(self):
        self.session("init").run()
        self.cargo.write_bytes(b"replaced")
        with self.assertRaises(REFUSED):
            self.session("build").run()
        self.proc.assert_not_called()

    def test_refuse_unmanaged_native_content(self):
        self.session("init").run()
        (self.native / "package" / "unexpected").touch()
        with self.assertRaises(REFUSED):
            self.session("build").run()
        self.proc.assert_not_called()

    def test_refuse_changed_binary(self):
        self.session("init").run()
        session = self.session("build")
        session.run()
        session.public.write_bytes(b"replacement")
        with self.assertRaises(REFUSED):
            self.session("build").run()
        self.assertEqual(self.proc.call_count, 1)

    def test_lock_excludes_other_invocations(self):
        session = self.session("init")
        session.run()
        with session.marker.open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(REFUSED):
                self.session("build").run()
        self.proc.assert_not_called()

    def test_interruption_prevents_reuse(self):
        self.session("init").run()
        self.proc.side_effect = OSError("interrupted")
        for _ in range(2):
            with self.assertRaises(REFUSED):
                self.session("build").run()
        self.assertEqual(self.proc.call_count, 1)

    def test_require_complete_unambiguous_json(self):
        good = cargo_json("/target/debug/my-thing")
        for data in (b"plain text", good + b"\n" + good, good.splitlines()[0],
                     good.replace(b"/target/", b"/other/")):
            with self.subTest(data=data), self.assertRaises(REFUSED):
                launcher.events(data, "my-thing", Path("/target/debug/my-thing"), True)


if __name__ == "__main__":
    unittest.main()
