#!/usr/bin/env python3
"""Measure the complete backing cost of generated media on both block engines."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sys
import tempfile

sys.dont_write_bytecode = True
from synthetic import CASES, encoder_listing, generate

HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HERE / "corpus"), str(HERE / "integrity")]
from records import Corpus, InvalidCorpus, require, select
from files import EXTENSIONS, Tool, remove_verified_scratch, require_local_apfs
del sys.path[:2]


def validate(status, engine, builds, geometry):
    require(status["engine"] == engine, "Unexpected block engine")
    build = status["engine_build"]
    require(re.fullmatch("[a-f0-9]{64}", build), "Invalid engine archive checksum")
    require(builds.setdefault(engine, build) == build, "Engine archive changed during comparison")
    require(len(set(builds.values())) == len(builds), "Engine archives must differ")
    require(status["verification_required"] is False and status["cleanup_pending"] is False
            and not status.get("storage_error"), "Unclean volume state")
    if status["mounted"]:
        require(status["metrics"]["errors"] == 0, "Storage error reported during transfer")
    current = {k: status[k] for k in ("id", "block_bytes", "shared_blocks", "codec", "capacity_bytes")}
    require(current["shared_blocks"] is (status["id"] == "builds"), "Wrong block sharing policy")
    if not geometry:
        geometry.update(current)
    require(geometry == current, "Cannot compare different storage layouts")


def backing(status, native):
    physical = status["physical_bytes"]
    allocated = native["allocated_bytes"]
    require(type(physical) is int and physical > 0 and allocated > 0, "Invalid backing allocation")
    return {
        "physical_bytes": physical,
        "used_bytes": status.get("used_bytes"),
        "metrics": status.get("metrics"),
        "logical_per_physical_byte": native["logical_bytes"] / physical,
        "native_per_physical_byte": allocated / physical,
        "saved_bytes": allocated - physical,
        "saved_percent": 100 * (1 - physical / allocated),
    }


def native_copy(parent, source):
    items, selected = select(source)
    require(sum(selected["skipped"].values()) == 0, "Incomplete fixture selection")
    sample = Corpus(items)
    device = parent.stat().st_dev
    stream = sample.write(parent, device, 0)
    native = sample.verify(parent, device, 0)
    manifest = [[item.path.name, item.length, sample.reference[i].hex()] for i, item in enumerate(items)]
    native["stream"] = stream
    native["manifest_sha256"] = hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode()).hexdigest()
    return sample, native


def trial(args, engine, parent, sample, native, builds, geometry):
    tool = Tool(getattr(args, engine), parent)
    store = parent / engine
    mount = store / "Volume"
    live = False

    def call(action, *extra):
        nonlocal live
        online = action in ("mount", "checkpoint")
        if action == "mount":
            live = True  # An incomplete attach may need cleanup.
        state = tool.check(action, store, args.profile, online, *extra)
        live = online
        validate(state, engine, builds, geometry)
        return state

    try:
        call("create", args.profile, "2")
        call("mount")
        empty = call("checkpoint")
        device = mount.stat().st_dev
        require(device != parent.stat().st_dev, "Candidate and reference are the same device")
        result = {"empty_physical_bytes": empty["physical_bytes"]}
        result["stream"] = sample.write(mount, device, 1)
        result["checkpoint"] = backing(call("checkpoint"), native)
        result["readback"] = sample.verify(mount, device, 1)
        call("eject")
        result["offline_verify"] = backing(call("verify"), native)
        call("mount")
        result["remount_readback"] = sample.verify(mount, mount.stat().st_dev, 1)
        call("eject")
        result["final_verify"] = backing(call("verify"), native)
        result["verified"] = True
        return result
    finally:
        if live:
            try:
                tool.invoke("eject", store)
            except Exception:
                print(f"Review {engine} mount state before cleanup", file=sys.stderr)


def run(args):
    report = dict(schema=1, synthetic=True, verified=False, quick=args.quick, seed=args.seed,
                  macos=platform.mac_ver()[0], engine_builds={}, geometry={}, workloads={})
    root = None
    try:
        require_local_apfs(args.scratch)
        version, encoder = encoder_listing(args.ffmpeg)
        report.update(ffmpeg=version, video_encoder=encoder)
        root = Path(tempfile.mkdtemp(dir=args.scratch, prefix="smartdisk-media-"))
        info = root.lstat()
        print(f"Generated media root {root}", file=sys.stderr, flush=True)
        for index, kind in enumerate(CASES):
            report["stage"] = kind + "/generate"
            parent = root / kind
            parent.mkdir(mode=0o700)
            source = parent / "generated"
            count, length = generate(source, args.ffmpeg, kind, args.quick, args.seed, encoder)
            sample, native = native_copy(parent, source)
            require((count, length) == (native["files"], native["logical_bytes"]), "Native copy incomplete")
            order = ("blood", "rust") if index % 2 == 0 else ("rust", "blood")
            results = report["workloads"][kind] = dict(native=native, order=order)
            for engine in order:
                report["stage"] = f"{kind}/{engine}"
                print(f"Testing {kind} with {engine}", file=sys.stderr, flush=True)
                results[engine] = trial(args, engine, parent, sample, native, report["engine_builds"],
                                        report["geometry"])
        report["stage"] = "cleanup"
        remove_verified_scratch(root, (info.st_dev, info.st_ino))
        report.pop("stage")
        report["verified"] = True
    except (Exception, KeyboardInterrupt) as exc:
        report["error"] = str(exc) if isinstance(exc, InvalidCorpus) else type(exc).__name__
        print(f"Failed media comparison. {exc}", file=sys.stderr)
        if root:
            print(f"Retained private fixture at {root}", file=sys.stderr)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blood", type=Path, required=True)
    parser.add_argument("--rust", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--profile", choices=EXTENSIONS, default="development")
    parser.add_argument("--seed", type=int, default=1729)
    parser.add_argument("--quick", action="store_true", help="Small fixtures, for correctness only")
    args = parser.parse_args()
    args.ffmpeg = shutil.which("ffmpeg")
    if sys.platform != "darwin" or not args.ffmpeg:
        parser.error("Requires macOS and FFmpeg on PATH")
    args.blood, args.rust = args.blood.resolve(), args.rust.resolve()
    if not all(p.is_file() and os.access(p, os.X_OK) for p in (args.blood, args.rust)):
        parser.error("Pass both executable volume helpers")
    args.scratch = args.scratch.resolve()
    if not args.scratch.is_dir() or args.blood.samefile(args.rust):
        parser.error("Choose an existing scratch parent and two distinct engine helpers")
    report = run(args)
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
