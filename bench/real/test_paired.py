"""Synthetic checks for the paired scheduler. No Cargo, disk images or mounts."""
from collections import Counter
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
from itertools import permutations
import json
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import paired
import optional
import run
from workloads import VerificationError

LINK = b"  Running `/private/toolchain/rustc --crate-name ottod --edition=2024 src/main.rs --crate-type bin -o bin"


class TerminalScheduleTests(unittest.TestCase):
    def test_edit_order_changes_only_the_switch_points(self):
        names = ["native", "volume", "package"]
        for n in (1, 2, 6):
            consecutive = list(paired.command_schedule(names, n, "consecutive"))
            alternating = list(paired.command_schedule(names, n, "interleaved"))
            self.assertEqual(alternating, list(paired.schedule(names, n))[:-1])
            self.assertEqual([group for phase, _, group in consecutive if phase in ("edit", "warm")],
                             [[mode] for mode in names for _ in range(2 * n)])
            for mode in names:
                def sequence(rows):
                    return [(phase, tag) for phase, tag, group in rows if mode in group]
                self.assertEqual(sequence(consecutive), sequence(alternating))


COUNTS = dict(read_ns=23, write_ns=100, commit_ns=15, save_ns=12, fetch_ns=18, write_fetch_ns=10,
              encode_ns=70, checkpoint_ns=4, write_commit_ns=9, reads=1, writes=3, commits=1, syncs=2,
              errors=0, read_bytes=512, written_bytes=2048, user_cpu_us=700, system_cpu_us=200)


def counters(i):
    return dict(peak_rss_bytes=1000 + i, heap_bytes_in_use=500 - i, heap_blocks_in_use=9,
                heap_bytes_allocated=800, **{k: v*i for k, v in COUNTS.items()})


