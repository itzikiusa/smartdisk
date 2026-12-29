"""Exercise the Otto checkout scheduler without spawning compilers, Git or mount helpers."""
from contextlib import ExitStack, redirect_stderr
import io
import json
import os
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import worktrees as wt
from workloads import VerificationError


def events(binary, warm, dependency=None):
    return b"\n".join(json.dumps(e).encode() for e in [
        dict(reason="compiler-artifact", target=dict(name="lib", kind=["lib"]),
             fresh=warm if dependency is None else dependency),
        dict(reason="compiler-artifact", target=dict(name="ottod", kind=["bin"]),
             fresh=warm, executable=str(binary)),
        dict(reason="build-finished", success=True)])


class WorktreeTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.args = SimpleNamespace(jobs=4, trees=2, tool=self.root / "volume", repo=self.root / "repo",
                                    registry=self.root / "registry", cargo=self.root / "cargo", revision="a" * 40,
                                    incremental=False, options=[], codec=None, block_kib=None, dedup=None, capacity=256)
        self.work = self.root / "work"
        self.work.mkdir()
        self.stack.enter_context(redirect_stderr(io.StringIO()))

    def test_inventory_counts_each_inode_once_and_checks_contents_links_and_permissions(self):
        a, b = [wt.output_root(self.work, i) for i in (1, 2)]
        for folder in (a, b):
            (folder / "target").mkdir(parents=True)
            (folder / "intermediates").mkdir()
        file = a / "target/app"
        file.write_bytes(b"test")
        hard = b / "intermediates/archive"
        os.link(file, hard)
        sizes, start = wt.inventory(self.work, 2, True)
        self.assertEqual((sizes["files"], sizes["logical_bytes"]), (1, 4))
        self.assertEqual(sizes["earlier_matches"], [dict(files=0, bytes=0)] * 2)
        self.assertEqual(sizes["stat_allocated_bytes"], file.stat().st_blocks * 512)
        states = [start]
        file.write_bytes(b"edit")
        states.append(wt.inventory(self.work, 2, True)[1])
        hard.chmod(0o700)
        states.append(wt.inventory(self.work, 2, True)[1])
        hard.unlink()
        hard.write_bytes(b"edit")
        states.append(wt.inventory(self.work, 2, True)[1])
        hard.unlink()
        hard.symlink_to("missing")
        states.append(wt.inventory(self.work, 2, True)[1])
        hard.unlink()
        hard.symlink_to("another")
        states.append(wt.inventory(self.work, 2, True)[1])
        self.assertEqual(len(states), len(set(states)))
        (b / "target").rmdir()
        (b / "target").symlink_to(a)
        with self.assertRaises(VerificationError):
            wt.inventory(self.work, 2, True)

    def test_match_prior_checkouts_only_once_per_nonempty_regular_inode(self):
        for i in (1, 2, 3):
            folder = wt.output_root(self.work, i)
            target = folder / "target"
            target.mkdir(parents=True)
            (folder / "intermediates").mkdir()
            (target / "file").write_bytes(b"same")
            (target / "empty").touch()
            (target / "other").write_bytes(bytes([i]) * 4)
            os.link(target / "file", target / "alias")
            (target / "link").symlink_to("file")
        (wt.output_root(self.work, 1) / "target/second").write_bytes(b"same")
        (wt.output_root(self.work, 3) / "intermediates/copy").write_bytes(b"same")
        sizes, _ = wt.inventory(self.work, 3, True)
        self.assertEqual(sizes["earlier_matches"],
                         [dict(files=0, bytes=0), dict(files=1, bytes=4), dict(files=2, bytes=8)])
        self.assertNotIn("earlier_matches", wt.inventory(self.work, 3)[0])

    def test_cargo_must_reuse_every_artifact_of_the_expected_checkout(self):
        app = self.work / "ottod"
        self.assertEqual(wt.cargo_result(events(app, True), 0, app, True)["fresh_artifacts"], 2)
        for output, code in ((events(app, True, False), 0), (events(app, False), 0),
                             (events("another", True), 0), (events(app, True), 101),
                             (events(app, True).splitlines()[1], 0)):
            with self.assertRaises(VerificationError):
                wt.cargo_result(output, code, app, True)

    def test_cli_and_space_budget(self):
        for folder in (self.args.repo, self.args.registry):
            folder.mkdir()
        for tool in (self.args.cargo, self.args.tool, self.root / "rustc"):
            tool.touch(0o700)
        argv = ["--repo", str(self.args.repo), "--revision", self.args.revision,
                "--cargo", str(self.args.cargo), "--registry", str(self.args.registry),
                "--scratch", str(self.work)]
        self.assertEqual(wt.space_required(15, False), 212 * wt.GIB)
        self.assertEqual(wt.space_required(15, True), 50 * wt.GIB)
        with patch.object(wt.sys, "platform", "darwin"):
            defaults = wt.arguments(argv)
            self.assertEqual((defaults.trees, defaults.jobs, defaults.capacity), (3, 4, 256))
            for extra in (["--trees", "17"], ["--trees", "0"], ["--revision", "main"],
                          ["--scratch", str(self.args.repo)], ["--tool", str(self.args.tool), "--capacity", "3"]):
                with self.assertRaises(SystemExit):
                    wt.arguments(argv + extra)
            options = ["--codec", "lz4", "--block-kib", "64", "--dedup", "off"]
            self.assertEqual(wt.arguments(argv + ["--tool", str(self.args.tool)] + options).options, options)

    def mock_trial(self, mounted=True, tamper=False, reject_signature=False):
        if not mounted:
            self.args.tool = None
        trial = wt.Worktrees(self.args, self.work)
        self.actions = []
        self.builds = []
        self.signatures = []
        self.probes = []
        self.stack.enter_context(patch.object(wt.shutil, "disk_usage", return_value=SimpleNamespace(free=500*wt.GIB)))
        self.stack.enter_context(patch.object(wt, "check_online"))
        self.stack.enter_context(patch.object(wt, "check_offline"))
        self.cleaner = self.stack.enter_context(patch.object(wt, "remove_verified_scratch"))
        self.stack.enter_context(patch.object(wt.platform, "mac_ver", return_value=("27.0", None, None)))
        self.stack.enter_context(patch.object(wt.platform, "machine", return_value="arm64"))

        def command(cmd, **kw):
            if cmd[0] == "/usr/bin/codesign":
                self.assertTrue(kw["check"])
                self.assertEqual(cmd[1:3], ["--verify", "--strict"])
                self.signatures.append(cmd[3])
                if reject_signature:
                    raise wt.sp.CalledProcessError(1, cmd)
                return
            env = kw["env"]
            self.assertEqual(env["CARGO_NET_OFFLINE"], "true")
            if cmd[0] == "/bin/cp":
                cmd[-1].mkdir()
            elif cmd[0] == "/usr/bin/git":
                self.assertIn("archive", cmd)
                kw["stdout"].write(b"snapshot")
            elif cmd[0] == "/usr/bin/tar":
                self.assertEqual(kw["stdin"].read(), b"snapshot")
                source = cmd[-1] / "crates/ottod/src/main.rs"
                source.parent.mkdir(parents=True)
                source.write_text("fn main() -> ExitCode {\n}")
            else:
                self.assertEqual(cmd[0], self.args.cargo)
                self.assertIn("--locked", cmd)
                self.assertIn("--offline", cmd)
                self.assertTrue((Path(env["CARGO_HOME"]) / "registry").samefile(trial.registry))
                self.builds.append(env)
                output = Path(env["CARGO_TARGET_DIR"]) / "debug/ottod"
                warm = output.exists()
                if not warm:
                    source = (kw["cwd"] / "crates/ottod/src/main.rs").read_text()
                    output.parent.mkdir(parents=True)
                    output.write_text(re.search(r"edit-[0-9]+", source)[0] + "\n")
                    Path(env["CARGO_BUILD_BUILD_DIR"]).mkdir()
                return SimpleNamespace(returncode=0, stdout=events(output, warm))

        def output(cmd, **kw):
            if cmd[0] == "/usr/bin/git":
                return self.args.revision.encode()
            if cmd[1] == "--version":
                return "rustc 1.91.0 (aabbcc 2025-11-10)"
            if cmd[1] == "prewarm-exec":
                self.probes.append(cmd[0])
                self.assertEqual(self.probes, self.signatures)
                return b""
            self.assertEqual(cmd[1], "smartdisk-benchmark")
            return cmd[0].read_bytes()

        def invoke(action, store, *args):
            self.actions.append(action)
            if action == "create":
                self.assertEqual(args, ("builds", "256"))
                trial.root.mkdir(parents=True)
            if action == "mount" and self.actions.count("mount") == 2 and tamper:
                trial.checkouts[0].binary.write_text("edit-2\n")
            metrics = dict.fromkeys(wt.timing.COUNTERS, 0)
            metrics["peak_rss_bytes"] = 2048
            return dict(id="builds", mounted=action in ("mount", "checkpoint"), path=str(store),
                        mountpoint=str(trial.root), engine="rust", engine_build="b" * 64, codec="lzbitmap",
                        block_bytes=65536, capacity_bytes=256 * wt.GIB, shared_blocks=True,
                        cleanup_pending=False, verification_required=False, physical_bytes=65536+len(self.actions),
                        used_bytes=16384, metrics=metrics, sharing=dict(slots=3, objects=2, stored_bytes=9,
                                                                     unshared_bytes=12))

        self.commands = self.stack.enter_context(patch.object(wt.sp, "run", side_effect=command))
        self.stack.enter_context(patch.object(wt.sp, "check_output", side_effect=output))
        if mounted:
            self.stack.enter_context(patch.object(trial.tool, "invoke", side_effect=invoke))
        return trial

    def test_mounted_trial_reuses_registry_and_separates_all_build_directories(self):
        trial = self.mock_trial()
        result = trial.run()
        self.assertNotIn(str(self.root), json.dumps(result))
        self.assertEqual(self.actions, ["create", "mount", "checkpoint", "checkpoint", "checkpoint",
                                        "eject", "verify", "mount", "checkpoint", "eject", "verify"])
        self.assertEqual(len(self.builds), 6)
        self.assertTrue(result["signatures_checked"])
        self.assertEqual(len(self.signatures), 8)
        for key in ("HOME", "CARGO_HOME", "CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR", "TMPDIR"):
            self.assertEqual(len({env[key] for env in self.builds}), 2)
        for cmd in ("/bin/cp", "/usr/bin/git"):
            self.assertEqual(sum(call.args[0][0] == cmd for call in self.commands.call_args_list), 1)
        snapshots = [s for s in result["samples"] if s["phase"] == "built"]
        self.assertEqual([s["files"] for s in snapshots], [1, 2])
        self.assertEqual([s["logical_bytes"] for s in snapshots], [7, 14])
        self.assertTrue(all(s["physical_bytes"] == s["host_bytes"] for s in snapshots))
        self.assertEqual(result["samples"][-1]["sharing"]["objects"], 2)
        trial.cleanup()
        self.cleaner.assert_called_once()
        self.assertTrue(all(not c.registry.exists() for c in trial.checkouts))

    def test_native_control_replays_both_probes_and_rechecks_cargo(self):
        trial = self.mock_trial(mounted=False)
        result = trial.run()
        self.assertIsNone(result["config"])
        self.assertFalse(self.actions)
        phases = [s["phase"] for s in result["samples"]]
        self.assertEqual(phases[-5:], ["reopen-exec", "reopen-exec", "reopen-reuse", "reopen-reuse", "reopened"])
        self.assertEqual(result["samples"][-1]["host_bytes"], result["samples"][-1]["stat_allocated_bytes"])
        trial.checkouts[-1].registry.unlink()
        trial.checkouts[-1].registry.symlink_to(self.root)
        with self.assertRaises(VerificationError):
            trial.cleanup()
        self.assertTrue(trial.checkouts[0].registry.is_symlink())
        self.cleaner.assert_not_called()

    def test_corruption_after_reopen_aborts_before_cargo_and_keeps_scratch(self):
        trial = self.mock_trial(tamper=True)
        with self.assertRaises(VerificationError):
            trial.run()
        self.assertEqual(self.actions[-1], "eject")
        self.assertEqual(len(self.builds), 4)
        self.cleaner.assert_not_called()
        self.assertTrue(trial.checkouts[1].registry.is_symlink())

    def test_damaged_signature_aborts_before_execution(self):
        trial = self.mock_trial(reject_signature=True)
        with self.assertRaises(wt.sp.CalledProcessError):
            trial.run()
        self.assertEqual(self.actions[-1], "eject")
        self.assertEqual(len(self.signatures), 1)
        self.assertFalse(self.probes)
        self.cleaner.assert_not_called()

    def test_insufficient_space_aborts_before_copy_or_mount(self):
        trial = self.mock_trial()
        with patch.object(wt.shutil, "disk_usage", return_value=SimpleNamespace(free=49 * wt.GIB)):
            with self.assertRaises(VerificationError):
                trial.run()
        self.commands.assert_not_called()
        self.assertFalse(self.actions)
        self.cleaner.assert_not_called()


if __name__ == "__main__":
    unittest.main()
