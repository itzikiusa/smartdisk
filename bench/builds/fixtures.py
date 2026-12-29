"""Isolated build inputs and compiler commands for run.py."""

import contextlib
import ctypes
import hashlib
import os
import re
import resource
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SUMMARY = "build=172,docs=131,logs=110"


def make_volume_barrier(device):
    """Return a macOS volume-wide flush function, loaded only on explicit request."""
    try:
        sync_volume = ctypes.CDLL(None, use_errno=True).sync_volume_np
    except AttributeError as exc:
        raise RuntimeError("this system does not provide macOS sync_volume_np") from exc
    sync_volume.argtypes = (ctypes.c_char_p, ctypes.c_int)
    sync_volume.restype = ctypes.c_int

    def flush(path):
        if path.stat().st_dev != device:
            raise RuntimeError("filesystem changed before volume sync")
        # Darwin unistd.h defines SYNC_VOLUME_FULLSYNC = 1, SYNC_VOLUME_WAIT = 2.
        if sync_volume(os.fsencode(path), 0x01 | 0x02) != 0:
            error = ctypes.get_errno()
            raise OSError(error, "sync_volume_np failed: " + os.strerror(error))

    return flush


def environment(root, jobs):
    env = {key: os.environ[key] for key in ("PATH", "DEVELOPER_DIR", "SDKROOT", "MACOSX_DEPLOYMENT_TARGET")
           if key in os.environ}
    home = root / "home"
    tmp = root / "tmp"
    home.mkdir()
    tmp.mkdir()
    return dict(env, HOME=str(home), TMPDIR=str(tmp), XDG_CACHE_HOME=str(home / "cache"),
                XDG_CONFIG_HOME=str(home / "config"), GOTOOLCHAIN="local", GOENV="off",
                GOPROXY="off", GOSUMDB="off", GOWORK="off", GOMAXPROCS=str(jobs),
                CGO_ENABLED="0", CARGO_NET_OFFLINE="true", CARGO_BUILD_JOBS=str(jobs))


def toolchain(language, versions):
    with tempfile.TemporaryDirectory(prefix="smartdisk-tools-") as tmp:
        env = environment(Path(tmp), 1)
        if language == "rust":
            # Resolve rustup once. Build with the installed binaries, bypassing wrappers.
            env.update(RUSTUP_AUTO_INSTALL="0", RUSTUP_HOME=os.environ.get("RUSTUP_HOME", str(Path.home() / ".rustup")))
            sysroot = subprocess.check_output(["rustc", "--print", "sysroot"], env=env, text=True).strip()
            tools = {name: str(Path(sysroot) / "bin" / name) for name in ("cargo", "rustc")}
        else:
            tools = {"go": shutil.which("go")}
        for name, path in tools.items():
            if not path or not os.access(path, os.X_OK):
                raise RuntimeError("missing installed toolchain binary " + name)
            flag = "version" if name == "go" else "--version"
            versions[name] = subprocess.check_output([path, flag], cwd=tmp, env=env, text=True).strip()
        return tools


def stage_crates(home):
    # Cargo 1.85+ sparse index layout. Copy only the exact locked archives and their
    # index entries so fetch and build never acquire locks in the user's Cargo home.
    registry = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo")) / "registry"
    lock = (FIXTURES / "Cargo.medium.lock").read_text()
    archives = re.findall(r'^name = "([\w-]+)"\nversion = "([\w.+-]+)"\nsource = "[^"]+"\n'
                          r'checksum = "([a-f0-9]{64})"$', lock, re.MULTILINE)
    if not archives or len(archives) != lock.count("checksum ="):
        raise RuntimeError("unsupported Cargo.medium.lock layout")
    missing = []
    for crate, version, checksum in archives:
        name = f"{crate}-{version}.crate"
        source = next((p for p in (registry / "cache").glob("index.crates.io-*/" + name)
                       if (registry / "index" / p.parent.name / "config.json").is_file()), None)
        if not source:
            missing.append(name)
            continue
        key = source.parent.name
        data = source.read_bytes()
        if hashlib.sha256(data).hexdigest() != checksum:
            raise RuntimeError("mismatched local crate checksum for " + name)
        destination = home / "registry/cache" / key / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        prefix = str(len(crate)) if len(crate) <= 2 else (
            f"3/{crate[0]}" if len(crate) == 3 else f"{crate[:2]}/{crate[2:4]}")
        for path in ("config.json", f".cache/{prefix}/{crate}"):
            rel = Path("index") / key / path
            target = home / "registry" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                shutil.copyfile(registry / rel, target)
    if missing:
        raise RuntimeError("offline medium Rust fixture needs cached crates: " + ", ".join(missing))


@contextlib.contextmanager
def registry_for(args, language, tools):
    if language != "rust" or args.rust_profile == "small":
        yield None
        return
    with tempfile.TemporaryDirectory(dir=args.baseline, prefix="smartdisk-deps-") as tmp:
        registry = Path(tmp) / "isolated-cargo"
        stage_crates(registry)
        seed = Checkout(Path(tmp) / "seed", language, tools, args.jobs, registry)
        seed.write("A00000")
        subprocess.run([tools["cargo"], "fetch", "--offline", "--locked"],
                       check=True, cwd=seed.root, env=seed.env)
        yield registry