class LogicTests(unittest.TestCase):
    def test_full_cycles_balance_predecessors_and_positions(self):
        for n in range(2, 16):
            labels = list(range(n))
            repeats = 2 if n % 2 else 1
            rows = [paired.order(labels, i) for i in range(n * repeats)]
            self.assertEqual(Counter(pair for row in rows for pair in zip(row, row[1:])),
                             Counter({pair: repeats for pair in permutations(labels, 2)}))
            for column in zip(*rows):
                self.assertEqual(Counter(column), Counter(labels * repeats))
        rows = list(paired.schedule(["native", "rust", "blood"], 6))
        self.assertEqual(len({tuple(row) for phase, _, row in rows if phase == "edit"}), 6)

    def test_timing_nesting_and_gauges(self):
        sample = paired.helper_sample(dict(metrics=counters(1)),
                                      dict(metrics=counters(2), physical_bytes=22, used_bytes=10, helper_seconds=3))
        self.assertEqual(sample["parts_ns"], dict(read=23, save=12, write_fetch=10, codec_dispatch=48,
                                                 write_other=21, commit=15, checkpoint=4, backend=133))
        self.assertEqual(sample["metrics"]["peak_rss_bytes"], 1002)
        self.assertEqual(sample["metrics"]["heap_bytes_in_use"], 498)
        self.assertEqual(sample["metrics"]["cpu_ms"], .9)

    def test_bad_counters(self):
        for invalid in [dict(peak_rss_bytes=9), dict(user_cpu_us=1), dict(write_fetch_ns=1000),
                        dict(save_ns=999), dict(write_commit_ns=40)]:
            with self.assertRaises((VerificationError, paired.timing.InvalidCorpus)):
                paired.helper_sample(dict(metrics=counters(1)), dict(metrics={**counters(2), **invalid}))

    def test_strip_verification(self):
        self.assertEqual(paired.check_log(LINK + b" -C strip=debuginfo`", "edit", False), "debuginfo")
        self.assertEqual(paired.check_log(LINK + b" -Cstrip=none`", "restore", True), "none")
        self.assertEqual(paired.check_log(LINK + b"`", "cold", True), "none")
        self.assertIsNone(paired.check_log(b"Fresh ottod", "warm", True))
        for phase, log in (("cold", b""), ("warm", LINK), ("edit", LINK + b" -Cstrip=symbols"),
                           ("edit", LINK + b" -C strip=debuginfo"), ("edit", LINK + b"\n" + LINK),
                           ("core-tests", b"warning: stripping debug info with rust-objcopy failed")):
            with self.assertRaises(VerificationError):
                paired.check_log(log, phase, True)

    def test_varied_probes_are_deterministic_and_check_all_generated_arms(self):
        original = run.MAIN + "\n}"
        counts = []
        for index in range(21):  # The last tag is reserved for post-remount validation.
            tag = f"edit-{index}"
            src = paired.varied_revision(original, tag)
            self.assertEqual(src, paired.varied_revision(original, tag))
            arms = re.findall(r'(\d+) => \(value\.wrapping_mul\((\d+)\), b"([^"]+)"\.as_slice\(\)\)', src)
            counts.append(len(arms))
            self.assertIn(f"for i in 0..{len(arms)}usize", src)
            self.assertIn("smartdisk_probe(std::hint::black_box(i), value)", src)
            self.assertGreater(len({len(literal) for _, _, literal in arms}), 1)
            result = 1
            for i, (case, factor, literal) in enumerate(arms):
                self.assertEqual(int(case), i)
                result *= int(factor)
                for byte in literal.encode("ascii"):
                    result = (result + byte) & 0xffffffffffffffff
            check = f"if value != {result}u64 {{ return ExitCode::FAILURE; }}"
            self.assertLess(src.index(check), src.index(f'println!("{tag}");'))
        self.assertEqual(counts[:6], [8, 256, 32, 512, 64, 128])
        self.assertEqual(len(set(counts)), 21)
        for tag in ('edit-0"bad', "edit-21"):
            with self.assertRaises(VerificationError):
                paired.varied_revision(original, tag)

    def test_pair_first_then_median(self):
        def trial(times):
            return dict(summary=dict(storage={}), samples=[dict(phase="edit", tag=f"edit-{i}", seconds=t, binary_bytes=10,
                                      user_seconds=t, system_seconds=1) for i, t in enumerate(times)])
        trials = {"a": trial([10, 1, 100]), "b": trial([15, 2, 30])}
        result = paired.comparison(trials, "a", "b")
        self.assertEqual(result["median_delta_seconds"], 1)
        self.assertEqual(result["median_delta_percent"], 50)
        trials["b"]["samples"][1]["tag"] = "edit-0"
        with self.assertRaises(VerificationError):
            paired.comparison(trials, "a", "b")

    def test_cli(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(paired.sys, "platform", "darwin"):
            base = Path(tmp).resolve()
            for folder in ("src", "registry", "scratch"):
                (base / folder).mkdir()
            for name in ("cargo", "rustc", "rustdoc", "a", "b"):
                (base / name).touch(mode=0o700)
            opts = ["--repo", str(base / "src"), "--revision", "a"*40, "--registry", str(base / "registry"),
                    "--cargo", str(base / "cargo"), "--scratch", str(base / "scratch"), "--candidate", f"r={base}/a",
                    "--candidate", f"b={base}/b", "--incremental", "--keep-debug-info"]
            overrides = ["--codec", "lzmesh", "--block-kib", "64", "--dedup", "off"]
            args = paired.parse_args(opts + overrides)
            self.assertEqual(args.options, overrides)
            self.assertEqual((args.jobs, args.edits), (4, 6))
            self.assertTrue(args.keep_debug_info and args.incremental)
            self.assertEqual(list(args.tools), ["native", "r", "b"])
            mixed = paired.parse_args(opts + ["--split-candidate", "host=native",
                                              "--split-candidate", f"rSplit={base}/a"])
            self.assertEqual(mixed.split_names, {"host", "rSplit"})
            self.assertEqual(mixed.tools["r"], mixed.tools["rSplit"])
            self.assertIsNone(mixed.tools["host"])
            self.assertFalse(mixed.varied_edits)
            delta = ["--delta-candidate", "local=native", "--delta-candidate", f"delta={base}/a"]
            patch_flag = ["--patch", str(base / "cargo")]
            parsed = paired.parse_args(opts + delta + patch_flag + ["--varied-edits"])
            self.assertTrue(parsed.varied_edits)
            self.assertEqual(parsed.delta_names, {"local", "delta"})
            self.assertEqual(parsed.patch, base / "cargo")
            for flags in (delta, patch_flag, delta + ["--patch", "relative"]):
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    paired.parse_args(opts + flags)
            self.assertEqual(paired.candidates([], ["host=native"]), {"native": None, "host": None})
            for ordinary, split in (([], []), (["host=native"], []), ([], ["a=native", "b=native"]),
                                    ([f"r={base}/a"], ["R=native"]), ([], [f"a={base}/a", f"b={base}/a"])):
                with self.assertRaises(VerificationError):
                    paired.candidates(ordinary, split)
            for invalid in ["r=./helper", f"r={base}", f"native={base}/a", f"x/y={base}/b",
                            f"a={base}/missing", f"={base}/b", "no-delimiter"]:
                with self.assertRaises(VerificationError):
                    paired.candidates([invalid])
            with self.assertRaises(VerificationError):
                paired.candidates([f"r={base}/a", f"R={base}/b"])
            with self.assertRaises(VerificationError):
                paired.candidates([f"r={base}/a", f"b={base}/a"])
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                paired.parse_args(opts + ["--scratch", str(base / "src")])


class TrialTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.args = SimpleNamespace(cargo=self.root / "cargo", jobs=4, incremental=True, keep_debug_info=True,
                                    codec="lz4", block_kib=64, dedup="off", edits=2, revision="a"*40,
                                    options=["--codec", "lz4", "--block-kib", "64", "--dedup", "off"],
                                    tools=dict(native=None, rust=self.root / "rust", blood=self.root / "blood"),
                                    split_names=set(), delta_names=set(), varied_edits=False)
        self.now = 0
        self.events = []
        self.links = Counter()
        self.prior_bytes = {}
        self.fault = None
        stack.enter_context(redirect_stderr(io.StringIO()))
        stack.enter_context(patch.object(run.Build, "prepare", self.prepare))
        stack.enter_context(patch.object(run, "check_online"))
        stack.enter_context(patch.object(optional, "check_online"))
        stack.enter_context(patch.object(run, "check_offline"))
        stack.enter_context(patch.object(run.Tool, "invoke", autospec=True, side_effect=self.helper))
        stack.enter_context(patch.object(run.shutil, "disk_usage", return_value=SimpleNamespace(free=99 * run.GIB)))
        stack.enter_context(patch.object(run.sp, "run", side_effect=self.compile))
        def logged(item, command, log):
            self.compile(command, cwd=item.src, env=item.env, stdout=log)
            return 5000
        stack.enter_context(patch.object(run.Build, "compile_logged", logged))
        stack.enter_context(patch.object(run.sp, "check_output", side_effect=self.execute))
        stack.enter_context(patch.object(run.time, "perf_counter", side_effect=lambda: self.now))

    @staticmethod
    def prepare(b):
        (b.work / "cache").mkdir()
        b.entry.parent.mkdir(parents=True)
        b.original = run.MAIN + "\n}"
        b.entry.write_text(b.original)

    def helper(self, tool, action, store, *options):
        name = tool.executable.name
        self.now += 11
        self.events.append((name, action))
        volume = store / "Volume"
        if action == "create":
            self.assertEqual(options, ("builds", "128", *self.args.options))
            volume.mkdir(parents=True)
        if self.fault == "corrupt" and action == "mount" and self.events.count((name, "mount")) == 2:
            (volume / "target/debug/ottod").write_bytes(b"broken")
        if self.fault == "busy" and action == "eject" and name == "blood":
            raise VerificationError("busy")
        return dict(engine=name, engine_build="a"*64, shared_blocks=self.fault == "policy",
                    codec="lz4", block_bytes=65536, capacity_bytes=128 * run.GIB, id="builds",
                    path=str(store), mountpoint=str(volume), mounted=action in ("mount", "checkpoint"),
                    verification_required=False, cleanup_pending=False, physical_bytes=100, used_bytes=200,
                    metrics=dict(**counters(len(self.events)), private_path=str(store)))

    def compile(self, cmd, *, cwd=None, env=None, stdout, **kwargs):
        if cmd[0] == "/usr/bin/codesign":
            self.assertEqual(cmd[1:3], ["--verify", "--strict"])
            self.assertTrue(cmd[3].is_file())
            return
        self.assertIn("--offline", cmd)
        self.assertIn("--locked", cmd)
        self.assertEqual(env["CARGO_INCREMENTAL"], "1")
        self.assertIn('strip = "none"', (Path(env["CARGO_HOME"]) / "config.toml").read_text())
        self.now += 3 if cwd.parent.name == "b0" else 5
        target = Path(env["CARGO_TARGET_DIR"])
        if cmd[1] == "test":
            stdout.write(b"test result: ok. 42 passed; 0 failed\n")
            return
        binary = target / "debug/ottod"
        binary.parent.mkdir(parents=True, exist_ok=True)
        source = (cwd / "crates/ottod/src/main.rs").read_text()
        edited = re.search("edit-[0-9]+", source)
        contents = edited[0] if edited else "plain"
        if edited:
            generate = paired.varied_revision if self.args.varied_edits else run.revision
            self.assertEqual(source, generate(run.MAIN + "\n}", contents))
        fresh = binary.exists() and binary.read_text() == contents
        if not fresh:
            self.prior_bytes[target] = binary.stat().st_size if binary.exists() else 0
            binary.write_text(contents)
            if "RUSTC_WORKSPACE_WRAPPER" in env:
                self.links[target] += 1
        if "--message-format=json" in cmd:
            self.assertEqual(self.events[-1][1], "mount")
            if self.fault == "republish":
                self.links[target] += 1
            artifact = dict(reason="compiler-artifact", target=dict(name="ottod", kind=["bin"]),
                            fresh=fresh and self.fault != "recompile", executable=str(target / "debug/ottod"),
                            package_id="fixture-private-source")
            done = dict(reason="build-finished", success=True)
            return SimpleNamespace(returncode=0, stdout="\n".join(map(json.dumps, (artifact, done))).encode())
        if not fresh:
            link = LINK
            if "RUSTC_WORKSPACE_WRAPPER" in env:
                link = link.replace(b"`/private", b"`/bench/wrapper.sh /private")
            stdout.write(link + b"`\n")

    def execute(self, cmd, **kwargs):
        self.now += 7
        if cmd[1] in ("-B", "-I"):
            action, target, intermediate, name = cmd[-4:]
            delta = cmd[1] == "-I"
            self.assertEqual(name, "ottod")
            if action == "--init":
                target.mkdir()
                intermediate.mkdir()
                if delta:
                    Path(kwargs["env"]["SMARTDISK_DELTA_SCRATCH"]).mkdir()
                (intermediate / "cache").write_bytes(b"mock-cache")
                return b""
            self.assertIn(action, ("--verify", "--verify-cargo") if delta else ("--verify",))
            data = dict(verified=True, generation=self.links[target], same_inode=True, sha256=f"{self.links[target]:064x}")
            if delta:
                from deltalink.wrapper import PATCH_COUNTS, STAGE_COUNTS
                size = (target / "debug/ottod").stat().st_size
                prior = self.prior_bytes[target]
                measurement = dict.fromkeys(PATCH_COUNTS + STAGE_COUNTS, 1)
                measurement.update(verified=True, cloned=bool(prior), old_bytes=prior, bytes=size,
                                   changed_bytes=2 if prior else size, native_final_bytes=0,
                                   native_peak_bytes=20, native_peak_allocated_bytes=4096, path=str(target))
                data.update(binary_bytes=size, delta=measurement)
            return json.dumps(data).encode()
        if cmd[1] == "--version":
            return "rustc fixture"
        if cmd[1] == "prewarm-exec":
            return b""
        self.assertEqual(cmd[1], "smartdisk-benchmark")
        return b"old" if self.fault == "stale" else cmd[0].read_bytes() + b"\n"

    def test_timing_scope_and_two_verified_remounts(self):
        report = paired.run(self.args, self.root)
        self.assertEqual(report["edit_mode"], "tag")
        self.assertNotIn(str(self.root), json.dumps(report))
        self.assertNotIn("private_path", json.dumps(report))
        self.assertEqual(len(report["comparisons"]), 3)
        self.assertEqual(report["comparisons"][0]["median_delta_seconds"], 2)
        native = report["trials"]["native"]["summary"]["storage"]["tested"]["host_bytes"]
        self.assertEqual(report["comparisons"][0]["storage"]["tested"]["baseline_per_candidate"], native / 100)
        for name, trial in report["trials"].items():
            self.assertEqual(trial["summary"]["unchanged"]["count"], 3)
            self.assertEqual(trial["summary"]["warm"]["count"], 2)
            self.assertEqual(trial["summary"]["edit"]["median_seconds"], 3 if name == "native" else 5)
            if name != "native":
                self.assertEqual(trial["summary"]["edit"]["median_parts_ns"]["backend"], 133)
                for action in ("verify", "mount", "eject"):
                    self.assertEqual(self.events.count((name, action)), 2)
                reads = [s["sha256"] for s in trial["samples"] if s["phase"] in ("readback", "reread")]
                self.assertEqual(len(reads), 2)
                self.assertEqual(*reads)

    def test_varied_delta_with_split_control_and_remount(self):
        self.args.patch = self.root / "mock-patch"
        self.args.patch.touch(mode=0o700)
        self.args.tools.update(local=None, delta=self.args.tools["rust"], host=None)
        self.args.delta_names = {"local", "delta"}
        self.args.split_names = {"host"}
        self.args.varied_edits = True
        report = paired.run(self.args, self.root)
        self.assertNotIn(str(self.root), json.dumps(report))
        self.assertEqual(report["edit_mode"], "synthetic-code-size")
        self.assertEqual(len(report["comparisons"]), 15)
        for label, trial in report["trials"].items():
            edits = [s for s in trial["samples"] if s["phase"] == "edit"]
            self.assertEqual([s["synthetic_arms"] for s in edits], [8, 256])
            if label in self.args.delta_names:
                self.assertEqual(trial["layout"], "delta-link")
                self.assertEqual((trial["native_peak_bytes"], trial["native_final_bytes"]), (20, 0))
                self.assertNotIn("sha256", json.dumps(trial))
                self.assertEqual(trial["summary"]["edit"]["median_changed_fraction"], 2 / 6)
                self.assertTrue(all(s["delta"]["cloned"] for s in edits))
        mounted = report["trials"]["delta"]
        self.assertEqual(mounted["summary"]["storage"]["tested"]["host_bytes"], 100)
        phases = [s["phase"] for s in mounted["samples"] if s["phase"].startswith("reopen-")]
        self.assertEqual(phases, ["reopen-reuse", "reopen-edit", "reopen-warm", "reopen-restore"])
        self.assertFalse(any(self.root.glob("*/delta-scratch")))

    def test_mixed_layouts_compare_both_locations_and_require_post_mount_reuse(self):
        self.args.tools.update(host=None, split=self.args.tools["rust"])
        self.args.split_names = {"host", "split"}
        report = paired.run(self.args, self.root)
        self.assertNotIn(str(self.root), json.dumps(report))
        self.assertNotIn("fixture-private-source", json.dumps(report))
        self.assertEqual(len(report["comparisons"]), 10)
        self.assertNotIn("layout", report["trials"]["rust"])
        for label in ("host", "split"):
            trial = report["trials"][label]
            self.assertEqual(trial["layout"], "native-binary")
            self.assertEqual(trial["summary"]["edit"]["median_seconds"], 5)
            self.assertEqual(trial["summary"]["edit"]["median_wrapper_verify_seconds"], 7)
            cost = trial["summary"]["storage"]["tested"]
            tested, = (s for s in trial["samples"] if s["phase"] == "tested")
            cache = 100 if label == "split" else tested["stat_allocated_bytes"]
            self.assertEqual(cost["host_bytes"], tested["native_bytes"] + cache)
            self.assertEqual(cost["logical_bytes"], tested["native_logical"] + tested["logical_bytes"])
            core, = (s for s in trial["samples"] if s["phase"] == "core-tests")
            self.assertEqual((core["tests_passed"], core["generation"]), (42, 4))
            reuse = [s for s in trial["samples"] if s["phase"] == "reopen-reuse"]
            if label == "split":
                self.assertEqual(len(reuse), 1)
                self.assertTrue(reuse[0]["fresh"] and reuse[0]["verified"])
                self.assertEqual((reuse[0]["seconds"], reuse[0]["generation"]), (5, 4))
                self.assertEqual(reuse[0]["before_wrapper_verify_seconds"], 7)
                self.assertEqual(reuse[0]["wrapper_verify_seconds"], 7)
            else:
                self.assertEqual(reuse, [])

    def test_split_native_control_needs_no_mount(self):
        self.args.tools = {"native": None, "host": None}
        self.args.split_names = {"host"}
        report = paired.run(self.args, self.root)
        self.assertEqual(self.events, [])
        self.assertEqual(report["comparisons"][0]["candidate"], "host")

    def test_split_reopen_rejects_recompilation(self):
        self.args.split_names = {"rust"}
        self.fault = "recompile"
        with self.assertRaisesRegex(VerificationError, "unexpected reuse"):
            paired.run(self.args, self.root)
        self.assertEqual(self.events[-1], ("rust", "eject"))

    def test_split_reopen_rejects_replaced_binary(self):
        self.args.split_names = {"rust"}
        self.fault = "republish"
        with self.assertRaisesRegex(VerificationError, "unchanged output was replaced"):
            paired.run(self.args, self.root)
        self.assertEqual(self.events[-1], ("rust", "eject"))

    def test_corrupt_remount_aborts_and_ejects(self):
        self.fault = "corrupt"
        with self.assertRaisesRegex(VerificationError, "changed after remount"):
            paired.run(self.args, self.root)
        self.assertEqual(self.events[-1], ("rust", "eject"))

    def test_stale_binary_aborts_and_ejects_both(self):
        self.fault = "stale"
        with self.assertRaisesRegex(VerificationError, "wrong executable"):
            paired.run(self.args, self.root)
        self.assertEqual(self.events[-2:], [("blood", "eject"), ("rust", "eject")])

    def test_busy_eject_still_attempts_remaining_mounts(self):
        self.fault = "busy"
        with self.assertRaisesRegex(VerificationError, "busy"):
            paired.run(self.args, self.root)
        self.assertEqual(self.events[-2:], [("blood", "eject"), ("rust", "eject")])

    def test_policy_mismatch_aborts_before_mount(self):
        self.fault = "policy"
        with self.assertRaisesRegex(VerificationError, "settings"):
            paired.run(self.args, self.root)
        self.assertEqual(self.events, [("rust", "create")])

    def test_failure_keeps_scratch_and_private_diagnostics(self):
        self.args.scratch = self.root
        self.fault = "corrupt"
        out, err = io.StringIO(), io.StringIO()
        with patch.object(paired, "parse_args", return_value=self.args), patch.object(paired.os, "umask"), \
             patch.object(paired, "remove_verified_scratch") as remove, redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(paired.main(), 1)
        remove.assert_not_called()
        self.assertEqual(out.getvalue(), "")
        self.assertNotIn(str(self.root), err.getvalue())
        trial, = self.root.iterdir()
        self.assertIn("changed after remount", (trial / "failure.txt").read_text())
        self.assertTrue((trial / "b1/cargo.log").is_file())

    def test_cleanup_gate_blocks_success(self):
        self.args.scratch = self.root
        out = io.StringIO()
        with patch.object(paired, "parse_args", return_value=self.args), patch.object(paired.os, "umask"), \
             patch.object(paired, "remove_verified_scratch", side_effect=VerificationError("disk attached")) as remove, \
             redirect_stdout(out):
            self.assertEqual(paired.main(), 1)
        trial, = self.root.iterdir()
        info = trial.stat()
        remove.assert_called_once_with(trial, (info.st_dev, info.st_ino))
        self.assertEqual(self.events[-1], ("blood", "verify"))
        self.assertEqual(out.getvalue(), "")
        self.assertIn("disk attached", (trial / "failure.txt").read_text())
