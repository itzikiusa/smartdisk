#!/usr/bin/env python3
"""Seed a new local Cargo cache using APFS compression. No existing build directory is accepted."""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess as sp
import sys
import tempfile
import time

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import native_pack as apfs
from native_pack import require


def preflight(cargo, package, binary, parent, project):
    require(sys.platform == "darwin", "requires local APFS on macOS")
    require(all(re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]{0,127}", name) for name in (package, binary)),
            "use a simple package and binary name")
    require(parent.is_absolute() and parent.resolve(strict=True) == parent
            and parent != project and project not in parent.parents, "use an absolute parent outside the project")
    owner = parent.lstat()
    require(stat.S_ISDIR(owner.st_mode) and owner.st_uid == os.geteuid() and not owner.st_mode & 0o022,
            "choose a private parent on your local APFS drive")
    for name in ("Cargo.toml", "Cargo.lock"):
        require(stat.S_ISREG((project / name).lstat().st_mode), "use a locked project or workspace root")
    require(cargo.is_absolute() and cargo.name == "cargo" and cargo.parent.name == "bin",
            "supply the direct installed Cargo executable")
    for program in (cargo, cargo.with_name("rustc")):
        require(program.resolve(strict=True) == program and stat.S_ISREG(program.lstat().st_mode),
                "use installed cargo and rustc from one toolchain")
        version = sp.check_output([program, "--version"], text=True).split()
        require(version[:2] == [program.name, "1.100.0"], "use Cargo and rustc 1.100.0")
    for key in ("CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR", "CARGO_BUILD_TARGET_DIR", "CARGO_BUILD_TARGET",
                "CARGO_BUILD_ARTIFACT_DIR", "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER",
                "CARGO_BUILD_RUSTC_WRAPPER", "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER"):
        require(not os.environ.get(key), "unset " + key + " before preparing a new cache")
    return owner


def fingerprint(binary):
    item = binary.lstat()
    require(stat.S_ISREG(item.st_mode) and item.st_size and os.access(binary, os.X_OK),
            "missing public executable")
    if os.uname().machine == "arm64":
        sp.run(["/usr/bin/codesign", "--verify", "--strict", binary], check=True)
    h = hashlib.sha256()
    with apfs.opened(binary, expected=item) as fd:
        while data := os.read(fd, apfs.CHUNK):
            h.update(data)
    return h.digest()


def compile_once(command, project, env, root, binary, *, reuse):
    """Check Cargo's artifact paths and freshness. Never launch the built application."""
    raw = sp.run([*command, "--message-format=json-render-diagnostics"], cwd=project, env=env,
                 stdout=sp.PIPE, check=True).stdout
    outputs = Counter()
    complete = []
    selected = []
    for line in raw.splitlines():
        event = json.loads(line)
        if event["reason"] == "build-finished":
            complete.append(event["success"])
        if event["reason"] != "compiler-artifact":
            continue
        require(type(event["fresh"]) is bool and (not reuse or event["fresh"]), "Cargo rebuilt a cached unit")
        target = event["target"]
        paths = tuple(sorted(event["filenames"]))
        for name in paths:
            file = Path(name)
            require(root in file.parents and file.resolve(strict=True) == file and file.is_file(),
                    "Cargo reported output outside the private build directories")
        if target["name"] == binary.name and "bin" in target["kind"]:
            require(event["executable"] == str(binary) and str(binary) in paths, "unexpected target location")
            selected.append(event["fresh"])
        outputs[(event["package_id"], target["name"], tuple(target["kind"]), paths)] += 1
    require(complete == [True] and selected == [reuse], "missing or unexpected binary build")
    return outputs, fingerprint(binary)


def generated_size(target, intermediate):
    usage = apfs.Allocation()
    for folder in (target, intermediate):
        entries, _ = apfs.inventory(folder)
        aliases = apfs.hard_links(entries)
        for name, info in entries.items():
            if stat.S_ISREG(info.st_mode) and name not in aliases:
                usage.visit(folder / name, info)
    return usage.fields()["apfs_unique_bytes"]


def retire_generated(backup, original):
    """Retire only the exact entries generated earlier in this call, in the private staging tree."""
    now, _ = apfs.inventory(backup)
    require(now.keys() == original.keys() and os.path.samestat(now[Path(".")], original[Path(".")])
            and all(apfs.stamp(now[name]) == apfs.stamp(item) for name, item in original.items()
                    if name != Path(".")), "the temporary build changed, leaving both trees")
    # Delete by the recorded list. Never descend into unrecorded directories.
    # Removing one hard link changes ctime, so recheck inode identity here.
    for name in reversed(now):
        path = backup / name
        with apfs.opened(path.parent, directory=True) as fd:
            item = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            require(os.path.samestat(item, now[name]), "the temporary entry changed")
            if stat.S_ISDIR(item.st_mode):
                os.rmdir(path.name, dir_fd=fd)
            else:
                os.unlink(path.name, dir_fd=fd)


