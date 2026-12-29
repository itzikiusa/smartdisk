#!/usr/bin/env python3
"""Exercise the Go extension with only the installed Go sources and a fresh private cache."""
import argparse
from contextlib import nullcontext
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
from run import GIB, Tool, environment, remove_verified_scratch, require, tree
from languages import Volume, execute

ORDERS = (("native", "rust", "blood"), ("blood", "native", "rust"), ("rust", "blood", "native"),
          ("blood", "rust", "native"), ("native", "blood", "rust"), ("rust", "native", "blood"))
PACKAGES = ("std", "cmd/go", "cmd/gofmt", "cmd/compile", "cmd/link")


def measure(args, root, side):
    env = environment(root, args.jobs)
    env.update(GOPATH=str(root / "home/go"), GOMODCACHE=str(root / "modules"), GOVCS="*:off")
    binary = root / "gofmt"
    helper = None if side == "native" else getattr(args, side)
    volume = Volume(Tool(helper, root), root / "store", "go", args.policy) if helper else None
    owner = volume.mount if helper else root
    cache = owner / "go-build"
    prefix = []
    if helper:
        require(volume.config["engine"] == side, "wrong engine")
        prefix = [helper, "run", volume.store, "--go-caches", "build", "--"]
        env["GOCACHE"] = str(root / "unused")
    else:
        env["GOCACHE"] = str(cache)

    def go(*options):
        return execute([*prefix, args.go, *options], root, env)

    def location():
        actual = json.loads(go("env", "-json", "GOCACHE", "GOMODCACHE")[0])
        require(actual == {"GOCACHE": str(cache), "GOMODCACHE": env["GOMODCACHE"]},
                "unexpected build or module cache")

    def compile_packages(fresh):
        _, trace, timing = go("build", "-x", "-p", str(args.jobs), *PACKAGES)
        compiles = len(re.findall(rb"/compile -o ", trace))
        require(compiles == 0 if fresh else compiles > 100, "unexpected compiler activity")
        return dict(**timing, compiles=compiles)

    def formatter():
        require(not os.path.lexists(binary), "executable destination occupied")
        _, trace, _ = go("build", "-x", "-p", str(args.jobs), "-o", binary, "cmd/gofmt")
        require(b"/compile -o " not in trace and binary.resolve(strict=True) == binary
                and binary.is_file() and binary.stat().st_dev == root.stat().st_dev, "formatter cache miss")
        if platform.machine() == "arm64":
            execute(["/usr/bin/codesign", "--verify", "--strict", binary], root, env)
        result = subprocess.run([binary], cwd=root, env=env, check=True,
                                input=b"package main\nfunc f( )int{return 42}", capture_output=True)
        require(result.stdout == b"package main\n\nfunc f() int { return 42 }\n", "incorrect gofmt output")
        binary.unlink()

    def snapshot():
        require(cache.is_dir() and cache.resolve(strict=True) == cache
                and cache.stat().st_dev == owner.stat().st_dev, "unexpected cache path")
        require(not os.path.lexists(root / "unused"), "cache escaped the volume")
        return tree(owner, True, ("go-build",))

    def session(label):
        return volume.attached(label) if volume else nullcontext()

    version = execute([args.go, "env", "GOVERSION"], root, env)[0].decode().strip()
    with session("build"):
        require(not os.path.lexists(cache), "expected an empty build cache")
        location()
        initial = volume.checkpoint() if volume else None
        cold = compile_packages(False)
        filled = volume.checkpoint() if volume else None
        warm = [compile_packages(True) for _ in range(3)]
        formatter()
        checkpoint = volume.checkpoint() if volume else None
        before = snapshot()
    with session("reuse"):
        after = snapshot()
        require(all(before[k] == after[k] for k in ("sha256", "files", "logical_bytes")),
                "cache changed across reopening")
        location()
        reopened = compile_packages(True)
        formatter()
        if volume:
            volume.checkpoint()

    return dict(verified=True, side=side, version=version, cold=cold, warm=warm, reopened=reopened,
                before=before, after=after, config=volume.config if volume else None, initial=initial,
                filled=filled, retained=checkpoint, verifications=volume.verifications if volume else [])


def run(args):
    trials = []
    for i, order in enumerate(ORDERS[:args.rounds], 1):
        cases = []
        for side in order:
            require(shutil.disk_usage(args.scratch).free >= 12 * GIB, "insufficient space")
            root = Path(tempfile.mkdtemp(dir=args.scratch, prefix="smartdisk-go-"))
            info = root.lstat()
            print(i, side, root, file=sys.stderr, flush=True)
            sample = measure(args, root, side)
            cases.append(sample)
            remove_verified_scratch(root, (info.st_dev, info.st_ino))
        trials.append(cases)
    return dict(schema=1, verified=True, os=platform.mac_ver()[0], machine=platform.machine(),
                jobs=args.jobs, packages=list(PACKAGES), trials=trials,
                policy=dict(codec=args.codec, block_bytes=args.block_kib * 1024, shared_blocks=args.dedup == "on"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for engine in ("rust", "blood"):
        parser.add_argument("--" + engine, type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--rounds", type=int, choices=(3, 6), default=3)
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=4)
    parser.add_argument("--codec", choices=("lz4", "lzbitmap", "lzfse", "lzmesh", "lzraven", "raw"),
                        default="lzbitmap")
    parser.add_argument("--block-kib", type=int, choices=(4, 8, 16, 32, 64, 128), default=64)
    parser.add_argument("--dedup", choices=("on", "off"), default="on")
    args = parser.parse_args()
    policy = (args.codec, args.block_kib, args.dedup == "on")
    # The default trial must exercise the shipping preset without overrides.
    args.policy = None if policy == ("lzbitmap", 64, True) else policy
    args.scratch = args.scratch.resolve(strict=True)
    args.rust, args.blood = args.rust.resolve(strict=True), args.blood.resolve(strict=True)
    args.go = shutil.which("go")
    require(args.go and os.path.isabs(args.go), "install the Go toolchain")
    print(json.dumps(run(args), allow_nan=False))


if __name__ == "__main__":
    main()
