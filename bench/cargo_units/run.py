#!/usr/bin/env python3
"""Keep one Cargo 1.100.0 package on native APFS while building on SmartDisk."""
import argparse
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess as sp
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cargo_edits.run import VerificationError, directory, placement, private, regular, require, settings, toolchain


def parse(argv):
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("action", choices=("init", "build", "verify"))
    p.add_argument("--native", type=Path, required=True, help="new private native directory on init")
    p.add_argument("--cargo", type=Path, required=True, help="installed toolchain's absolute bin/cargo")
    p.add_argument("--package", required=True)
    p.add_argument("--bin", required=True)
    p.add_argument("--jobs", type=int, choices=range(1, 9), default=4)
    args = p.parse_args(argv)
    if not all(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9-]*", s) for s in (args.package, args.bin)):
        p.error("use simple package and binary names")
    return args


def events(data, binary, public, success):
    finished, selected = [], []
    fresh = rebuilt = 0
    for line in data.splitlines():
        event = json.loads(line)
        if event["reason"] == "compiler-message":
            message = event["message"]
            sys.stderr.write(message.get("rendered") or message["message"] + "\n")
        if event["reason"] == "build-finished":
            finished.append(event["success"])
        if event["reason"] != "compiler-artifact":
            continue
        require(type(event["fresh"]) is bool, "missing Cargo freshness")
        if event["fresh"]:
            fresh += 1
        else:
            rebuilt += 1
        if event["target"]["name"] == binary and "bin" in event["target"]["kind"]:
            require(event["executable"] == str(public), "unexpected Cargo executable")
            selected.append(event["fresh"])
    require(finished == [success] and len(selected) == int(success), "unexpected build or artifact count")
    return dict(fresh=selected[0] if success else None, fresh_artifacts=fresh, rebuilt_artifacts=rebuilt)


def full_clone(unit, public):
    """APFS clone IDs identify shared data forks. Missing attributes require a byte comparison."""
    if sys.platform != "darwin":
        return False
    from real.apfs_usage import data_fork
    try:
        fork = data_fork(unit, unit.stat())
        return all(fork) and fork == data_fork(public, public.stat())
    except (OSError, ValueError):
        return False


