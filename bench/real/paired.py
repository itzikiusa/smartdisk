#!/usr/bin/env python3
"""Interleave matching Otto builds on native APFS and optional SmartDisk or native-link variants."""
import argparse
from contextlib import ExitStack
from itertools import combinations
import json
import os
from pathlib import Path
import platform
import re
from statistics import median
import subprocess as sp
import sys
import tempfile
import traceback

sys.dont_write_bytecode = True
from run import Build, HERE, remove_verified_scratch, require, revision, tree
from optional import NativeBinary
from workloads import VerificationError

# Use the same nested-timer accounting as the large-file rewrite probe.
sys.path.insert(0, str(HERE))
from relink import run as timing

CODECS = ("lzbitmap", "lz4", "lzfse", "lzmesh", "lzraven", "raw")
BLOCK_KIB = (4, 8, 16, 32, 64, 128)
PHASES = ("cold", "unchanged", "edit", "warm", "restore", "core-tests")


def order(labels, index):
    """Williams design. Balance positions and immediate predecessors over a full cycle."""
    n = len(labels)
    row = [labels[(index + ((j + 1) // 2 if j % 2 else -j // 2)) % n] for j in range(n)]
    return row[::-1] if n % 2 and (index // n) % 2 else row


def schedule(labels, edits):
    yield "cold", None, list(labels)
    for i in range(3):
        yield "unchanged", None, order(labels, i + 1)
    for i in range(edits):
        for phase in ("edit", "warm"):
            yield phase, f"edit-{i}", order(labels, i)
    yield "restore", None, order(labels, edits)
    yield "core-tests", None, order(labels, edits + 1)


def command_schedule(names, edits, edit_order):
    """Keep the edit sequence fixed and change only when we switch checkout."""
    for phase, tag, participants in schedule(names, edits):
        if phase == "core-tests":
            continue
        if edit_order == "consecutive" and phase in ("edit", "warm"):
            if phase == "edit" and tag == "edit-0":
                for name in names:
                    for i in range(edits):
                        yield "edit", f"edit-{i}", [name]
                        yield "warm", f"edit-{i}", [name]
            continue
        yield phase, tag, participants


def arm_count(index):
    sizes = (8, 256, 32, 512, 64, 128)
    return sizes[index % len(sizes)] + index // len(sizes)


def varied_revision(source, tag):
    """Vary code and constant sizes, exercising every branch before emitting the tag."""
    edited = revision(source, tag)
    marker = f'println!("{tag}");'
    require(edited.count(marker) == 1, "ambiguous probe marker")
    index = int(tag.removeprefix("edit-"))
    require(index <= 20, "unsupported edit index")
    count = arm_count(index)
    arms = []
    expected = 1
    for i in range(count):
        factor = 2 * (index + i) + 3
        literal = f"{index}_{i}_" + chr(97 + (index + i) % 26) * (1 + (31 * index + 17 * i) % 191)
        arms.append(f'                {i} => (value.wrapping_mul({factor}), b"{literal}".as_slice()),')
        expected = (expected * factor + sum(literal.encode("ascii"))) % (1 << 64)
    cases = "\n".join(arms)
    probe = f"""
        #[inline(never)]
        fn smartdisk_probe(i: usize, value: u64) -> (u64, &'static [u8]) {{
            match i {{
{cases}
                _ => unreachable!(),
            }}
        }}
        let mut value = 1u64;
        for i in 0..{count}usize {{
            let (base, bytes) = smartdisk_probe(std::hint::black_box(i), value);
            value = base;
            for &byte in bytes {{
                value = value.wrapping_add(u64::from(byte));
            }}
        }}
        if value != {expected}u64 {{ return ExitCode::FAILURE; }}
        {marker}"""
    return edited.replace(marker, probe)


def check_log(log, phase, keep_debug_info):
    """Extract only the strip mode from Cargo's private verbose output."""
    require(b"stripping debug info with" not in log, "rust-objcopy failure")
    lines = [line for line in log.splitlines() if line.lstrip().startswith(b"Running `")
             and re.search(rb"rustc['\"]? .*--crate-name[ =]ottod .*--crate-type[ =]bin[ `]", line)]
    require(len(lines) == int(phase in ("cold", "edit", "restore")), "unexpected ottod link count")
    if lines:
        flags = re.findall(rb"(?: -C *| --codegen[= ])strip=([^\s`]+)", lines[0])
        require(len(flags) <= 1 and all(f in (b"none", b"debuginfo", b"symbols") for f in flags),
                "ambiguous strip flags")
        mode = flags[0].decode() if flags else "none"
        require(not keep_debug_info or mode == "none", "strip override was ignored")
        return mode


def helper_sample(before, after):
    start, end = before["metrics"], after["metrics"]
    require(end["peak_rss_bytes"] >= start["peak_rss_bytes"], "helper peak regressed")
    metrics, parts = timing.metrics(start, end)
    return dict(metrics=metrics, parts_ns=parts, checkpoint_seconds=after["helper_seconds"],
                physical_bytes=after["physical_bytes"], used_bytes=after["used_bytes"])


class PairedBuild(Build):
    def prepare(self):
        super().prepare()
        # Only the disposable Cargo home sees the package-specific override.
        with (self.work / "cache/config.toml").open("x") as config:
            config.write("[term]\nverbose = true\n")
            if self.args.keep_debug_info:
                config.write('\n[profile.dev.package.ottod]\nstrip = "none"\n')

    def volume(self, action, *params):
        row = super().volume(action, *params)
        if "metrics" in row:
            row["metrics"] = timing.counters(row["metrics"])
        if action == "create":
            c = self.config
            require(c["engine"] in ("rust", "blood") and re.fullmatch("[a-f0-9]{64}", c["engine_build"])
                    and c["codec"] in CODECS and c["block_bytes"] in [k * 1024 for k in BLOCK_KIB]
                    and type(c["shared_blocks"]) is bool, "invalid volume identity")
            require((not self.args.codec or self.args.codec == c["codec"])
                    and (not self.args.block_kib or self.args.block_kib * 1024 == c["block_bytes"])
                    and (not self.args.dedup or (self.args.dedup == "on") == c["shared_blocks"]),
                    "requested volume settings were ignored")
        return row

    def mount(self, stack, reopen=False):
        if not self.tool:
            self.root.mkdir(parents=True)
            return
        if not reopen:
            self.record("create", **self.volume("create", "builds", "128", *self.args.options))
        # Even a mount that returns unexpected metadata may have attached an image.
        stack.callback(self.eject, "last_eject" if reopen else "eject")
        self.record("remount" if reopen else "mount", **self.volume("mount"))

    def eject(self, name):
        self.record(name, **self.volume("eject"))

    def edit_source(self, tag):
        generate = varied_revision if self.args.varied_edits else revision
        return generate(self.original, tag)

    def stage(self, phase, tag):
        if phase in ("edit", "restore"):
            require(self.entry.resolve(strict=True) == self.entry and self.entry.stat().st_nlink == 1,
                    "unexpected entrypoint link")
            self.entry.write_text(self.edit_source(tag) if phase == "edit" else self.original)
        offset = self.log.stat().st_size if self.log.exists() else 0
        before = self.volume("checkpoint") if self.tool and phase == "edit" else None
        # Build.build's timer encloses only Cargo. Its executable checks finish
        # before the second checkpoint, as does optional wrapper verification.
        self.build(phase, tag, tests=phase == "core-tests")
        row = self.samples[-1]
        if before:
            row["helper"] = helper_sample(before, self.volume("checkpoint"))
        if tag:
            row["tag"] = tag
            if self.args.varied_edits:
                row["synthetic_arms"] = arm_count(int(tag.removeprefix("edit-")))
        with self.log.open("rb") as log:
            log.seek(offset)
            mode = check_log(log.read(), phase, self.args.keep_debug_info)
        if mode:
            row["strip"] = mode
        return row

    def readback(self):
        self.initial = tree(self.root, True)
        require(self.initial["files"] > 0, "empty build output")
        self.record("readback", **self.initial)

    def reopen(self):
        self.record("verify", **self.volume("verify"))
        with ExitStack() as mounts:
            self.mount(mounts, reopen=True)
            final = tree(self.root, True)
            require(all(final[k] == self.initial[k] for k in ("files", "logical_bytes", "sha256")),
                    "build output changed after remount")
            self.check_reopen()
            self.record("reread", **final)
            self.snapshot("reopened")
        self.record("last_verify", **self.volume("verify"))


class SplitBuild(PairedBuild, NativeBinary):
    """Run NativeBinary's build, snapshot and remount checks in the paired scheduler."""
    def check_reopen(self):
        offset = self.log.stat().st_size
        super().check_reopen()
        with self.log.open("rb") as log:
            log.seek(offset)
            check_log(log.read(), "reopen-reuse", self.args.keep_debug_info)


def delta_layout():
    # Keep the experimental wrapper dependency out of ordinary project runs.
    from delta import DeltaBinary

    class PairedDelta(PairedBuild, DeltaBinary):
        """Use the paired schedule and the delta publication and remount checks."""

    return PairedDelta


def cpu(row):
    return row["user_seconds"] + row["system_seconds"]


def summary(samples):
    result = dict(storage={})
    for s in samples:
        if s["phase"] in ("built", "edited", "tested"):
            cache = s["physical_bytes"] if "physical_bytes" in s else s["apfs_unique_bytes"]
            host = s.get("combined_bytes", cache)
            logical = s["logical_bytes"] + s.get("native_logical", 0)
            require(cache > 0 and s["logical_bytes"] > 0, "empty compiler output")
            cost = dict(host_bytes=host, logical_bytes=logical, logical_per_host=logical / host)
            if "combined_bytes" in s:
                require(host == cache + s["native_bytes"] and s["native_bytes"] > 0, "invalid split allocation")
                cost.update(cache_bytes=cache, native_bytes=s["native_bytes"])
            result["storage"][s["phase"]] = cost
    for phase in PHASES:
        rows = [s for s in samples if s["phase"] == phase]
        require(all(s["verified"] and s["seconds"] > 0 and min(s["user_seconds"], s["system_seconds"]) >= 0
                    for s in rows), "invalid command measurement")
        result[phase] = dict(count=len(rows), median_seconds=median(s["seconds"] for s in rows),
                             median_cpu_seconds=median(cpu(s) for s in rows))
        if phase != "core-tests":
            result[phase]["median_binary_bytes"] = median(s["binary_bytes"] for s in rows)
        if "wrapper_verify_seconds" in rows[0]:
            result[phase]["median_wrapper_verify_seconds"] = median(s["wrapper_verify_seconds"] for s in rows)
        if "delta" in rows[0]:
            values = [s["delta"] for s in rows]
            result[phase]["median_delta"] = {
                key: median(s[key] for s in values) for key, value in values[0].items() if type(value) is int}
            result[phase]["median_changed_fraction"] = median(s["changed_bytes"] / s["bytes"] for s in values)
    edits = [s["helper"] for s in samples if "helper" in s]
    if edits:
        for field in ("metrics", "parts_ns"):
            if edits[0][field] is not None:
                result["edit"]["median_" + field] = {
                    k: median(h[field][k] for h in edits) for k in edits[0][field]}
        result["edit"]["max_peak_rss_bytes"] = max(h["metrics"]["peak_rss_bytes"] for h in edits)
    return result


def comparison(trials, baseline, candidate):
    edits = [[r for r in trials[label]["samples"] if r["phase"] == "edit"]
             for label in (baseline, candidate)]
    require(len(edits[0]) == len(edits[1]) > 0, "incomplete edit pair")
    pairs = []
    for i, (a, b) in enumerate(zip(*edits)):
        require(a["tag"] == b["tag"] == f"edit-{i}" and min(a["seconds"], b["seconds"]) > 0,
                "unmatched edit")
        pairs.append(dict(tag=a["tag"], baseline_seconds=a["seconds"], candidate_seconds=b["seconds"],
                          delta_seconds=b["seconds"] - a["seconds"],
                          delta_percent=100 * (b["seconds"] / a["seconds"] - 1),
                          delta_cpu_seconds=cpu(b) - cpu(a), delta_binary_bytes=b["binary_bytes"] - a["binary_bytes"]))
    medians = {"median_" + k: median(p[k] for p in pairs) for k in pairs[0] if k.startswith("delta_")}
    storage = {}
    for phase, base in trials[baseline]["summary"]["storage"].items():
        host = trials[candidate]["summary"]["storage"][phase]["host_bytes"]
        storage[phase] = dict(delta_host_bytes=host - base["host_bytes"], baseline_per_candidate=base["host_bytes"] / host)
    return dict(baseline=baseline, candidate=candidate, edits=pairs, storage=storage, **medians)


def run(args, root):
    builds = {}
    delta = delta_layout() if args.delta_names else None
    for i, (name, tool) in enumerate(args.tools.items()):
        work = root / ("b" + str(i).zfill(len(str(len(args.tools) - 1))))
        work.mkdir()
        child = argparse.Namespace(**vars(args), tool=tool)
        layout = SplitBuild if name in args.split_names else PairedBuild
        if name in args.delta_names:
            layout = delta
        builds[name] = layout(child, work)
        builds[name].prepare()
    require(len({b.original for b in builds.values()}) == 1, "different source entrypoints")
    rounds = []
    with ExitStack() as mounts:
        for b in builds.values():
            b.mount(mounts)
            b.snapshot("before")
        require(len({(b.config["codec"], b.config["block_bytes"], b.config["shared_blocks"])
                     for b in builds.values() if b.tool}) <= 1, "unmatched volume defaults")
        for phase, tag, labels in schedule(list(builds), args.edits):
            rounds.append(dict(phase=phase, tag=tag, order=labels))
            rows = []
            for name in labels:
                print(name, tag or phase, file=sys.stderr, flush=True)
                rows.append(builds[name].stage(phase, tag))
            for field in ("strip", "tests_passed"):
                require(len({s.get(field) for s in rows}) == 1, "unmatched build settings or core tests")
            snapshot = {"cold": "built", "restore": "edited", "core-tests": "tested"}.get(phase)
            if snapshot:
                for b in builds.values():
                    b.snapshot(snapshot)
        for b in builds.values():
            b.readback()
    trials = {}
    for label, b in builds.items():
        if b.tool:
            b.reopen()
        trials[label] = dict(config=b.config, samples=b.samples, summary=summary(b.samples), verified=True)
        if isinstance(b, SplitBuild):
            trials[label]["layout"] = "native-binary"
        elif label in args.delta_names:
            trials[label].update(layout="delta-link", **b.scratch_summary())
            for row in b.samples:
                row.pop("sha256", None)
    return dict(verified=True, revision=args.revision, system=platform.mac_ver()[0], machine=platform.machine(),
                rustc=sp.check_output([args.cargo.with_name("rustc"), "--version"], text=True).strip(),
                jobs=args.jobs, incremental=args.incremental, edits=args.edits, objcopy_checked=True,
                keep_debug_info=args.keep_debug_info, edit_mode="synthetic-code-size" if args.varied_edits else "tag",
                schedule=rounds, trials=trials,
                comparisons=[comparison(trials, a, b) for a, b in combinations(builds, 2)])


def candidates(values, split=(), delta=()):
    require(values or split or delta, "supply at least one candidate")
    tools = {"native": None}
    for wrapped, group in ((False, values), (True, split), (True, delta)):
        seen = set()
        for value in group:
            name, sep, path = value.partition("=")
            require(sep and re.fullmatch("[A-Za-z][A-Za-z0-9_-]{0,31}", name)
                    and name.lower() not in {k.lower() for k in tools}, "invalid or duplicate label")
            if wrapped and path == "native":
                require(None not in seen, "duplicate native control for this layout")
                seen.add(None)
                tools[name] = None
            else:
                helper = Path(path)
                require(helper.is_absolute() and helper.is_file() and os.access(helper, os.X_OK),
                        "expected an absolute executable path")
                info = helper.stat()
                identity = info.st_dev, info.st_ino
                require(identity not in seen, "duplicate helper for this layout")
                seen.add(identity)
                tools[name] = helper.resolve(strict=True)
        require(len(seen - {None}) <= 4, "at most four helpers per layout")
    return tools


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("repo", "cargo", "registry", "scratch"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--candidate", metavar="NAME=/abs/helper", default=[], action="append")
    parser.add_argument("--split-candidate", metavar="NAME=/abs/helper|native", default=[], action="append",
                        help="keep the executable on APFS with the optional link wrapper")
    parser.add_argument("--delta-candidate", metavar="NAME=/abs/helper|native", default=[], action="append",
                        help="publish changes to a clone of the prior executable")
    parser.add_argument("--patch", type=Path, help="absolute patch executable for --delta-candidate")
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=4)
    parser.add_argument("--edits", type=int, choices=range(1, 21), default=6)
    parser.add_argument("--varied-edits", action="store_true", help="use synthetic code size edits")
    parser.add_argument("--incremental", action="store_true")
    parser.add_argument("--keep-debug-info", action="store_true", help="disable stripping on the ottod binary only")
    parser.add_argument("--codec", choices=CODECS)
    parser.add_argument("--block-kib", type=int, choices=BLOCK_KIB)
    parser.add_argument("--dedup", choices=("on", "off"))
    args = parser.parse_args(argv)
    if not re.fullmatch("[0-9a-f]{40}", args.revision) or sys.platform != "darwin":
        parser.error("requires macOS and a full commit ID")
    if bool(args.delta_candidate) != bool(args.patch):
        parser.error("supply --patch and --delta-candidate together")
    try:
        args.tools = candidates(args.candidate, args.split_candidate, args.delta_candidate)
        args.split_names = {item.partition("=")[0] for item in args.split_candidate}
        args.delta_names = {item.partition("=")[0] for item in args.delta_candidate}
        if args.delta_names:
            from delta import patch_path
            args.patch = patch_path(args.patch)
        for name in ("repo", "cargo", "registry", "scratch"):
            setattr(args, name, getattr(args, name).resolve(strict=True))
    except (ImportError, OSError, ValueError, RuntimeError, VerificationError) as exc:
        parser.error(str(exc))
    if not all(p.is_dir() for p in (args.repo, args.registry, args.scratch)):
        parser.error("expected source, registry and scratch directories")
    if any(args.scratch == p or p in args.scratch.parents for p in (args.repo, args.registry)):
        parser.error("choose scratch space outside source and registry")
    for exe in (args.cargo, args.cargo.with_name("rustc"), args.cargo.with_name("rustdoc")):
        if not exe.is_file() or not os.access(exe, os.X_OK):
            parser.error("expected installed cargo, rustc and rustdoc")
    args.options = []
    for flag in ("codec", "block_kib", "dedup"):
        if getattr(args, flag):
            args.options.extend(["--" + flag.replace("_", "-"), str(getattr(args, flag))])
    return args


def main():
    args = parse_args()
    os.umask(0o077)
    root = Path(tempfile.mkdtemp(prefix="smartdisk-paired-", dir=args.scratch))
    st = root.lstat()
    try:
        result = json.dumps(run(args, root), indent=2, sort_keys=True, allow_nan=False)
        remove_verified_scratch(root, (st.st_dev, st.st_ino))
    except BaseException:
        print("Retained failed trial under --scratch in", root.name, file=sys.stderr)
        if root.exists() and os.path.samestat(st, root.lstat()):
            with (root / "failure.txt").open("x") as failure:
                traceback.print_exc(file=failure)
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
