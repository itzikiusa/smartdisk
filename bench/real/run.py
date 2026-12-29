#!/usr/bin/env python3
"""Build an isolated, trusted Otto snapshot. No package sources or filenames in JSON."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import resource
import shutil
import stat
import subprocess as sp
import sys
import tempfile
import time

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HERE / "data"), str(HERE / "builds")]
from test_mounted import Tool, check_online, check_offline, remove_verified_scratch, sharing
from fixtures import environment
from workloads import require
from apfs_usage import Allocation

GIB = 1024 ** 3
MAIN = "fn main() -> ExitCode {"


def tree(root, digest=False, folders=("target", "intermediates")):
    """Count unique inodes for size, but hash every path, type and permissions."""
    h = hashlib.sha256()
    start = time.monotonic()
    seen = set()
    size = 0
    allocation = Allocation()
    device = root.stat().st_dev
    for name in folders:
        folder = root / name
        if not folder.exists():
            continue
        require(folder.is_dir() and not folder.is_symlink(), "invalid build root")
        for path in sorted(folder.rglob("*")):
            item = path.lstat()
            require(item.st_dev == device, "unexpected filesystem in output")
            if digest:
                h.update(os.fsencode(path.relative_to(root)) + b"\x00" + str(item.st_mode).encode() + b"\x00")
            if stat.S_ISDIR(item.st_mode):
                continue
            if digest:
                if stat.S_ISLNK(item.st_mode):
                    h.update(os.fsencode(os.readlink(path)) + b"\x00")
                else:
                    require(stat.S_ISREG(item.st_mode), "unexpected special file")
                    file_hash = hashlib.sha256()
                    with path.open("rb") as f:
                        while data := f.read(1024 ** 2):
                            file_hash.update(data)
                    h.update(file_hash.digest())
            if item.st_ino not in seen:
                seen.add(item.st_ino)
                size += item.st_size
                allocation.visit(path, item)
    result = dict(logical_bytes=size, files=len(seen), **allocation.fields())
    if digest:
        result.update(seconds=time.monotonic() - start, sha256=h.hexdigest())
    return result


def revision(source, tag):
    require(source.count(MAIN) == 1 and re.fullmatch("edit-[0-9]+", tag), "unsupported source revision")
    branch = ('\n    if std::env::args().nth(1).as_deref() == Some("smartdisk-benchmark") {'
              ' println!("' + tag + '"); return ExitCode::SUCCESS; }')
    return source.replace(MAIN, MAIN + branch)


class Build:
    def __init__(self, args, scratch):
        self.work = scratch
        self.args = args
        self.store = self.work / "image"
        self.root = self.store / "Volume"
        self.src = self.work / "src"
        self.entry = self.src / "crates/ottod/src/main.rs"
        self.binary = self.root / "target/debug/ottod"
        self.log = self.work / "cargo.log"
        self.samples = []
        self.tool = Tool(args.tool, self.work) if args.tool else None
        self.config = None
        self.env = environment(scratch, args.jobs)
        # Some installed rust-objcopy binaries resolve libLLVM relative to
        # rustlib/<arch>/bin instead of the actual toolchain lib directory.
        # Limit the fallback to this benchmark process tree.
        tool_lib = args.cargo.parent.parent / "lib"
        if (tool_lib / "libLLVM.dylib").is_file():
            self.env["DYLD_FALLBACK_LIBRARY_PATH"] = str(tool_lib)
        self.env.update(CARGO_INCREMENTAL=str(int(args.incremental)), RUST_TEST_THREADS="2",
                        CMAKE_BUILD_PARALLEL_LEVEL=str(args.jobs), CARGO_TARGET_DIR=str(self.root / "target"),
                        CARGO_BUILD_BUILD_DIR=str(self.root / "intermediates"),
                        CARGO_HOME=str(self.work / "cache"), RUSTC=str(args.cargo.with_name("rustc")),
                        RUSTDOC=str(args.cargo.with_name("rustdoc")))

    def prepare(self):
        # The source folder and registry are only read. Even build scripts run
        # in the archive with their own home, Cargo cache and target roots.
        require(shutil.disk_usage(self.work).free >= 50 * GIB, "less than 50 GiB free")
        self.src.mkdir()
        (self.work / "cache").mkdir()
        sp.run(["/bin/cp", "-cR", self.args.registry, self.work / "cache/registry"], check=True)
        with tempfile.TemporaryFile(dir=self.work) as archive:
            sp.run(["git", "-C", self.args.repo, "archive", "--format=tar", self.args.revision],
                   stdout=archive, check=True)
            archive.seek(0)
            sp.run(["/usr/bin/tar", "-xf", "-", "-C", self.src], stdin=archive, check=True)
        require(self.entry.resolve(strict=True) == self.entry, "linked source entrypoint")
        self.original = self.entry.read_text()
        revision(self.original, "edit-0")

    def volume(self, action, *params):
        start = time.perf_counter()
        status = self.tool.invoke(action, self.store, *params)
        seconds = time.perf_counter() - start
        online = action in ("mount", "checkpoint")
        require(status["mounted"] == online and not status["cleanup_pending"] and not status["verification_required"]
                and not status.get("storage_error") and status["path"] == str(self.store)
                and status["mountpoint"] == str(self.root) and status["capacity_bytes"] == 128 * GIB
                and status["id"] == "builds", "unexpected storage state")
        config = {k: status[k] for k in ("engine", "engine_build", "codec", "block_bytes", "shared_blocks")}
        if action == "create":
            self.config = config
        require(self.config == config, "storage configuration changed")
        if online:
            check_online(self.store)
            require(not status["metrics"]["errors"], "storage error")
        else:
            check_offline(self.store)
        row = dict(physical_bytes=status["physical_bytes"], helper_seconds=seconds)
        if action == "verify" and "sharing" in status:
            row["sharing"] = sharing(status)
        if online:
            row.update(metrics=status["metrics"], used_bytes=status["used_bytes"])
        return row

    def snapshot(self, name):
        stats = tree(self.root)
        if self.tool:
            stats.update(self.volume("checkpoint"))
        self.record(name, **stats)

    def record(self, name, **sample):
        row = dict(phase=name, **sample)
        self.samples.append(row)
        print(name, round(sample.get("seconds", 0), 3), sample.get("physical_bytes", ""), file=sys.stderr, flush=True)

    def verify_output(self, name):
        """Placement-specific checks go before the first executable probe."""
        return {}

    def check_signature(self):
        """Verify the linker's signed pages outside the compiler clock, including on reopen."""
        if platform.machine() == "arm64":
            sp.run(["/usr/bin/codesign", "--verify", "--strict", self.binary], check=True,
                   stdout=sp.DEVNULL, stderr=sp.PIPE)

    def compile_logged(self, cmd, log):
        """Darwin reports ru_maxrss in bytes. Reap this child, never an earlier build."""
        # The log is a regular file, so waiting before reading it cannot
        # deadlock on a full pipe. Preserve the status for Popen.__exit__.
        with sp.Popen(cmd, cwd=self.src, env=self.env, stdout=log, stderr=sp.STDOUT) as proc:
            pid, status, usage = os.wait4(proc.pid, 0)
            proc.returncode = os.waitstatus_to_exitcode(status)
            if proc.returncode:
                raise sp.CalledProcessError(proc.returncode, cmd)
            require(pid == proc.pid and usage.ru_maxrss > 0, "missing command peak RSS")
            return usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024)

    def build(self, name, tag=None, tests=False):
        require(shutil.disk_usage(self.work).free >= 32 * GIB, "less than 32 GiB free")
        if self.tool:
            check_online(self.store)
        cmd = ["test", "-p", "otto-core", "--lib"] if tests else ["build", "-p", "ottod"]
        with self.log.open("ab") as f:
            pos = f.tell()
            usage = resource.getrusage(resource.RUSAGE_CHILDREN)
            start = time.perf_counter()
            peak = self.compile_logged([self.args.cargo, *cmd, "--locked", "--offline", "-j", str(self.args.jobs)], f)
            seconds = time.perf_counter() - start
            done = resource.getrusage(resource.RUSAGE_CHILDREN)
        extra = self.verify_output(name)
        if not tests:
            self.check_signature()
            require(sp.check_output([self.binary, "prewarm-exec"], cwd=self.src, env=self.env) == b"",
                    "executable probe failed")
            if tag:
                response = sp.check_output([self.binary, "smartdisk-benchmark"], cwd=self.src, env=self.env)
                require(response.decode().strip() == tag, "wrong executable revision")
            extra["binary_bytes"] = self.binary.stat().st_size
        else:
            with self.log.open("rb") as f:
                f.seek(pos)
                result = re.search(rb"test result: ok\. (\d+) passed; 0 failed", f.read())
                require(result and int(result[1]) > 0, "no core test successes")
                extra["tests_passed"] = int(result[1])
        self.record(name, seconds=seconds, peak_rss_bytes=peak, user_seconds=done.ru_utime - usage.ru_utime,
                    system_seconds=done.ru_stime - usage.ru_stime, verified=True, **extra)

    def workload(self):
        self.build("cold")
        self.snapshot("built")
        for _ in range(3):
            self.build("unchanged")
        for i in range(self.args.edits):
            tag = "edit-%d" % i
            self.entry.write_text(revision(self.original, tag))
            self.build("edit", tag)
            self.build("warm", tag)
        self.entry.write_text(self.original)
        self.build("restore")
        self.snapshot("edited")
        self.build("core-tests", tests=True)

    def check_reopen(self):
        self.check_signature()
        require(sp.check_output([self.binary, "prewarm-exec"], cwd=self.src, env=self.env) == b"",
                "reopened executable failed")

    def run(self):
        self.prepare()
        if self.tool:
            self.record("create", **self.volume("create", "builds", "128", *self.args.options))
            self.record("mount", **self.volume("mount"))
        else:
            self.root.mkdir(parents=True)
        try:
            self.snapshot("before")
            self.workload()
            self.snapshot("tested")
            initial = tree(self.root, True)
            require(initial["files"] > 0, "empty output")
            self.record("readback", **initial)
        finally:
            if self.tool:
                self.record("eject", **self.volume("eject"))
        if self.tool:
            self.record("verify", **self.volume("verify"))
            self.record("remount", **self.volume("mount"))
            try:
                final = tree(self.root, True)
                for key in ("files", "logical_bytes", "sha256"):
                    require(final[key] == initial[key], "output changed after remount")
                self.check_reopen()
                self.record("reread", **final)
                self.snapshot("reopened")
            finally:
                self.record("last_eject", **self.volume("eject"))
            self.record("last_verify", **self.volume("verify"))
        log = self.log.read_bytes()
        require(b"stripping debug info with" not in log, "rust-objcopy failed during this run")
        return dict(verified=True, revision=self.args.revision, samples=self.samples, jobs=self.args.jobs,
                    objcopy_checked=True,
                    system=platform.mac_ver()[0], machine=platform.machine(), config=self.config,
                    incremental=self.args.incremental, edits=self.args.edits,
                    rustc=sp.check_output([self.env["RUSTC"], "--version"], text=True).strip())


