#!/usr/bin/env python3
"""Opt in to one managed Cargo debug executable on a mounted SmartDisk."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess as sp
import sys
import time

BENCH = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BENCH), str(BENCH / "data")]
from deltalink.wrapper import patch_path
from hotlink.wrapper import directory, regular, require
from test_mounted import check_online
from workloads import VerificationError


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("init", "build"))
    parser.add_argument("--mode", choices=("compressed-final", "native-final"), required=True)
    parser.add_argument("--cargo", type=Path, required=True, help="absolute path to installed toolchain Cargo")
    parser.add_argument("--native", type=Path, required=True, help="new private native directory on init")
    parser.add_argument("--bin", required=True)
    parser.add_argument("--package")
    parser.add_argument("--jobs", type=int, choices=range(1, 9), default=4)
    parser.add_argument("--patch", type=Path, help="absolute path to the compiled patch.c helper")
    args = parser.parse_args(argv)
    if bool(args.patch) != (args.mode == "compressed-final"):
        parser.error("supply --patch only for compressed-final, where it is required")
    if not all(re.fullmatch("[a-zA-Z_][a-zA-Z_0-9-]*", x) for x in (args.bin, args.package or args.bin)):
        parser.error("use simple binary and package names")
    return args


def find_pin(volume):
    """The volume helper keeps an inherited directory descriptor open across exec."""
    expected = volume.stat()
    for name in os.listdir("/dev/fd"):
        if name.isdecimal() and int(name) >= 3:
            fd = int(name)
            try:
                if os.get_inheritable(fd) and os.path.samestat(os.fstat(fd), expected):
                    return fd
            except OSError:
                pass  # The descriptor used to enumerate /dev/fd is closed.
    raise ValueError("missing volume pin, launch directly through smartdisk-volume run or run-build")


def placement(project, native):
    volume = Path(os.environ["SMARTDISK_VOLUME"])
    require(volume.name == "Volume" and volume.is_absolute() and volume.resolve(strict=True) == volume,
            "expected a canonical SmartDisk volume")
    store = volume.parent
    directory(store)
    regular(store / "image.sdb")
    check_online(store)
    pin = find_pin(volume)
    # Mirror SmartDiskEngine/BuildCaches.swift. Never adopt its ordinary build paths.
    key = hashlib.sha256(os.fsencode(project)).hexdigest()[:32]
    base = volume / "cargo" / key
    for var, name in (("CARGO_TARGET_DIR", "target"), ("CARGO_BUILD_BUILD_DIR", "intermediates")):
        require(os.environ.get(var) == str(base / name), "expected --rust-caches build from this directory")
    require(native.is_absolute() and native.resolve() == native and "," not in str(native)
            and project not in native.parents and store not in native.parents
            and native.parent.stat().st_dev == store.stat().st_dev,
            "choose a canonical native path outside the checkout and SmartDisk folder on the host drive")
    directory(native.parent)
    tag = hashlib.sha256(os.fsencode(native)).hexdigest()[:24]
    return volume / (".smartdisk-edits-" + key + "-" + tag), pin


def settings(project):
    for key, value in os.environ.items():
        if value and (key.endswith("_WRAPPER") and "RUSTC" in key or
                      key in ("CARGO_BUILD_TARGET", "CARGO_BUILD_TARGET_DIR", "RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS")
                      or key.startswith(("SMARTDISK_DELTA_", "SMARTDISK_HOTLINK_", "SMARTDISK_TOOL_LIB"))):
            raise ValueError("remove conflicting " + key + " for this command")
    home = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo")).resolve()
    configs = {}
    for directory_path in [home, *(p / ".cargo" for p in (project, *project.parents))]:
        for name in ("config", "config.toml"):
            path = directory_path / name
            if os.path.lexists(path):
                require(path.is_file() and not path.is_symlink(), "expected regular Cargo configuration")
                raw = path.read_bytes()
                # Conservative guard for trusted projects. Explicit environment
                # settings below also disable any outer compiler wrapper.
                for line in raw.splitlines():
                    line = line.partition(b"#")[0].lower().replace(b"_", b"-")
                    require(not re.search(rb"wrapper|include|target-dir|build-dir|artifact-dir", line),
                            "unsupported Cargo wrapper, include or output override")
                configs[str(path)] = hashlib.sha256(raw).hexdigest()
    return dict(home=str(home), files=configs, incremental=os.environ.get("CARGO_INCREMENTAL"))


def toolchain(cargo):
    require(cargo.name == "cargo" and cargo.is_absolute() and cargo.parent.name == "bin",
            "use the installed Cargo executable under the toolchain bin directory")
    versions = {}
    for path in (cargo, cargo.with_name("rustc")):
        require(path.resolve(strict=True) == path and path.is_file() and path.stat().st_nlink == 1
                and os.access(path, os.X_OK) and not path.stat().st_mode & 0o7022,
                "choose installed Cargo and rustc binaries without proxies or links")
        raw = sp.check_output([path, "--version"], text=True).strip()
        parts = raw.split()
        require(len(parts) >= 2 and parts[0] == path.name and parts[1] in ("1.99.1", "1.100.0"),
                "this experiment only supports Cargo and rustc 1.99.1 or 1.100.0")
        versions[path.name] = [raw, path.stat().st_ino, path.stat().st_ctime_ns]
    require(versions["cargo"][0].split()[1] == versions["rustc"][0].split()[1], "mismatched toolchain")
    return versions


def private(path, device):
    inode = directory(path)
    st = path.stat()
    require(st.st_dev == device and stat.S_IMODE(st.st_mode) == 0o700, "expected private project directories")
    return inode


class Launch:
    def __init__(self, args):
        self.args = args
        self.project = Path.cwd()
        for name in ("Cargo.toml", "Cargo.lock"):
            path = self.project / name
            require(path.is_file() and not path.is_symlink(), "run from a locked Cargo project root")
        self.root, self.pin = placement(self.project, args.native)
        self.delta = args.mode == "compressed-final"
        self.target = self.root / "target" if self.delta else args.native
        self.build = self.root / "intermediates"
        self.public = self.target / "debug" / args.bin
        self.wrapper = BENCH / ("deltalink" if self.delta else "hotlink")
        configs = settings(self.project)
        versions = toolchain(args.cargo)
        rustc = str(args.cargo.with_name("rustc"))
        require(os.environ.get("RUSTC", rustc) == rustc, "unexpected inherited rustc")
        self.env = dict(os.environ, CARGO_TARGET_DIR=str(self.target), CARGO_BUILD_BUILD_DIR=str(self.build),
                        RUSTC=rustc, RUSTC_WRAPPER="", RUSTC_WORKSPACE_WRAPPER=str(self.wrapper / "wrapper.sh"))
        lib = args.cargo.parent.parent / "lib"
        if (lib / "libLLVM.dylib").is_file():
            self.env.update(DYLD_FALLBACK_LIBRARY_PATH=str(lib), SMARTDISK_TOOL_LIB=str(lib))
        files = {self.wrapper / "wrapper.py", self.wrapper / "wrapper.sh", BENCH / "hotlink/wrapper.py"}
        if self.delta:
            helper = patch_path(args.patch)
            files.add(helper)
            self.env.update(SMARTDISK_DELTA_BIN=args.bin, SMARTDISK_DELTA_SCRATCH=str(args.native),
                            SMARTDISK_DELTA_PATCH=str(helper))
        else:
            self.env["SMARTDISK_HOTLINK_BIN"] = args.bin
        self.identity = dict(schema=1, mode=args.mode, binary=args.bin, package=args.package,
                             workspace=str(self.project), workspace_inode=self.project.stat().st_ino,
                             root=str(self.root), native=str(args.native), cargo=str(args.cargo),
                             versions=versions, config=configs,
                             helpers={str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in files})

    def roots(self):
        mounted = os.fstat(self.pin)
        require(os.path.samestat(mounted, self.root.parent.stat()), "volume changed during build")
        native = self.root.parent.parent.stat().st_dev
        if self.delta:
            require(not any(self.args.native.iterdir()), "unexpected native scratch contents")
        return [private(self.root, mounted.st_dev), private(self.build, mounted.st_dev),
                private(self.target, mounted.st_dev if self.delta else native), private(self.args.native, native)]

    def control(self, action):
        return sp.check_output([sys.executable, "-I", "-B", self.wrapper / "wrapper.py", action,
                                self.target, self.build, self.args.bin], env=self.env)

    def artifact(self, raw):
        output = self.output()
        require(raw["verified"] is True and type(raw["generation"]) is int and raw["generation"] > 0
                and re.fullmatch("[a-f0-9]{64}", raw["sha256"]) and type(raw["same_inode"]) is bool
                and raw["binary_bytes"] == output[1],
                "incomplete wrapper verification")
        return dict(generation=raw["generation"], digest=raw["sha256"], output=output)

    def output(self):
        directory(self.public.parent)
        stamp = regular(self.public, allow_links=True)
        st = self.public.stat()
        require(st.st_dev == self.target.stat().st_dev and st.st_size > 0 and os.access(self.public, os.X_OK)
                and not st.st_mode & 0o7000, "invalid Cargo executable")
        return stamp + [st.st_ctime_ns, st.st_mode, st.st_nlink, st.st_gid]

    def execute(self, lock, last):
        args = self.args
        command = [args.cargo, "build", "--offline", "--locked", "--bin", args.bin,
                   "--jobs", str(args.jobs), "--message-format=json"]
        if args.package:
            command.extend(["--package", args.package])
        start = time.perf_counter()
        proc = sp.run(command, stdout=sp.PIPE, env=self.env, pass_fds=(self.pin, lock.fileno()))
        elapsed = time.perf_counter() - start
        fresh = []
        for line in proc.stdout.splitlines():
            event = json.loads(line)
            if event["reason"] == "compiler-message":
                sys.stderr.write(event["message"].get("rendered") or event["message"]["message"] + "\n")
            if event["reason"] == "compiler-artifact" and event["target"]["name"] == args.bin \
                    and "bin" in event["target"]["kind"]:
                require(event["executable"] == str(self.public), "Cargo changed the output location")
                fresh.append(event["fresh"])
        if proc.returncode and last is None:
            raise ValueError("initial build failed, keep this session and initialize a fresh one")
        start = time.perf_counter()
        raw = json.loads(self.control("--verify-cargo" if self.delta and not proc.returncode else "--verify"))
        verify_seconds = time.perf_counter() - start
        current = self.artifact(raw)
        if proc.returncode or fresh == [True]:
            # Cargo sometimes re-publishes a new public APFS clone on a fresh
            # build in either placement. Both wrappers compare its contents
            # to their private executable. Require the previous generation,
            # digest and metadata as well. Pin the new inode for the next run.
            if (last and not proc.returncode and not raw["same_inode"]
                    and current["output"][0] != last["output"][0]):
                output = list(last["output"])
                output[0], output[3] = current["output"][0], current["output"][3]
                last = dict(last, output=output)
            require(current == last, "previous executable changed on failure or reuse")
        else:
            require(fresh == [False] and current["generation"] == (last["generation"] + 1 if last else 1),
                    "missing or unexpected link generation")
        report = dict(verified=True, executable=str(self.public), same_inode=raw["same_inode"],
                      generation=current["generation"], binary_bytes=raw["binary_bytes"], mode=args.mode,
                      cargo_seconds=elapsed, verify_seconds=verify_seconds,
                      reused=bool(proc.returncode or fresh == [True]))
        if "delta" in raw and not report["reused"]:
            report.update(changed_bytes=raw["delta"]["changed_bytes"],
                          patch_seconds=raw["delta"]["patch_ns"] / 1e9,
                          native_peak_bytes=raw["delta"]["native_peak_bytes"])
        return current, proc.returncode, report

    def run(self):
        create = self.args.action == "init"
        if create:
            require(not os.path.lexists(self.args.native), "choose a new native directory")
            self.root.mkdir(mode=0o700)
        private(self.root, os.fstat(self.pin).st_dev)
        path = self.root / "session.json"
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags | (os.O_CREAT | os.O_EXCL if create else 0), 0o600), "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def write(receipt):
                require(regular(path)[0] == os.fstat(lock.fileno()).st_ino, "session record replaced")
                lock.seek(0)
                lock.truncate()
                json.dump(receipt, lock)
                lock.flush()
                os.fsync(lock.fileno())

            if create:
                if not self.delta:
                    self.target.mkdir(mode=0o700)
                    self.build.mkdir(mode=0o700)
                self.control("--init")
                write(dict(identity=self.identity, roots=self.roots(), last=None))
                return 0, dict(initialized=True, mode=self.args.mode, executable=str(self.public))

            regular(path)
            state = json.load(lock)
            require(state.get("identity") == self.identity and state["roots"] == self.roots(),
                    "wrong or interrupted session, use a new native directory")
            if state["last"] is None:
                require(not os.path.lexists(self.public.parent) and not os.path.lexists(self.build / "debug"),
                        "unexpected outputs before the first build")
            else:
                require(self.output() == state["last"]["output"], "previous executable replaced")
                directory(self.build / "debug")
            # Refuse automatic reuse after a crash or incomplete publication.
            write(dict(interrupted=True))
            current, status, report = self.execute(lock, state["last"])
            require(self.roots() == state["roots"], "changed output directories")
            write(dict(state, last=current))
            return status, report


def main(argv):
    start = time.perf_counter()
    args = parse(argv)
    require(sys.flags.isolated and sys.dont_write_bytecode, "invoke python3 -I -B")
    os.umask(0o077)
    status, result = Launch(args).run()
    print(json.dumps(dict(result, status=status, launcher_seconds=time.perf_counter() - start), sort_keys=True))
    return status if status >= 0 else 128 - status


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (ValueError, KeyError, OSError, RuntimeError, TypeError, VerificationError, sp.SubprocessError) as exc:
        print("cargo-edits:", exc, file=sys.stderr)
        sys.exit(2)
