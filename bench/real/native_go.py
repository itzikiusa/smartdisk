#!/usr/bin/env python3
"""Compare a fresh Go cache with an independently packed native APFS copy."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess as sp
import sys
import tempfile
import time
from typing import NamedTuple

sys.dont_write_bytecode = True
from go_cache import PACKAGES
from run import GIB, environment, remove_verified_scratch, require, tree


ORDERS = (("native", "packed"), ("packed", "native"))
EMPTY_HASH = hashlib.sha256(b"").hexdigest().encode()
INDEX = re.compile(rb"v1 ([0-9a-f]{64}) ([0-9a-f]{64}) ([ 0-9]{20}) ([ 0-9]{20})\n")


class Entry(NamedTuple):
    mode: int
    mtime: int
    digest: bytes
    compressed: bool
    index: tuple


def action_index(path, data):
    """Go's v1 -a files encode action ID, output ID, size and last write time."""
    match = INDEX.fullmatch(data)
    if not match:
        return ()
    action, output, length, stamp = match.groups()
    if (path.name != action.decode() + "-a" or path.parent.name != action[:2].decode()
            or not length.lstrip().isdigit() or not stamp.lstrip().isdigit()):
        return ()
    size, ns = int(length), int(stamp)
    if ns <= 0 or length != b"%20d" % size or stamp != b"%20d" % ns:
        return ()
    return action, output, size, ns


def snapshot(cache, device):
    """Hash names relative to this cache, so a fresh sibling has comparable paths."""
    start = time.perf_counter()
    require(cache.is_dir() and cache.resolve(strict=True) == cache, "unexpected Go cache location")
    manifest = hashlib.sha256()
    entries = {}
    compressed = logical = allocated = files = 0

    def visit(path):
        nonlocal compressed, logical, allocated, files
        info = path.lstat()
        require(info.st_dev == device, "unexpected device inside the Go cache")
        directory = stat.S_ISDIR(info.st_mode)
        require(directory or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1),
                "unexpected linked or special file inside the Go cache")
        relative = path.relative_to(cache)
        manifest.update(os.fsencode(relative) + b"\0" + str(info.st_mode).encode() + b"\0")
        flagged = not directory and bool(getattr(info, "st_flags", 0) & 32)
        digest, index = b"", ()
        if directory:
            for child in sorted(path.iterdir()):
                visit(child)
        else:
            files += 1
            if flagged:
                compressed += 1
                logical += info.st_size
                allocated += info.st_blocks * 512
            hasher = hashlib.sha256()
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as source:
                require(os.path.samestat(info, os.fstat(source.fileno())), "cache file changed during read")
                if info.st_size == 175 and path.name.endswith("-a"):
                    data = source.read()
                    index = action_index(relative, data)
                    hasher.update(data)
                else:
                    while chunk := source.read(1024 ** 2):
                        hasher.update(chunk)
                require(source.tell() == info.st_size, "incomplete cache read")
            digest = hasher.digest()
            manifest.update(digest)
        entries[relative] = Entry(info.st_mode, info.st_mtime_ns, digest, flagged, index)

    visit(cache)
    result = tree(cache, False, (".",))
    require(result["files"] == files and result["apfs_unique_bytes"] > 0, "empty or changing cache")
    result.update(sha256=manifest.hexdigest(), seconds=time.perf_counter() - start,
                  compressed_files=compressed, compressed_logical_bytes=logical,
                  compressed_allocated_bytes=allocated)
    return result, entries