def main(benchmark=Build):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("repo", "cargo", "registry", "scratch"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--tool", type=Path, help="omit for the native filesystem")
    parser.add_argument("--revision", required=True)
    parser.add_argument("--edits", type=int, choices=range(1, 21), default=5)
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=4)
    parser.add_argument("--incremental", action="store_true")
    parser.add_argument("--codec", choices=("lzbitmap", "lz4", "lzfse", "lzmesh", "lzraven", "raw"))
    parser.add_argument("--block-kib", type=int, choices=(4, 8, 16, 32, 64, 128))
    parser.add_argument("--dedup", choices=("on", "off"))
    args = parser.parse_args()
    if not re.fullmatch("[0-9a-f]{40}", args.revision) or sys.platform != "darwin":
        parser.error("requires macOS and a full commit ID")
    for name in ("repo", "cargo", "registry", "scratch", "tool"):
        value = getattr(args, name)
        if value:
            setattr(args, name, value.resolve(strict=True))
    if any(args.scratch == p or p in args.scratch.parents for p in (args.repo, args.registry)):
        parser.error("choose scratch space outside source and registry")
    args.options = []
    if args.codec:
        args.options.extend(["--codec", args.codec])
    if args.block_kib:
        args.options.extend(["--block-kib", str(args.block_kib)])
    if args.dedup:
        args.options.extend(["--dedup", args.dedup])
    os.umask(0o077)
    root = Path(tempfile.mkdtemp(prefix="smartdisk-real-", dir=args.scratch))
    st = root.lstat()
    try:
        result = benchmark(args, root).run()
        remove_verified_scratch(root, (st.st_dev, st.st_ino))
        print(json.dumps(result, indent=2, sort_keys=True))
    except BaseException:
        print("Retained failed trial", root, file=sys.stderr)
        raise


if __name__ == "__main__":
    main()
