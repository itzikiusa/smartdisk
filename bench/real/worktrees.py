#!/usr/bin/env python3
"""Measure serial Otto builds in independent archives on one fresh filesystem."""
import argparse
from contextlib import contextmanager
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
from run import (Build, GIB, check_offline, check_online, remove_verified_scratch, require,
                 revision, sharing)
from paired import BLOCK_KIB, CODECS, timing
from apfs_usage import Allocation


TREE_GIB = 12
RESERVE_GIB = 32


def space_required(trees, mounted):
    """Budget the full native footprint. Check mounted growth at each step."""
    return max(50, RESERVE_GIB + TREE_GIB * (1 if mounted else trees)) * GIB


def output_root(root, number):
    return root / f"tree-{number:02d}"


def inventory(root, count, digest=False):
    """Scan only compiler output, charging hard links once across all checkouts.

    Serializing the first occurrence of each inode also checks hard link topology
    across a remount without relying on a device or inode number staying fixed.
    The same readback also counts whole files matching an earlier checkout.
    Keep the hashes in memory. Matching bytes may already share disk space.
    """
    start = time.monotonic()
    device = root.lstat().st_dev
    require(root.resolve(strict=True) == root and root.is_dir(), "unexpected output root")
    seen = {}
    logical = 0
    allocation = Allocation()
    manifest = hashlib.sha256()
    first_tree, matches = {}, []

    def field(value):
        manifest.update(len(value).to_bytes(8, "big"))
        manifest.update(value)

    def visit(path):
        nonlocal logical
        info = path.lstat()
        require(info.st_dev == device, "unexpected filesystem under output")
        if digest:
            field(os.fsencode(path.relative_to(root)))
            field(str(info.st_mode).encode())
        if stat.S_ISDIR(info.st_mode):
            for child in sorted(path.iterdir()):
                visit(child)
            return
        require(stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode), "unexpected output file type")
        if info.st_ino in seen:
            if digest:
                field(b"link" + str(seen[info.st_ino]).encode())
            return
        seen[info.st_ino] = len(seen)
        logical += info.st_size
        allocation.visit(path, info)
        if not digest:
            return
        if stat.S_ISLNK(info.st_mode):
            field(b"symlink" + os.fsencode(os.readlink(path)))
            return
        file_hash = hashlib.sha256()
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as handle:
            require(os.path.samestat(info, os.fstat(handle.fileno())), "output changed during readback")
            while data := handle.read(1024 ** 2):
                file_hash.update(data)
            require(handle.tell() == info.st_size, "incomplete output readback")
        fingerprint = file_hash.digest()
        field(b"file" + fingerprint)
        if info.st_size and first_tree.setdefault((info.st_size, fingerprint), number) < number:
            matches[-1]["files"] += 1
            matches[-1]["bytes"] += info.st_size

    for number in range(1, count + 1):
        if digest:
            matches.append(dict(files=0, bytes=0))
        folder = output_root(root, number)
        require(stat.S_ISDIR(folder.lstat().st_mode) and folder.lstat().st_dev == device,
                "unexpected checkout output root")
        for name in ("target", "intermediates"):
            require(stat.S_ISDIR((folder / name).lstat().st_mode), "missing compiler output directory")
        visit(folder)
    stats = dict(files=len(seen), logical_bytes=logical, **allocation.fields(),
                 seconds=time.monotonic() - start)
    if digest:
        stats["earlier_matches"] = matches
    return stats, manifest.digest() if digest else None


def cargo_result(output, code, binary, warm):
    """Count all compiler artifacts, including dependencies. Keep paths in the private log."""
    events = [json.loads(line) for line in output.splitlines()]
    finished = [e["success"] for e in events if e["reason"] == "build-finished"]
    require(code == 0 and len(finished) == 1 and finished[0] is True, "Cargo did not finish successfully")
    artifacts = [e for e in events if e["reason"] == "compiler-artifact"]
    require(all(type(e["fresh"]) is bool for e in artifacts), "invalid Cargo cache status")
    app = [e for e in artifacts if e["target"]["name"] == "ottod" and "bin" in e["target"]["kind"]]
    require(len(app) == 1 and app[0]["executable"] == str(binary)
            and app[0]["fresh"] is warm, "unexpected executable location or reuse")
    fresh = sum(e["fresh"] for e in artifacts)
    require(not warm or fresh == len(artifacts), "Cargo recompiled an unchanged artifact")
    return dict(fresh=warm, artifacts=len(artifacts), fresh_artifacts=fresh)