def git(cwd, *args):
    env = dict(PATH=os.environ["PATH"], HOME=str(cwd), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null", *args],
                                   cwd=cwd, env=env, text=True).strip()


def checkout(directory, name, language, tools, args, registry, tag, outputs=None):
    root = directory / name
    if args.git_worktrees:
        seed = directory / "seed.git"
        if not seed.exists():
            git(directory, "init", "--bare", "--template=", "--quiet", seed)
        git(seed, "worktree", "add", "--quiet", "--orphan", "-b", name, root)
        common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if Path(common).resolve() != seed.resolve():
            raise RuntimeError("worktree has unexpected common directory")
    runner = args.placement == "runner"
    destination = outputs if runner or outputs is None else outputs / name
    tree = Checkout(root, language, tools, args.jobs, registry, destination, runner=runner)
    tree.write(tag)
    if args.git_worktrees:
        # Stage identical dependencies so both worktrees share real Git objects.
        git(root, "add", "--all")
    return tree


class Checkout:
    def __init__(self, root, language, tools, jobs, registry, outputs=None, runner=False):
        self.root = root
        root.mkdir(exist_ok=True)
        self.outputs = outputs or root
        self.env = environment(root, jobs)
        if runner:
            # Mirror VolumeCLI/Run.swift inside a private per-side, per-round directory.
            # Cargo outputs are unique per cwd. Go owns one cache across both checkouts.
            if outputs is None:
                raise ValueError("runner placement needs a dedicated output directory")
            key = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:32]
            cargo = outputs / "cargo" / key
            self.env.update(SMARTDISK_VOLUME=str(outputs), CARGO_TARGET_DIR=str(cargo / "target"),
                            CARGO_BUILD_BUILD_DIR=str(cargo / "intermediates"), GOCACHE=str(outputs / "go-build"))
        elif outputs is not None:
            outputs.mkdir()
        if language == "rust":
            (root / "src").mkdir()
            (root / "catalog").mkdir()
            (root / "catalog/Cargo.toml").write_text(
                '[package]\nname = "catalog"\nversion = "0.1.0"\nedition = "2021"\n'
                '[lib]\npath = "catalog.rs"\n')
            shutil.copyfile(FIXTURES / "catalog.rs", root / "catalog/catalog.rs")
            if not runner:
                target = str(self.outputs / "target")
                self.env.update(CARGO_TARGET_DIR=target, CARGO_BUILD_BUILD_DIR=target)
            self.env.update(CARGO_HOME=str(registry or root / "home/.cargo"), RUSTC=tools["rustc"],
                            RUSTC_WRAPPER="", RUSTC_WORKSPACE_WRAPPER="")
            self.source = root / "src/main.rs"
            self.binary = Path(self.env["CARGO_TARGET_DIR"]) / "debug/report"
            self.command = [tools["cargo"], "build", "--quiet", "--offline", "-j", str(jobs)]
            if registry:
                self.template = (FIXTURES / "medium.rs.in").read_text()
                shutil.copyfile(FIXTURES / "Cargo.medium.toml", root / "Cargo.toml")
                shutil.copyfile(FIXTURES / "Cargo.medium.lock", root / "Cargo.lock")
                self.command.append("--locked")
            else:
                self.template = (FIXTURES / "main.rs.in").read_text()
                (root / "Cargo.toml").write_text(
                    '[package]\nname = "report"\nversion = "0.1.0"\nedition = "2021"\n'
                    '[dependencies]\ncatalog = { path = "catalog" }\n[workspace]\n')
        else:
            (root / "build").mkdir()
            (root / "go.mod").write_text("module local.invalid/report\n\ngo 1.20\n")
            self.env.update(GOCACHE=str(self.outputs / "go-build"), GOPATH=str(root / "home/go"),
                            GOMODCACHE=str(root / "home/go/pkg/mod"), GOTMPDIR=str(root / "tmp"))
            self.source = root / "main.go"
            self.template = (FIXTURES / "main.go.in").read_text()
            self.binary = root / "build/report"
            self.command = [tools["go"], "build", "-p", str(jobs), "-trimpath", "-buildvcs=false",
                            "-o", str(self.binary), "."]

    def write(self, tag):
        self.tag = tag
        self.source.write_text(self.template.replace("@TAG@", tag))

    def build(self, edit_tag=None, barrier=None):
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        start = time.perf_counter_ns()
        if edit_tag is not None:
            self.write(edit_tag)
        build_start = time.perf_counter_ns()
        subprocess.run(self.command, check=True, cwd=self.root, env=self.env, stdout=subprocess.DEVNULL)
        end = time.perf_counter_ns()
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        if barrier:
            barrier(self.outputs)
            synced = time.perf_counter_ns()
        # A stale executable or wrong checkout must fail even when the build exits zero.
        value = subprocess.check_output([self.binary], cwd=self.root, env=self.env, text=True).strip()
        if value != self.tag + " " + SUMMARY:
            raise RuntimeError("incorrect executable output " + repr(value))
        sample = dict(build_ms=(end - build_start) / 1e6, edit_and_build_ms=(end - start) / 1e6)
        sample["compiler_user_ms"] = (after.ru_utime - before.ru_utime) * 1000
        sample["compiler_system_ms"] = (after.ru_stime - before.ru_stime) * 1000
        if barrier:
            sample.update(sync_ms=(synced - end) / 1e6, edit_build_sync_ms=(synced - start) / 1e6)
        return sample