def compare(old, new, *, copying=False):
    """Preserve all payloads. A successful link can timestamp an empty trace record.

    cmd/go/internal/work/buildid.go records link-stdout against the main
    package's action ID. cmd/go/internal/cache/hash.go defines this subkey.
    Permit new entries only for such traces of existing actions.
    """
    require(old.keys() <= new.keys(), "Go cache lost entries")
    extra = new.keys() - old.keys()
    require(not copying or not extra, "extra entries in the packed copy")
    if extra:
        traces = {hashlib.sha256(b"subkey:" + bytes.fromhex(item.index[0].decode()) +
                                 b"link-stdout").hexdigest().encode()
                  for item in old.values() if item.index}
        for path in extra:
            index = new[path].index
            require(index and index[0] in traces and index[1:3] == (EMPTY_HASH, 0),
                    "unexpected addition to the warm Go cache")
    mtimes = flags = updates = 0
    for path, previous in old.items():
        current = new[path]
        require(current.mode == previous.mode, "Go cache permissions changed")
        mtimes += current.mtime != previous.mtime
        flags += current.compressed != previous.compressed
        if previous.digest != current.digest:
            a, b = previous.index, current.index
            require(not copying and a and b and a[:3] == b[:3] and b[3] > a[3],
                    "cached file contents changed")
            updates += 1
    return dict(verified=True, mtime_changes=mtimes, compressed_flag_changes=flags,
                index_timestamp_updates=updates, added_trace_indexes=len(extra))


def compilation_trace(trace, cold):
    require(re.search(rb"(?m)^WORK=\S", trace), "missing Go -x trace")
    compiles = len(re.findall(rb"""/compile["']?[ \t]+-o[ \t]""", trace))
    require(compiles > 100 if cold else compiles == 0, "unexpected Go compiler activity")
    return compiles


def timed_build(args, root, env, targets, *, cold=False):
    # wait4 reports this child invocation. RUSAGE_CHILDREN's peak would include
    # earlier cold builds and obscure the memory cost of later warm commands.
    cmd = [args.go, "build", "-x", "-p", str(args.jobs), *targets]
    start = time.perf_counter()
    with sp.Popen(cmd, cwd=root, env=env, stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.PIPE) as process:
        trace = process.stderr.read()
        pid, status, usage = os.wait4(process.pid, 0)
        elapsed = time.perf_counter() - start
        process.returncode = os.waitstatus_to_exitcode(status)
    if process.returncode:
        print(trace[-2048:].decode(errors="replace"), file=sys.stderr)
    require(pid == process.pid and process.returncode == 0 and usage.ru_maxrss > 0, "Go build failed")
    return dict(wall_ms=elapsed * 1000, user_ms=usage.ru_utime * 1000, system_ms=usage.ru_stime * 1000,
                child_peak_rss_bytes=usage.ru_maxrss, compiles=compilation_trace(trace, cold))


def location(args, root, env, cache):
    actual = sp.check_output([args.go, "env", "-json", "GOCACHE", "GOMODCACHE"], cwd=root, env=env,
                             stdin=sp.DEVNULL)
    require(json.loads(actual) == dict(GOCACHE=str(cache), GOMODCACHE=str(root / "modules")),
            "unexpected build or module cache")


def probe(args, root, env, version, number):
    # Keep both pairs of executable outputs outside the measured cache.
    directory = root / f"probe-{number}"
    directory.mkdir()
    sample = {}
    for name in ("go", "gofmt"):
        binary = directory / name
        sample[name] = timed_build(args, root, env, ["-o", binary, "cmd/" + name])
        require(binary.resolve(strict=True) == binary and binary.is_file()
                and binary.stat().st_dev == root.stat().st_dev, "missing executable")
        if platform.machine() == "arm64":
            sp.run(["/usr/bin/codesign", "--verify", "--strict", binary], cwd=root, env=env,
                   stdin=sp.DEVNULL, capture_output=True, check=True)
        if name == "go":
            result = sp.check_output([binary, "version"], cwd=root, env=env, stdin=sp.DEVNULL)
            require(result.split()[:3] == [b"go", b"version", version.encode()], "incorrect Go executable")
        else:
            result = sp.check_output([binary], cwd=root, env=env, input=b"package main\nfunc f( )int{return 42}")
            require(result == b"package main\n\nfunc f() int { return 42 }\n", "incorrect gofmt output")
    return dict(verified=True, **sample)


def verify_pack(metrics, source, before):
    require(metrics["verified"] is True and metrics["source_bytes"] == source["apfs_unique_bytes"]
            and metrics["packed_bytes"] == before["apfs_unique_bytes"]
            and all(metrics[k] == before[k] for k in ("logical_bytes", "compressed_files", "compressed_logical_bytes"))
            and metrics["compressed_files"] > 0, "packed allocation or compressed file counts differ")