def isolate(env):
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
               GIT_ALLOW_PROTOCOL="file", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0",
               GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.hooksPath", GIT_CONFIG_VALUE_0=os.devnull)


class Checkout(Build):
    """One native source, home and log, with its own pair of build output directories."""
    def __init__(self, trial, number, archive):
        work = trial.work / f"source-{number:02d}"
        work.mkdir()
        super().__init__(trial.args, work)
        self.number = number
        self.tag = f"edit-{number}"
        self.root = output_root(trial.root, number)
        self.binary = self.root / "target/debug/ottod"
        self.env.update(CARGO_TARGET_DIR=str(self.root / "target"),
                        CARGO_BUILD_BUILD_DIR=str(self.root / "intermediates"))
        isolate(self.env)
        self.src.mkdir()
        self.registry = work / "cache/registry"
        self.registry.parent.mkdir()
        self.registry.symlink_to(trial.registry, target_is_directory=True)
        archive.seek(0)
        sp.run(["/usr/bin/tar", "-xf", "-", "-C", self.src], env=self.env,
               cwd=work, stdin=archive, check=True)
        require(self.entry.resolve(strict=True) == self.entry and self.entry.is_file(), "linked source entrypoint")
        self.entry.write_text(revision(self.entry.read_text(), self.tag))
        require(not os.path.lexists(self.src / "target"), "unexpected in-source target directory")

    def probe(self):
        require(self.binary.resolve(strict=True) == self.binary and self.binary.is_file()
                and self.binary.stat().st_dev == self.root.stat().st_dev, "unexpected executable")
        self.check_signature()
        for arg, expected in (("prewarm-exec", b""), ("smartdisk-benchmark", (self.tag + "\n").encode())):
            result = sp.check_output([self.binary, arg], env=self.env, cwd=self.src, stdin=sp.DEVNULL)
            require(result == expected, "wrong executable or checkout tag")
        return self.binary.stat().st_size

    def compile(self, warm):
        cmd = [self.args.cargo, "build", "-p", "ottod", "--bin", "ottod", "--offline", "--locked",
               "-j", str(self.args.jobs), "--message-format=json"]
        with self.log.open("ab") as log:
            usage = resource.getrusage(resource.RUSAGE_CHILDREN)
            start = time.perf_counter()
            completed = sp.run(cmd, cwd=self.src, env=self.env, stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=log)
            seconds = time.perf_counter() - start
            done = resource.getrusage(resource.RUSAGE_CHILDREN)
            log.write(completed.stdout)
        status = cargo_result(completed.stdout, completed.returncode, self.binary, warm)
        require(not os.path.lexists(self.src / "target"), "Cargo wrote to the source checkout")
        return dict(seconds=seconds, user_seconds=done.ru_utime - usage.ru_utime,
                    system_seconds=done.ru_stime - usage.ru_stime, verified=True, tag=self.tag,
                    binary_bytes=self.probe(), **status)


