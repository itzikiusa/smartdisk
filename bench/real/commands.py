#!/usr/bin/env python3
"""Measure complete user commands on independent snapshots of a trusted Rust project."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import resource
import shutil
import subprocess as sp
import sys
import tempfile
import time
import traceback

sys.dont_write_bytecode = True
from paired import PairedBuild, command_schedule, helper_sample, check_log, CODECS, BLOCK_KIB
from run import GIB, HERE, remove_verified_scratch, require, tree, check_online
from feedback import validate

BUILTIN = ("package", "active")
MODES = ("volume", "units", *BUILTIN, "native-final", "compressed-final")
HOST_LINK = ("native-final", "units", *BUILTIN)


class Command(PairedBuild):
    def __init__(self, args, work, mode):
        super().__init__(args, work)
        self.mode = mode
        self.native = work / "native"
        self.cache = self.root
        self.prefix = []
        self.launcher = []
        if self.tool:
            self.prefix = [args.tool, "run", self.store, "--rust-caches", "build", "--"]
            # Measure the real command, including selection of the cache roots.
            for key in ("CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR"):
                self.env.pop(key)
            key = hashlib.sha256(os.fsencode(self.src)).hexdigest()[:32]
            self.cache = self.root / "cargo" / key
            self.binary = self.cache / "target/debug/ottod"
            if mode in BUILTIN:
                self.prefix = [args.tool, "run", self.store, "--rust-package-dir", self.native, "--"]
                self.binary = self.native / "target/debug/ottod"
            elif mode != "volume":
                launcher = "cargo_units" if mode == "units" else "cargo_edits"
                self.launcher = ["/usr/bin/python3", "-I", "-B", HERE / launcher / "run.py",
                                 "--native", self.native, "--cargo", args.cargo, "--package", "ottod",
                                 "--bin", "ottod", "--jobs", str(args.jobs)]
                if mode != "units":
                    self.launcher.extend(["--mode", mode])
                if mode == "compressed-final":
                    self.launcher.extend(["--patch", args.patch])

    def invoke(self, action):
        """Only preparation of arguments and interpretation of JSON are outside the clock."""
        parts = self.launcher + [action] if self.launcher else [
            self.args.cargo, "rustc" if self.mode == "active" else "build",
            "--offline", "--locked", "--package", "ottod", "--bin", "ottod",
            "--jobs", str(self.args.jobs), "--message-format=json"]
        if self.mode == "volume" and "DYLD_FALLBACK_LIBRARY_PATH" in self.env:
            # Hardened launchers discard DYLD variables. Restore the isolated toolchain's
            # rust-objcopy library path for Cargo, exactly as the two opt-in launchers do.
            parts = ["/usr/bin/env", "DYLD_FALLBACK_LIBRARY_PATH=" + self.env["DYLD_FALLBACK_LIBRARY_PATH"], *parts]
        with self.log.open("ab") as log:
            command = self.prefix + parts
            offset = log.tell()
            first = resource.getrusage(resource.RUSAGE_CHILDREN)
            start = time.perf_counter()
            proc = sp.run(command, cwd=self.src, env=self.env, stdout=sp.PIPE, stderr=log)
            end = time.perf_counter()
            last = resource.getrusage(resource.RUSAGE_CHILDREN)
            if self.mode in BUILTIN and proc.returncode == 0:
                # Inspect only this invocation's stderr before appending Cargo JSON.
                # The receipt contains a private target path. Record only its presence.
                with self.log.open("rb") as diagnostics:
                    diagnostics.seek(offset)
                    require(any(line.startswith(b"Verified native target ") for line in diagnostics),
                            "missing built-in package verification")
            log.write(proc.stdout)
        return proc, dict(seconds=end - start, user_seconds=last.ru_utime - first.ru_utime,
                          system_seconds=last.ru_stime - first.ru_stime)

    def start(self, stack):
        self.mount(stack)
        if not self.launcher:
            return
        result, clock = self.invoke("init")
        result.check_returncode()
        init = json.loads(result.stdout)
        require(init["initialized"] and init["status"] == 0, "launcher initialization failed")
        pattern = ".smartdisk-units-*" if self.mode == "units" else ".smartdisk-edits-*"
        self.cache, = self.root.glob(pattern)
        require(self.cache.resolve(strict=True) == self.cache and self.cache.stat().st_dev == self.root.stat().st_dev,
                "foreign launcher cache")
        if self.mode == "units":
            require(init["build_dir"] == str(self.cache / "intermediates")
                    and init["package_dir"] == str(self.native / "package"), "unexpected package location")
            self.binary = self.native / "target/debug/ottod"
        else:
            target = self.native if self.mode == "native-final" else self.cache / "target"
            self.binary = target / "debug/ottod"
            require(init["executable"] == str(self.binary), "unexpected executable path")
        self.record("init", **clock)

    def check(self, tag):
        expected = self.work if self.mode in HOST_LINK else self.root
        info = self.binary.lstat()
        require(self.binary.resolve(strict=True) == self.binary and self.binary.is_file()
                and info.st_dev == expected.stat().st_dev and info.st_size > 0, "incorrect executable placement")
        self.check_signature()
        command = "smartdisk-benchmark" if tag else "prewarm-exec"
        output = sp.check_output([self.binary, command], cwd=self.src, env=self.env)
        require(output == ((tag + "\n").encode() if tag else b""), "wrong executable")
        return info.st_size

    def verify_unit(self):
        if self.mode in BUILTIN:
            # An independent full comparison after the built-in identity
            # and APFS clone or byte checks have already passed.
            start = time.perf_counter()
            private, = (self.native / "package").glob("*/out/ottod")
            require(private.resolve(strict=True) == private and private.is_file()
                    and private.stat().st_dev == self.work.stat().st_dev, "wrong private binary")
            with private.open("rb") as source, self.binary.open("rb") as public:
                while data := source.read(1024**2):
                    require(public.read(len(data)) == data, "different package outputs")
                require(not public.read(1), "unexpected trailing bytes")
            return time.perf_counter() - start
        proc, clock = self.invoke("verify")
        proc.check_returncode()
        receipt = json.loads(proc.stdout)
        require(receipt["verified"] is True and receipt["status"] == 0
                and receipt["executable"] == str(self.binary)
                and re.fullmatch("[0-9a-f]{64}", receipt["sha256"]), "package comparison failed")
        return clock["seconds"]

    def incremental_files(self):
        # Independently confirm the two largest compiler files stayed on
        # the host, and the mounted cache did not retain a second copy.
        incremental = self.native / "incremental"
        require(not any((self.cache / "intermediates/debug/incremental").glob("ottod-*")),
                "found binary's intermediate cache on SmartDisk")
        directories = list(incremental.glob("ottod-*"))
        require(len(directories) == 1, "expected a single incremental directory for the binary")
        graphs = list(directories[0].glob("*/dep-graph.bin"))
        require(len(graphs) == 1, "expected a single dependency graph")
        graph = graphs[0]
        query = graph.with_name("query-cache.bin")
        for file in (graph, query):
            require(file.resolve(strict=True) == file and file.is_file() and file.stat().st_size > 0
                    and file.stat().st_dev == self.work.stat().st_dev, "invalid native compiler files")
        return graph.stat().st_size + query.stat().st_size

    def run_command(self, phase, tag):
        require(shutil.disk_usage(self.work).free >= 32 * GIB, "insufficient scratch space")
        fresh = phase in ("warm", "unchanged")
        if phase in ("edit", "restore"):
            require(self.entry.resolve(strict=True) == self.entry and self.entry.stat().st_nlink == 1,
                    "linked entry before edit")
            self.entry.write_text(self.original if phase == "restore" else self.edit_source(tag))
        if self.tool:
            check_online(self.store)
        offset = self.log.stat().st_size if self.log.exists() else 0
        before = self.volume("checkpoint") if self.tool and phase == "edit" else None
        proc, clock = self.invoke("build")
        proc.check_returncode()
        row = dict(clock, fresh=fresh, tag=tag, verified=True)
        if not self.launcher:
            validate(proc.stdout, proc.returncode, fresh)
            if self.mode in BUILTIN:
                row["builtin_verified"] = True
                if phase == "cold":
                    self.cache, = self.root.glob(".smartdisk-package-*")
                    link = self.cache / "intermediates/debug/build/ottod"
                    require(self.cache.stat().st_dev == self.root.stat().st_dev and link.is_symlink()
                            and link.samefile(self.native / "package"), "incorrect package location")
                row["external_check_s"] = self.verify_unit()
                if self.mode == "active":
                    row["incremental_files_bytes"] = self.incremental_files()
        else:
            published = json.loads(proc.stdout)
            require(published["status"] == 0 and published["executable"] == str(self.binary)
                    and 0 < published["cargo_seconds"] <= published["launcher_seconds"] <= clock["seconds"],
                    "invalid launcher result")
            row["cargo_seconds"] = published["cargo_seconds"]
            row["launcher_seconds"] = published["launcher_seconds"]
            if self.mode == "units":
                require(published["fresh"] is fresh and published["verified"] is False, "unexpected package reuse")
                row["external_check_s"] = self.verify_unit()
            else:
                require(published["reused"] is fresh and published["verified"] is True,
                        "unexpected wrapper verification or reuse")
                row["included_check_s"] = published["verify_seconds"]
                if self.mode == "compressed-final" and not fresh:
                    row.update(native_peak_bytes=published["native_peak_bytes"],
                               changed_bytes=published["changed_bytes"], patch_seconds=published["patch_seconds"])
        row["binary_bytes"] = self.check(tag)
        if "native_peak_bytes" in row:
            require(type(row["native_peak_bytes"]) is int and type(row["changed_bytes"]) is int
                    and row["native_peak_bytes"] >= row["binary_bytes"] >= row["changed_bytes"] >= 0
                    and (phase != "cold" or row["changed_bytes"] == row["binary_bytes"])
                    and 0 < row["patch_seconds"] <= row["cargo_seconds"], "invalid native staging receipt")
        if before:
            row["helper"] = helper_sample(before, self.volume("checkpoint"))
        with self.log.open("rb") as log:
            log.seek(offset)
            row["strip"] = check_log(log.read(), phase, self.args.keep_debug_info)
        self.record(phase, **row)
        return row

    def inventory(self, digest=False):
        require(self.cache.is_dir() and self.cache.resolve(strict=True) == self.cache, "unexpected cache")
        roots = {"cache": self.cache}
        if self.mode in HOST_LINK:
            roots["native"] = self.native
        if self.mode == "compressed-final":
            require(not any(self.native.iterdir()), "native staging survived")
        return {key: tree(path, digest, folders=(".",)) for key, path in roots.items()}

    def storage(self, phase):
        files = self.inventory()
        state = self.volume("checkpoint") if self.tool else {}
        cache = state["physical_bytes"] if self.tool else files["cache"]["apfs_unique_bytes"]
        total = cache + files.get("native", {}).get("apfs_unique_bytes", 0)
        require(min(cache, files["cache"]["files"]) > 0, "empty build output")
        self.record(phase, inventory=files, host_bytes=total, **state)

    def compare(self, before):
        after = self.inventory(True)
        require(before.keys() == after.keys() and all(
            before[k][f] == after[k][f] for k in before for f in ("files", "logical_bytes", "sha256")),
            "output changed across remount")
        size = self.check(None)
        if self.mode in ("units", *BUILTIN):
            self.verify_unit()
        self.record("reread", verified=True, binary_bytes=size,
                    inventory=after,
                    files=sum(item["files"] for item in after.values()))
        self.run_command("unchanged", None)
        self.samples[-1]["reopened"] = True

    def reopen(self, before):
        if self.tool:
            self.record("verify", **self.volume("verify"))
            with ExitStack() as stack:
                self.mount(stack, reopen=True)
                self.compare(before)
            self.record("last_verify", **self.volume("verify"))
        else:
            self.compare(before)


def participants(args):
    """Keep each native directory, build cache and SmartDisk image independent."""
    yield "native", "native", None, args.codec
    if args.compare_active:
        for engine, codec in (("rust", "lzmesh"), ("blood", "lzmesh"),
                              ("blood", "lzbitmap"), ("rust", "lzbitmap")):
            tool = args.tool if engine == "rust" else args.compare_active
            yield f"{engine}-{codec}", "active", tool, codec
    else:
        for mode in args.mode:
            yield mode, mode, args.tool, args.codec


def helper_digests(args):
    def digest(tool):
        return hashlib.sha256(tool.read_bytes()).hexdigest()
    if args.compare_active:
        return dict(helpers=dict(rust=digest(args.tool), blood=digest(args.compare_active)))
    return dict(helper_sha256=digest(args.tool))


def experiment(args, folder):
    identities = helper_digests(args)
    builders = {}
    for i, (label, mode, tool, codec) in enumerate(participants(args)):
        root = folder / f"case-{i}"
        root.mkdir()
        child = argparse.Namespace(**dict(vars(args), tool=tool, codec=codec))
        child.options = ["--codec", codec, "--block-kib", str(args.block_kib), "--dedup", args.dedup]
        builders[label] = Command(child, root, mode)
        builders[label].prepare()
    require(len({item.original for item in builders.values()}) == 1, "inconsistent initial sources")
    rounds = []
    with ExitStack() as stack:
        for label, item in builders.items():
            item.start(stack)
            if args.compare_active and label != "native":
                require(label == item.config["engine"] + "-" + item.config["codec"],
                        "wrong helper for active comparison")
        for phase, tag, names in command_schedule(list(builders), args.edits, args.edit_order):
            rounds.append(dict(phase=phase, tag=tag, order=names))
            for name in names:
                print(name, phase, tag or "", file=sys.stderr, flush=True)
                builders[name].run_command(phase, tag)
            if phase in ("cold", "restore"):
                for item in builders.values():
                    item.storage("built" if phase == "cold" else "edited")
        before = {name: item.inventory(True) for name, item in builders.items()}
        for name, item in builders.items():
            item.record("readback", inventory=before[name])
    trials = {}
    for label, item in builders.items():
        item.reopen(before[label])
        trials[label] = dict(config=item.config, samples=item.samples)
    require(helper_digests(args) == identities, "helper changed during trial")
    return dict(verified=True, schema=2 if args.compare_active else 1, **identities,
                machine=platform.machine(), system=platform.mac_ver()[0],
                rustc=sp.check_output([args.cargo.with_name("rustc"), "--version"], text=True).strip(),
                revision=args.revision, edits=args.edits, jobs=args.jobs, incremental=args.incremental,
                edit_order=args.edit_order, edit_mode="varied" if args.varied_edits else "tag",
                keep_debug_info=args.keep_debug_info,
                schedule=rounds, trials=trials)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("repo", "cargo", "registry", "scratch", "tool"):
        parser.add_argument("--" + name, type=lambda p: Path(p).resolve(strict=True), required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--mode", choices=MODES, action="append", required=True)
    parser.add_argument("--compare-active", type=lambda p: Path(p).resolve(strict=True), metavar="BLOOD",
                        help="pair --tool RUST with BLOOD on LZMesh and LZBitmap using one native control")
    parser.add_argument("--patch", type=lambda p: Path(p).resolve(strict=True))
    parser.add_argument("--edits", type=int, choices=range(1, 21), default=6)
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=4)
    parser.add_argument("--varied-edits", action="store_true")
    parser.add_argument("--edit-order", choices=("interleaved", "consecutive"), default="interleaved",
                        help="alternate storage layouts or repeat edits in one checkout at a time")
    parser.add_argument("--keep-debug-info", action="store_true")
    parser.add_argument("--incremental", action="store_true")
    parser.add_argument("--codec", choices=CODECS, default="lzmesh")
    parser.add_argument("--block-kib", type=int, choices=BLOCK_KIB, default=128)
    parser.add_argument("--dedup", choices=("on", "off"), default="on")
    args = parser.parse_args()
    if len(set(args.mode)) != len(args.mode) or ("compressed-final" in args.mode) != bool(args.patch):
        parser.error("choose each mode once and supply --patch only with compressed-final")
    if "active" in args.mode and not args.incremental:
        parser.error("active requires --incremental")
    if args.compare_active and (args.mode != ["active"] or args.edits not in (10, 20)
                                or args.edit_order != "interleaved" or args.codec != "lzmesh"
                                or args.block_kib != 128 or args.dedup != "on" or args.tool.samefile(args.compare_active)):
        parser.error("use different helpers, --mode active, 10 or 20 interleaved edits and default codec settings")
    if not re.fullmatch("[0-9a-f]{40}", args.revision) or sys.platform != "darwin":
        parser.error("require a pinned commit on macOS")
    if any(args.scratch == x or x in args.scratch.parents for x in (args.repo, args.registry)):
        parser.error("choose scratch space outside source and registry")
    os.umask(0o077)
    root = Path(tempfile.mkdtemp(prefix="smartdisk-commands-real-", dir=args.scratch))
    info = root.stat()
    try:
        data = json.dumps(experiment(args, root), allow_nan=False, sort_keys=True)
        remove_verified_scratch(root, (info.st_dev, info.st_ino))
        print(data)
    except BaseException:
        print("Failed command trial", root.name, file=sys.stderr)
        if root.exists() and os.path.samestat(root.lstat(), info):
            with (root / "failure.txt").open("x") as failure:
                traceback.print_exc(file=failure)
        raise


if __name__ == "__main__":
    main()