def measure(args, root, side):
    require(side in ORDERS[0], "unknown cache placement")
    device = root.stat().st_dev
    cache = root / "go-build"
    env = environment(root, args.jobs)
    env.update(GOPATH=str(root / "home/go"), GOMODCACHE=str(root / "modules"), GOVCS="*:off",
               GOCACHE=str(cache))
    version = sp.check_output([args.go, "env", "GOVERSION"], cwd=root, env=env, stdin=sp.DEVNULL).decode().strip()
    require(re.fullmatch(r"go[0-9]+\.[0-9]+(?:\.[0-9]+)?", version), "unexpected Go version")
    require(not os.path.lexists(cache), "expected a fresh Go cache")
    location(args, root, env, cache)
    cold = timed_build(args, root, env, PACKAGES, cold=True)
    source, initial = snapshot(cache, device)
    require(source["files"] > 100 and source["compressed_files"] == 0, "unexpected initial cache")
    metrics = None
    if side == "packed":
        from native_pack import pack
        destination = root / "go-cache"
        require(not os.path.lexists(destination), "packed cache already exists")
        metrics = pack(cache, destination)
        cache = destination
        env["GOCACHE"] = str(cache)
    before, active = snapshot(cache, device)
    changes = dict(copy=compare(initial, active, copying=True))
    require(all(source[k] == before[k] for k in ("files", "logical_bytes", "sha256")), "copy differs")
    if metrics is not None:
        verify_pack(metrics, source, before)
    location(args, root, env, cache)
    warm = [timed_build(args, root, env, PACKAGES) for _ in range(3)]
    probes = [probe(args, root, env, version, 1)]
    after, checked = snapshot(cache, device)
    changes["warm"] = compare(active, checked)
    # Repeat after the full readback. There is no remount or OS cache eviction.
    location(args, root, env, cache)
    reopened = timed_build(args, root, env, PACKAGES)
    probes.append(probe(args, root, env, version, 2))
    final, repeated = snapshot(cache, device)
    changes["reopened"] = compare(checked, repeated)
    require(all((row["compressed_files"] > 0) == (side == "packed") for row in (before, after, final)),
            "cache compression state changed unexpectedly")
    return dict(verified=True, side=side, version=version, cold=cold, warm=warm, reopened=reopened,
                source=source, before=before, after=after, final=final, pack=metrics, probes=probes,
                changes=changes, copy_equal=True)


def run(args):
    trials = []
    for i in range(args.rounds):
        cases = []
        for side in ORDERS[i % 2]:
            require(shutil.disk_usage(args.scratch).free >= 12 * GIB, "insufficient space")
            root = Path(tempfile.mkdtemp(dir=args.scratch, prefix="smartdisk-native-go-"))
            info = root.lstat()
            print(i + 1, side, root, file=sys.stderr, flush=True)
            try:
                cases.append(measure(args, root, side))
                remove_verified_scratch(root, (info.st_dev, info.st_ino))
            except BaseException:
                print("Retained failed trial", root, file=sys.stderr)
                raise
        trials.append(cases)
    require(len({c["version"] for t in trials for c in t}) == 1, "Go toolchain changed")
    return dict(schema=1, verified=True, os=platform.mac_ver()[0], machine=platform.machine(),
                jobs=args.jobs, packages=list(PACKAGES), trials=trials)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=4)
    parser.add_argument("--rounds", type=int, choices=(2, 4, 6), default=2)
    args = parser.parse_args()
    args.scratch = args.scratch.resolve(strict=True)
    args.go = shutil.which("go")
    require(sys.platform == "darwin" and args.scratch.is_dir(), "requires a local macOS scratch directory")
    require(args.go and os.path.isabs(args.go), "install the Go toolchain")
    os.umask(0o077)
    print(json.dumps(run(args), allow_nan=False))


if __name__ == "__main__":
    main()