class Session:
    def __init__(self, args):
        self.args = args
        self.project = Path.cwd()
        for name in ("Cargo.toml", "Cargo.lock"):
            manifest = self.project / name
            require(manifest.is_file() and not manifest.is_symlink(), "run from a locked Cargo workspace")
        self.native = args.native
        base, self.pin = placement(self.project, self.native)
        self.root = base.with_name(".smartdisk-units-" + sha256(os.fsencode(base)).hexdigest()[:32])
        self.build = self.root / "intermediates"
        self.unit_root = self.build / "debug/build"
        self.link = self.unit_root / args.package
        self.package = self.native / "package"
        self.target = self.native / "target"
        self.public = self.target / "debug" / args.bin
        self.host = self.root.parent.parent.stat().st_dev
        self.volume = os.fstat(self.pin).st_dev
        self.token = self.root / "id"
        self.marker = self.native / "session.json"
        self.rustc = args.cargo.with_name("rustc")
        require(os.environ.get("RUSTC", str(self.rustc)) == str(self.rustc), "unexpected rustc")
        self.config = settings(self.project)

    def initialize(self):
        require(not os.path.lexists(self.native) and not os.path.lexists(self.root), "new roots required")
        versions = toolchain(self.args.cargo)
        require(all(v[0].split()[1] == "1.100.0" for v in versions.values()), "requires Cargo and rustc 1.100.0")
        for path in (self.native, self.package, self.target, self.public.parent, self.root,
                     self.build, self.build / "debug", self.unit_root):
            path.mkdir(mode=0o700)
        with self.token.open("xb") as stream:
            stream.write(os.urandom(32))
        self.link.symlink_to(self.package, target_is_directory=True)

    def identity(self):
        require(os.path.samestat(os.fstat(self.pin), self.root.parent.stat()), "mounted volume changed")
        native = [private(p, self.host) for p in (self.native, self.package, self.target, self.public.parent)]
        mounted = [private(p, self.volume) for p in (self.root, self.build, self.build / "debug", self.unit_root)]
        link = self.link.lstat()
        require(stat.S_ISLNK(link.st_mode) and link.st_nlink == 1 and link.st_uid == os.geteuid()
                and link.st_dev == self.volume and os.readlink(self.link) == str(self.package)
                and self.link.samefile(self.package), "unexpected package symlink")
        with os.scandir(self.unit_root) as packages:
            require(all(item.name == self.link.name or not item.is_symlink() for item in packages),
                    "unexpected sibling package symlink")
        require(regular(self.token)[1] == 32, "invalid session id")
        tools = []
        for path in (self.args.cargo, self.rustc):
            st = path.lstat()
            require(path.resolve(strict=True) == path and stat.S_ISREG(st.st_mode) and os.access(path, os.X_OK),
                    "changed toolchain")
            tools.append([str(path), st.st_dev, st.st_ino, st.st_size, st.st_ctime_ns])
        return dict(schema=1, project=str(self.project), project_inode=self.project.stat().st_ino,
                    root=str(self.root), native=str(self.native), roots=[native, mounted], host=self.host,
                    package=self.args.package, binary=self.args.bin, tools=tools, config=self.config,
                    link=[link.st_ino, link.st_ctime_ns], token=self.token.read_bytes().hex())

    def outputs(self, missing=None):
        """Locate the exact package unit. Reject stale alternatives, symlinks and cross-device redirects."""
        matches, dirs = [], {}
        for unit in self.package.iterdir():
            require(re.fullmatch(r"[0-9a-f]{16}", unit.name), "unsupported package unit name")
            dirs[unit.name] = [directory(unit)]
            require(unit.stat().st_dev == self.host, "unexpected unit filesystem")
            out = unit / "out"
            if not os.path.lexists(out):
                continue
            dirs[unit.name].append(directory(out))
            require(out.stat().st_dev == self.host, "unexpected unit filesystem")
            binary = out / self.args.bin.replace("-", "_")
            if os.path.lexists(binary):
                matches.append(binary)
        require(len(matches) == 1 or (not matches and missing and not os.path.lexists(missing)),
                "expected one native package executable")

        def stamp(path):
            info = regular(path, allow_links=True)
            st = path.stat()
            require(st.st_dev == self.host and st.st_size > 0 and not st.st_mode & 0o7000
                    and os.access(path, os.X_OK), "invalid native executable")
            return info + [st.st_ctime_ns, st.st_mode, st.st_gid, st.st_nlink]

        first = stamp(matches[0]) if matches else None
        second = stamp(self.public)
        same = first is not None and first[0] == second[0]
        require(second[-1] == (2 if same else 1) and
                (first is None or first[1] == second[1] and first[-1] == second[-1]),
                "unexpected executable size or links")
        return dict(unit=str(matches[0]) if matches else missing, dirs=dirs, first=first, second=second,
                    same_inode=same, binary_bytes=second[1])

    def compare(self, last, digest=None):
        with Path(last["unit"]).open("rb") as source, self.public.open("rb") as copy:
            while data := source.read(1024 * 1024):
                require(last["same_inode"] or copy.read(len(data)) == data, "public executable differs")
                if digest is not None:
                    digest.update(data)
            require(last["same_inode"] or not copy.read(1), "extra public bytes")

    def reuse(self, last, current):
        if current == last:
            return "identity"
        # Cargo may replace the public APFS clone even when the unit is fresh.
        require(last and last["first"] and not current["same_inode"]
                and last["second"][0] != current["second"][0], "unexpected fresh publication")
        prior = list(last["second"])
        prior[0], prior[3] = current["second"][0], current["second"][3]
        require(current == dict(last, second=prior), "changed executable on reuse")
        shared = full_clone(Path(current["unit"]), self.public)
        if not shared:
            self.compare(current)
        require(current == self.outputs(), "changed during clone check")
        return "apfs-clone" if shared else "bytes"

    def verify(self, last):
        start = time.perf_counter()
        digest = sha256()
        self.compare(last, digest)
        require(last == self.outputs(), "changed during verification")
        return dict(verified=True, sha256=digest.hexdigest(), verify_seconds=time.perf_counter() - start)

    def compile(self, lock):
        args = self.args
        env = dict(os.environ, CARGO_TARGET_DIR=str(self.target), CARGO_BUILD_BUILD_DIR=str(self.build),
                   RUSTC=str(self.rustc))
        lib = args.cargo.parent.parent / "lib"
        if (lib / "libLLVM.dylib").is_file():
            env["DYLD_FALLBACK_LIBRARY_PATH"] = str(lib)
        command = [args.cargo, "build", "--offline", "--locked", "--package", args.package, "--bin", args.bin,
                   "--jobs", str(args.jobs), "--message-format=json"]
        start = time.perf_counter()
        proc = sp.run(command, env=env, stdout=sp.PIPE, pass_fds=(self.pin, lock.fileno()))
        elapsed = time.perf_counter() - start
        counts = events(proc.stdout, args.bin, self.public, proc.returncode == 0)
        return proc.returncode, dict(counts, cargo_seconds=elapsed)

    def run(self):
        create = self.args.action == "init"
        if create:
            self.initialize()
        identity = self.identity()
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_CREAT | os.O_EXCL if create else 0)
        with os.fdopen(os.open(self.marker, flags, 0o600), "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def save(state):
                require(regular(self.marker)[0] == os.fstat(lock.fileno()).st_ino, "session file replaced")
                lock.seek(0)
                lock.truncate()
                json.dump(state, lock)
                lock.flush()
                os.fsync(lock.fileno())

            if create:
                save(dict(identity=identity, last=None))
                return 0, dict(initialized=True, package_dir=str(self.package), build_dir=str(self.build))
            regular(self.marker)
            state = json.load(lock)
            require(state.get("identity") == identity, "changed or interrupted session")
            last = state["last"]
            if last:
                missing = last["unit"] if last["first"] is None else None
                require(self.outputs(missing) == last, "previous executable changed")
            else:
                require(not any(self.package.iterdir()) and not any(self.public.parent.iterdir()),
                        "unmanaged native outputs")
            if self.args.action == "verify":
                require(last and last["first"], "build the executable before verifying")
                status, report = 0, self.verify(last)
                require(self.identity() == identity, "session changed during verification")
            else:
                save(dict(interrupted=True))
                status, report = self.compile(lock)
                require(self.identity() == identity, "changed during compilation")
                require(not status or last, "initial build failed, choose new roots")
                current = self.outputs(last["unit"] if status else None)
                if last:
                    require(current["unit"] == last["unit"] and current["dirs"] == last["dirs"],
                            "Cargo unit directory changed")
                if status:
                    # A failed compile may remove only the unit binary. Its old path must stay
                    # absent and the previous public file unchanged until a successful rebuild.
                    require(current == last or current == dict(last, first=None), "changed output on failure")
                elif report["fresh"]:
                    report["reuse_check"] = self.reuse(last, current)
                report["unit_missing"] = current["first"] is None
                last = current
                save(dict(identity=identity, last=current))
                report["verified"] = False  # Byte verification is an explicit separate operation.
            return status, dict(report, executable=str(self.public), unit=last["unit"],
                                same_inode=last["same_inode"], binary_bytes=last["binary_bytes"])


def main(argv):
    start = time.perf_counter()
    args = parse(argv)
    require(sys.flags.isolated and sys.dont_write_bytecode, "invoke python3 -I -B")
    os.umask(0o077)
    status, report = Session(args).run()
    print(json.dumps(dict(report, action=args.action, status=status, launcher_seconds=time.perf_counter() - start),
                     sort_keys=True))
    return status if status >= 0 else 128 - status


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError, RuntimeError, VerificationError, TypeError, KeyError, sp.SubprocessError) as exc:
        print("cargo-units:", exc, file=sys.stderr)
        sys.exit(2)