def seed(args):
    project = Path.cwd().resolve(strict=True)
    package, name = args.package, args.bin if args.bin is not None else args.package
    parent = args.parent
    owner = preflight(args.cargo, package, name, parent, project)
    root = Path(tempfile.mkdtemp(prefix="SmartDisk-cargo-", dir=parent))
    print("New private cache", root, file=sys.stderr, flush=True)
    initial = root.lstat()
    require(os.path.samestat(owner, parent.lstat()) and initial.st_dev == owner.st_dev and
            not initial.st_mode & 0o077, "private cache parent changed")
    target, intermediate, staged = (root / key for key in ("target", "intermediates", "staging"))
    binary = target / "debug" / name
    settings = dict(CARGO_TARGET_DIR=str(target), CARGO_BUILD_BUILD_DIR=str(intermediate),
                    CARGO_INCREMENTAL="1", RUSTC=str(args.cargo.with_name("rustc")))
    library = args.cargo.parent.parent / "lib"
    if (library / "libLLVM.dylib").is_file():
        settings["DYLD_FALLBACK_LIBRARY_PATH"] = str(library)
    env = dict(os.environ, **settings)
    command = [str(args.cargo), "build", "--offline", "--locked",
               "--package", package, "--bin", name, "--jobs", str(args.jobs)]
    with apfs.opened(root, directory=True) as fd:
        def check(*folders):
            require(os.path.samestat(root.lstat(), initial) and os.path.samestat(os.fstat(fd), initial)
                    and set(os.listdir(fd)) == {p.name for p in folders}, "unexpected cache contents")
            for folder in folders:
                info = folder.lstat()
                require(info.st_dev == initial.st_dev and stat.S_ISDIR(info.st_mode) and
                        info.st_uid == os.geteuid() and not info.st_mode & 0o022, "unsafe cache path")

        check()
        result = compile_once(command, project, env, root, binary, reuse=False)
        check(target, intermediate)
        generated, _ = apfs.inventory(intermediate)
        before = generated_size(target, intermediate)
        print("Compressing and verifying the new build", file=sys.stderr, flush=True)
        start = time.monotonic()
        packed = apfs.pack(intermediate, staged)
        require(packed["verified"] and packed["compressed_files"] > 0, "no usable APFS compression")
        ready = staged.lstat()
        check(target, intermediate, staged)
        require(os.path.samestat(intermediate.lstat(), generated[Path(".")]), "original build changed")
        # Only the two generated children of our new, pinned private root.
        apfs.checked(apfs._rename(fd, b"intermediates", fd, b"staging", 2))  # RENAME_SWAP
        os.fsync(fd)
        check(target, intermediate, staged)
        require(os.path.samestat(intermediate.lstat(), ready) and
                os.path.samestat(staged.lstat(), generated[Path(".")]), "unexpected directory exchange")
        require(compile_once(command, project, env, root, binary, reuse=True) == result,
                "different artifacts or executable after compression")
        check(target, intermediate, staged)
        after = generated_size(target, intermediate)
        require(0 < after < before and os.path.samestat(intermediate.lstat(), ready),
                "no verified reduction in combined allocation")
        retire_generated(staged, generated)
        os.fsync(fd)
        check(target, intermediate)
    return dict(verified=True, cache=str(root), settings=settings, command=command, fresh=sum(result[0].values()),
                pack=packed, original_bytes=before, active_bytes=after, seconds_after_build=time.monotonic() - start)


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog="Use a trusted project with dependencies already "
                                     "available offline. Cargo runs build scripts. Later writes can use ordinary storage.")
    parser.add_argument("--cargo", type=Path, required=True)
    parser.add_argument("--package", required=True)
    parser.add_argument("--bin")
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=4)
    parser.add_argument("--parent", type=Path, default=Path.home() / "Library/Caches")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        result = seed(args)
    except (ValueError, OSError, RuntimeError, KeyError, sp.CalledProcessError) as exc:
        print(f"Cache setup failed. {exc}\nKeep any new private folder for inspection. "
              "Continue using your previous build settings.", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, sort_keys=True, allow_nan=False))
        return 0
    before, after = result["original_bytes"], result["active_bytes"]
    print(f'Cargo reused {result["fresh"]:,} artifacts. The executable matched byte for byte.')
    print(f"Combined allocation {before:,} → {after:,} bytes ({before/after:.2f}×). "
          "Your previous caches remain separate. New files can use ordinary storage.")
    print("Run this command again from the same project root to use your new cache.")
    print(shlex.join(["/usr/bin/env", *(f"{key}={value}" for key, value in result["settings"].items()),
                      *result["command"]]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