class Worktrees(Build):
    def __init__(self, args, scratch):
        super().__init__(args, scratch)
        isolate(self.env)
        self.registry = scratch / "registry"
        self.checkouts = []
        self.identity = scratch.lstat()
        self.store_identity = None

    def prepare(self):
        require(shutil.disk_usage(self.work).free >= space_required(self.args.trees, bool(self.tool)),
                "insufficient scratch space for the requested checkout count")
        require(not any(os.path.lexists(p / ".cargo" / name) for p in self.work.parents
                        for name in ("config", "config.toml")), "scratch has an ancestor Cargo config")
        git = ["/usr/bin/git", "-C", self.args.repo]
        actual = sp.check_output([*git, "rev-parse", "--verify", self.args.revision + "^{commit}"], env=self.env)
        require(actual.decode().strip() == self.args.revision, "expected a full commit ID")
        sp.run(["/bin/cp", "-cR", self.args.registry, self.registry], env=self.env, check=True)
        require(self.registry.is_dir() and self.registry.resolve() == self.registry, "unexpected registry copy")
        with tempfile.TemporaryFile(dir=self.work) as archive:
            sp.run([*git, "archive", "--format=tar", self.args.revision], env=self.env, stdout=archive, check=True)
            for n in range(1, self.args.trees + 1):
                self.checkouts.append(Checkout(self, n, archive))

    def volume(self, action, *params):
        require(os.path.samestat(self.identity, self.work.lstat()), "scratch directory changed")
        if action == "create":
            require(not os.path.lexists(self.store), "the new store already exists")
        else:
            require(os.path.samestat(self.store_identity, self.store.lstat()), "store directory changed")
        start = time.perf_counter()
        status = self.tool.invoke(action, self.store, *params)
        seconds = time.perf_counter() - start
        online = action in ("mount", "checkpoint")
        require(status["mounted"] is online and status["cleanup_pending"] is False
                and status["verification_required"] is False and not status.get("storage_error")
                and status["path"] == str(self.store) and status["mountpoint"] == str(self.root)
                and status["id"] == "builds" and status["capacity_bytes"] == self.args.capacity * GIB
                and type(status["physical_bytes"]) is int and status["physical_bytes"] > 0,
                "unexpected storage state")
        keys = ("id", "engine", "engine_build", "codec", "block_bytes", "shared_blocks", "capacity_bytes")
        config = {k: status[k] for k in keys}
        if action == "create":
            self.store_identity = self.store.lstat()
            require(stat.S_ISDIR(self.store_identity.st_mode) and self.store_identity.st_dev == self.identity.st_dev,
                    "unexpected store directory")
            require(config["engine"] in ("blood", "rust") and re.fullmatch(r"[0-9a-f]{64}", config["engine_build"])
                    and config["codec"] == (self.args.codec or "lzbitmap")
                    and config["block_bytes"] == (self.args.block_kib or 64) * 1024
                    and config["shared_blocks"] is (self.args.dedup != "off"), "incorrect storage configuration")
            self.config = config
        require(config == self.config, "storage configuration changed")
        row = dict(physical_bytes=status["physical_bytes"], helper_seconds=seconds)
        if online:
            check_online(self.store)
            require(type(status["used_bytes"]) is int and 0 <= status["used_bytes"] <= status["capacity_bytes"],
                    "invalid mounted usage")
            row.update(metrics=timing.counters(status["metrics"]), used_bytes=status["used_bytes"])
        else:
            check_offline(self.store)
        if action == "verify":
            row["sharing"] = sharing(status)
            require(row["sharing"]["objects"] > 0, "empty verified image")
        return row

    @contextmanager
    def attached(self, reopening):
        if not self.tool:
            if not reopening:
                self.root.mkdir(parents=True)
            yield
            return
        try:
            self.record("remount" if reopening else "mount", **self.volume("mount"))
            yield
        finally:
            self.record("last_eject" if reopening else "eject", **self.volume("eject"))
        self.record("last_verify" if reopening else "verify", **self.volume("verify"))

    def snapshot(self, phase, count):
        row = self.volume("checkpoint") if self.tool else {}
        sizes, _ = inventory(self.root, count)
        cost = row.get("physical_bytes", sizes["apfs_unique_bytes"])
        require(not count or (cost > 0 and sizes["logical_bytes"] > 0), "empty build output")
        self.record(phase, tree=count, host_bytes=cost, **sizes, **row)

    def build_tree(self, checkout, phase):
        cold = phase == "cold"
        need = RESERVE_GIB + (TREE_GIB if cold else 0)
        require(shutil.disk_usage(self.work).free >= need * GIB, "scratch space reserve reached")
        if self.tool:
            check_online(self.store)
            require(not cold or shutil.disk_usage(self.root).free >= TREE_GIB * GIB,
                    "insufficient space inside the mounted volume")
        if cold:
            checkout.root.mkdir()
        require(checkout.root.resolve() == checkout.root and checkout.root.stat().st_dev == self.root.stat().st_dev,
                "unexpected checkout destination")
        print("Starting", phase, checkout.number, file=sys.stderr, flush=True)
        self.record(phase, tree=checkout.number, **checkout.compile(not cold))

    def run(self):
        self.prepare()
        if self.tool:
            self.record("create", **self.volume("create", "builds", str(self.args.capacity), *self.args.options))
        with self.attached(False):
            self.snapshot("before", 0)
            for checkout in self.checkouts:
                self.build_tree(checkout, "cold")
                self.build_tree(checkout, "warm")
                self.snapshot("built", checkout.number)
            initial, expected = inventory(self.root, self.args.trees, True)
            self.record("readback", **initial)
        with self.attached(True):
            final, actual = inventory(self.root, self.args.trees, True)
            require(actual == expected and all(initial[k] == final[k]
                                               for k in ("files", "logical_bytes", "earlier_matches")),
                    "build outputs differ after reopen")
            self.record("reread", verified=True, **final)
            # Check every old executable before allowing Cargo to touch any output.
            for checkout in self.checkouts:
                self.record("reopen-exec", tree=checkout.number, tag=checkout.tag,
                            binary_bytes=checkout.probe(), verified=True)
            for checkout in self.checkouts:
                self.build_tree(checkout, "reopen-reuse")
            self.snapshot("reopened", self.args.trees)
        for checkout in self.checkouts:
            require(b"stripping debug info with" not in checkout.log.read_bytes(), "rust-objcopy failed")
        version = sp.check_output([self.env["RUSTC"], "--version"], env=self.env, text=True).strip()
        require(re.fullmatch(r"rustc [A-Za-z0-9.+-]+( \([A-Za-z0-9 .+-]+\))?", version),
                "unexpected rustc version format")
        return dict(schema=1, layout="worktrees", revision=self.args.revision, samples=self.samples,
                    trees=self.args.trees, jobs=self.args.jobs, incremental=self.args.incremental,
                    config=self.config, verified=True, objcopy_checked=True, manifest_equal=True,
                    signatures_checked=platform.machine() == "arm64", shared_registry=True,
                    system=platform.mac_ver()[0], machine=platform.machine(), rustc=version)

    def cleanup(self):
        require(os.path.samestat(self.identity, self.work.lstat()), "scratch directory changed")
        check_offline(self.work)
        # The generic cleanup guard refuses linked directories. Detach exactly
        # the registry symlinks we created, only after validating the full set.
        links = [checkout.registry for checkout in self.checkouts]
        require(len(links) == self.args.trees and self.registry.resolve(strict=True) == self.registry
                and all(p.parent.resolve(strict=True) == p.parent and p.is_symlink()
                        and p.resolve(strict=True) == self.registry for p in links),
                "unexpected registry links")
        for path in links:
            path.unlink()
        remove_verified_scratch(self.work, (self.identity.st_dev, self.identity.st_ino))


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("repo", "cargo", "registry", "scratch"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--tool", type=Path, help="omit for the native APFS control")
    parser.add_argument("--revision", required=True)
    parser.add_argument("--trees", type=int, choices=range(1, 17), default=3)
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=4)
    parser.add_argument("--capacity", type=int, default=256, metavar="GIB")
    parser.add_argument("--incremental", action="store_true")
    parser.add_argument("--codec", choices=CODECS)
    parser.add_argument("--block-kib", type=int, choices=BLOCK_KIB)
    parser.add_argument("--dedup", choices=("on", "off"))
    args = parser.parse_args(argv)
    if not re.fullmatch("[0-9a-f]{40}", args.revision) or sys.platform != "darwin":
        parser.error("requires macOS and a full commit ID")
    if not 1 <= args.capacity <= 4096 or (args.tool and args.capacity < args.trees * TREE_GIB + 4):
        parser.error("choose 1–4096 GiB and allow at least 12 GiB per mounted tree plus 4 GiB")
    for name in ("repo", "cargo", "registry", "scratch", "tool"):
        value = getattr(args, name)
        if value:
            setattr(args, name, value.resolve(strict=True))
    if any(args.scratch == p or p in args.scratch.parents for p in (args.repo, args.registry)):
        parser.error("choose scratch space outside source and registry")
    if not all(p.is_dir() for p in (args.repo, args.registry, args.scratch)):
        parser.error("expected local repo, registry and scratch directories")
    for path in (args.cargo, args.cargo.with_name("rustc"), args.tool):
        if path and not (path.is_file() and os.access(path, os.X_OK)):
            parser.error("expected installed executables")
    args.options = []
    for flag, value in (("--codec", args.codec), ("--block-kib", args.block_kib), ("--dedup", args.dedup)):
        if value is not None:
            args.options.extend([flag, str(value)])
    return args


def main():
    args = arguments()
    os.umask(0o077)
    root = Path(tempfile.mkdtemp(prefix="smartdisk-worktrees-", dir=args.scratch))
    try:
        trial = Worktrees(args, root)
        result = json.dumps(trial.run(), indent=2, sort_keys=True, allow_nan=False)
        trial.cleanup()
        print(result)
    except BaseException:
        print("Retained failed trial", root, file=sys.stderr)
        raise


if __name__ == "__main__":
    main()
