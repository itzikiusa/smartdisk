#!/usr/bin/env python3
"""Exercise both developer launch modes through the public helper and real Cargo."""
import argparse
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import time

BENCH = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BENCH / "data"), str(BENCH / "builds")]
from fixtures import environment
from test_mounted import Tool, remove_verified_scratch
from workloads import require
from package_mode import PackageProbe


def exercise(args, root):
    store = root / "storage"
    tool = Tool(args.tool, root)
    config = tool.check("create", store, "builds", False, "builds", "2")
    env = environment(root, 2)
    env["CARGO_HOME"] = str(root / "cargo")
    lib = args.cargo.parent.parent / "lib"
    if (lib / "libLLVM.dylib").is_file():
        env["DYLD_FALLBACK_LIBRARY_PATH"] = str(lib)
    cargo = sp.check_output([args.cargo, "--version"], text=True).strip()
    modes = ("compressed-final", "native-final")
    direct = active = None
    if cargo.split()[1] == "1.100.0":
        modes += ("units",)
        direct = PackageProbe(args, root, store, env)
        active = PackageProbe(args, root, store, env, active=True)
    records = {key: [] for key in modes}
    paths = {}

    def check_output(mode, expected):
        public = paths[mode]
        require(public.is_file() and not public.is_symlink()
                and (public.stat().st_dev == store.stat().st_dev) == (mode != "compressed-final"),
                "incorrect final placement")
        actual = sp.check_output([public], text=True, env=env)
        require(actual == expected + "\n", "stale Cargo executable")

    def command(mode, action, tag=None, expected=None, generation=None):
        project = root / ("crate " + mode)
        native = root / ("scratch " + mode)
        if action == "init":
            (project / "src").mkdir(parents=True)
            (project / "Cargo.toml").write_text('[package]\nname="demo-app"\nversion="0.0.1"\nedition="2021"\n')
            (project / "Cargo.lock").write_text('version = 4\n\n[[package]]\nname = "demo-app"\nversion = "0.0.1"\n')
        if tag:
            (project / "src/main.rs").write_text('compile_error!("invalid edit"); fn main() {}\n'
                    if tag == "error" else 'fn main() { println!("' + tag + '"); }\n')
        module = "cargo_units" if mode == "units" else "cargo_edits"
        command = [args.tool, "run", store, "--rust-caches", "build", "--", "/usr/bin/python3",
                   "-I", "-B", BENCH / module / "run.py", action, "--package", "demo-app", "--bin", "demo-app",
                   "--cargo", args.cargo, "--native", native, "--jobs", "2"]
        if mode != "units":
            command.extend(["--mode", mode])
        if mode == "compressed-final":
            command.extend(["--patch", args.patch])
        start = time.perf_counter()
        result = sp.run(command, cwd=project, env=env, capture_output=True)
        wall = time.perf_counter() - start
        if not result.stdout or result.returncode != (101 if tag == "error" else 0):
            raise RuntimeError(result.stderr.decode(errors="replace")[-3000:])
        record = json.loads(result.stdout)
        public = (native / "target/debug/demo-app" if mode == "units" and action == "init"
                  else Path(record.pop("executable")))
        require(record["status"] == result.returncode and record.get("mode", "units") == mode, "incorrect launcher result")
        if action == "init":
            require(record["initialized"] and not public.exists(), "existing public executable")
            paths[mode] = public
            return
        require(public == paths[mode], "unexpected public path")
        if mode == "units":
            record.pop("unit")
            require(record["fresh"] is (None if tag == "error" else tag is None), "incorrect package freshness")
            if tag != "error":
                verify = list(command)
                verify[verify.index("build", verify.index("--") + 1)] = "verify"
                checked = json.loads(sp.check_output(verify, cwd=project, env=env))
                require(checked["verified"] and checked["executable"] == str(public), "package verification failed")
                record["external_check_s"] = checked["verify_seconds"]
        else:
            require(record["verified"] and record["generation"] == generation and record["reused"] == (tag in (None, "error")),
                    "incorrect launcher generation")
        if tag == "error":
            require(b"invalid edit" in result.stderr, "unexpected compiler error")
        check_output(mode, expected)
        if mode == "compressed-final":
            require(not any(native.iterdir()), "temporary native link retained")
        records[mode].append(dict(record, wall_seconds=wall))

    def checkpoint(action):
        data = tool.check(action, store, "builds", action in ("mount", "checkpoint"))
        require(not data.get("storage_error") and not data["cleanup_pending"]
                and not data["verification_required"], "unhealthy storage")
        return data

    for first in (True, False):
        try:
            checkpoint("mount")
            for mode in modes:
                if first:
                    command(mode, "init")
                    steps = [("first", "first", 1), (None, "first", 1), ("second", "second", 2),
                             ("error", "second", 2), ("fixed", "fixed", 3), (None, "fixed", 3)]
                else:
                    check_output(mode, "fixed")
                    steps = [(None, "fixed", 3), ("fourth", "fourth", 4), (None, "fourth", 4)]
                for step in steps:
                    command(mode, "build", *step)
            if direct:
                direct.exercise(first)
                active.exercise(first)
            checkpoint("checkpoint")
        finally:
            checkpoint("eject")
        checkpoint("verify")
    return dict(verified=True, engine=config["engine"], engine_build=config["engine_build"],
                cargo=cargo, records=records, direct=direct.result() if direct else None,
                active=active.result() if active else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("tool", "cargo", "patch", "scratch"):
        parser.add_argument("--" + flag, type=lambda p: Path(p).resolve(strict=True), required=True)
    args = parser.parse_args()
    os.umask(0o077)
    root = Path(tempfile.mkdtemp(prefix="smartdisk-launch-", dir=args.scratch))
    info = root.stat()
    try:
        result = exercise(args, root)
        remove_verified_scratch(root, (info.st_dev, info.st_ino))
        print(json.dumps(result, sort_keys=True))
    except BaseException:
        print("Retained failed Cargo launcher trial", root, file=sys.stderr)
        raise


if __name__ == "__main__":
    main()
