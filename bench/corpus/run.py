#!/usr/bin/env python3
"""Measure whole-file copies on a fresh SmartDisk volume. Keep source details local."""

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from time import perf_counter

sys.dont_write_bytecode = True
from records import CHUNK, Corpus, InvalidCorpus, elapsed, require, select

# Share the existing macOS mount-table and safe scratch cleanup checks.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "data"))
from test_mounted import Tool, check_offline, check_online, remove_verified_scratch, sharing
sys.path.append(str(Path(__file__).resolve().parents[1] / "real"))
from apfs_usage import Allocation

GIB = 1024 ** 3
CODECS = ("lz4", "lzbitmap", "lzfse", "lzmesh", "lzraven", "raw")
BLOCK_KIB = (4, 8, 16, 32, 64, 128)


class Volume:
    def __init__(self, root, args):
        self.tool = Tool(args.tool, root)
        self.store = root / "store"
        self.mount = self.store / "Volume"
        self.args = args
        self.mounted = False
        self.config = None
        self.action = "initialization"

    def call(self, action, other=None):
        self.action = action
        if other is not None:
            require(action == "verify" and not self.mounted, "handoff requires an ejected volume")
            check_offline(self.store)
            self.tool = Tool(other, self.store.parent)
        options = []
        if action == "create":
            options = [self.args.profile, str(self.args.capacity)]
            if self.args.codec:
                options.extend(["--codec", self.args.codec])
            if self.args.block_kib:
                options.extend(["--block-kib", str(self.args.block_kib)])
        start = perf_counter()
        data = self.tool.invoke(action, self.store, *options)
        duration = perf_counter() - start
        mounted = action in ("mount", "checkpoint")
        require(Path(data["path"]) == self.store and Path(data["mountpoint"]) == self.mount,
                "unexpected store or mount point")
        require(data["id"] == self.args.profile and data["capacity_bytes"] == self.args.capacity * GIB,
                "unexpected profile or capacity")
        require(data["mounted"] is mounted and not data["cleanup_pending"] and not data["verification_required"],
                "unexpected volume state")
        require(type(data["physical_bytes"]) is int and data["physical_bytes"] > 0, "invalid backing byte count")
        used = data.get("used_bytes")
        require(used is None or (type(used) is int and 0 <= used <= data["capacity_bytes"]),
                "invalid volume usage")
        config = {key: data[key] for key in ("id", "codec", "block_bytes", "capacity_bytes", "shared_blocks")}
        require(config["codec"] in CODECS and type(config["shared_blocks"]) is bool
                and config["block_bytes"] in (k * 1024 for k in BLOCK_KIB), "invalid compression settings")
        for key in ("engine", "engine_build"):
            if key in data:
                require(re.fullmatch(r"[a-zA-Z0-9_.+-]{1,128}", data[key]), "invalid engine identifier")
                config[key] = data[key]
        if action == "create":
            require(not self.args.codec or config["codec"] == self.args.codec, "incorrect codec")
            require(not self.args.block_kib or config["block_bytes"] == self.args.block_kib * 1024,
                    "incorrect block size")
            self.config = config
        elif other is not None:
            require({self.config.get("engine"), config.get("engine")} == {"rust", "blood"}
                    and self.config.get("engine_build") and config.get("engine_build")
                    and self.config["engine_build"] != config["engine_build"], "expected the other engine")
            self.config = dict(self.config, engine=config["engine"], engine_build=config["engine_build"])
        require(self.config == config, "settings changed during the run")
        if mounted:
            check_online(self.store)
            device = self.mount.stat().st_dev
            if action == "checkpoint":
                require(self.device == device, "volume device changed unexpectedly")
            self.device = device
        else:
            check_offline(self.store)
        self.mounted = mounted
        self.action = None
        measurement = dict(physical_bytes=data["physical_bytes"], used_bytes=used, seconds=duration)
        if action == "verify" and "sharing" in data:
            measurement["sharing"] = sharing(data)
        if data.get("metrics") is not None:
            metrics = data["metrics"]
            keys = ("user_cpu_us", "system_cpu_us", "peak_rss_bytes", "reads", "writes", "read_bytes",
                    "written_bytes", "syncs", "commits", "errors")
            require(all(type(metrics[key]) is int and metrics[key] >= 0 for key in keys), "invalid helper metrics")
            require(not metrics["errors"], "the volume reported I/O errors")
            measurement["metrics"] = {key: metrics[key] for key in keys}
        return measurement


def comparison(sample, corpus, native_bytes, live):
    physical = sample["physical_bytes"]
    logical = live * corpus.logical
    return dict(**sample, live_copies=live, files=live * len(corpus.items), logical_bytes=logical,
                logical_per_physical_byte=logical / physical,
                projected_native_allocated_bytes=live * native_bytes,
                projected_native_per_physical_byte=live * native_bytes / physical)


def check_sets(volume, corpus, active):
    start = perf_counter()
    expected = {f"set-{number}" for number in active}
    present = {name for name in os.listdir(volume.mount) if name.startswith("set-")}
    require(present == expected, "unexpected live copy sets")
    allocated = 0
    for number in active:
        allocated += corpus.verify(volume.mount, volume.device, number)["allocated_bytes"]
    total = corpus.logical * len(active)
    return dict(files=len(corpus.items) * len(active), logical_bytes=total, allocated_bytes=allocated,
                **elapsed(start, total))


def exercise(report, args, root, corpus, volume):
    report["stage"] = "native_reference"
    def check_space():
        require(shutil.disk_usage(root).free >= corpus.logical + args.reserve_gib * GIB,
                "not enough host space to start another copy")

    check_space()
    native_device = root.stat().st_dev
    native = corpus.write(root, native_device, 0)
    readback = corpus.verify(root, native_device, 0)
    native_bytes = readback["allocated_bytes"]
    report["native"] = dict(stream=native, byte_comparison=readback)
    corpus.remove(root, native_device, 0)
    report["stage"] = "creation"
    start = perf_counter()
    report["creation"] = volume.call("create")
    report["config"] = volume.config
    report["initial_mount"] = volume.call("mount")
    report["copies"] = []
    active = []
    for number in range(1, args.copies + 1):
        report["stage"] = "copy"
        check_space()
        print(f"Copying set {number}/{args.copies}", file=sys.stderr, flush=True)
        stream = corpus.write(volume.mount, volume.device, number)
        active.append(number)
        checkpoint = comparison(volume.call("checkpoint"), corpus, native_bytes, len(active))
        full = stream["seconds"] + checkpoint["seconds"]
        read = corpus.verify(volume.mount, volume.device, number)
        report["copies"].append(dict(
            number=number, stream=stream, checkpoint=checkpoint, readback=read,
            stream_vs_native_percent=100 * (stream["seconds"] / native["seconds"] - 1),
            stream_and_checkpoint_seconds=full, stream_and_checkpoint_mib_per_s=corpus.logical / CHUNK / full))

    report["stage"] = "first_eject_and_remount"
    report["first_eject"] = comparison(volume.call("eject"), corpus, native_bytes, len(active))
    report["first_verify"] = volume.call("verify", other=args.reopen_with)
    report["reader"] = volume.config
    report["first_remount"] = volume.call("mount")
    report["remount_readback"] = check_sets(volume, corpus, active)
    report["after_readback"] = volume.call("checkpoint")
    report["through_remount"] = elapsed(start, corpus.logical * len(active))

    if args.churn:
        report["stage"] = "replacement"
        print("Replacing selected files in the last set", file=sys.stderr, flush=True)
        churn = report["churn"] = {}
        begin = perf_counter()
        change = corpus.replace_subset(volume.mount, volume.device, active[-1])
        churn["replacement"] = dict(**change, seconds=perf_counter() - begin)
        churn["after_replace"] = comparison(volume.call("checkpoint"), corpus, native_bytes, len(active))
        churn["replacement_readback"] = check_sets(volume, corpus, active)
        report["stage"] = "deletion"
        begin = perf_counter()
        corpus.remove(volume.mount, volume.device, active.pop(0))
        churn["deletion"] = dict(files=len(corpus.items), logical_bytes=corpus.logical, seconds=perf_counter() - begin)
        churn["after_delete"] = comparison(volume.call("checkpoint"), corpus, native_bytes, len(active))
        churn["deletion_readback"] = check_sets(volume, corpus, active)
        report["stage"] = "compaction"
        churn["eject"] = volume.call("eject")
        churn["before_compact"] = comparison(volume.call("verify"), corpus, native_bytes, len(active))
        churn["after_compact"] = comparison(volume.call("compact"), corpus, native_bytes, len(active))
        churn["reclaimed_bytes"] = churn["before_compact"]["physical_bytes"] - churn["after_compact"]["physical_bytes"]
        churn["compact_verify"] = volume.call("verify")
        churn["remount"] = volume.call("mount")
        churn["remount_readback"] = check_sets(volume, corpus, active)

    report["stage"] = "final_eject_and_verify"
    report["last_eject"] = volume.call("eject")
    report["final"] = comparison(volume.call("verify"), corpus, native_bytes, len(active))
    report["through_final_verify"] = elapsed(start, corpus.logical * args.copies)


def run(args):
    result = dict(schema=1, verified=False, stage="source_selection", copies_requested=args.copies,
                  limit_mib=args.limit_mib, churn_requested=args.churn)
    start = perf_counter()
    root = volume = None
    try:
        require(not args.source.is_symlink(), "cannot select a symbolic link as the root")
        source = args.source.resolve(strict=True)
        scratch = args.scratch.resolve(strict=True)
        # samefile also handles alternate spellings on case-insensitive APFS.
        require(not any(source.samefile(directory) for directory in (scratch, *scratch.parents)),
                "scratch cannot be inside the source tree")
        items, result["source"] = select(source, args.limit_mib * CHUNK if args.limit_mib else None)
        original = Allocation()
        for item in items:
            original.visit(item.path, item.path.lstat())
        result["original_allocation"] = original.fields()
        require(original.inodes == result["source"]["allocated_bytes"], "source allocation changed")
        corpus = Corpus(items)
        require(corpus.logical * args.copies < args.capacity * GIB, "choose a larger logical volume")
        result["stage"] = "scratch_creation"
        root = Path(tempfile.mkdtemp(prefix="smartdisk-corpus-", dir=scratch))
        identity = root.lstat()
        print(f"Private scratch {root}", file=sys.stderr, flush=True)
        volume = Volume(root, args)
        exercise(result, args, root, corpus, volume)
        result["stage"] = "cleanup"
        remove_verified_scratch(root, (identity.st_dev, identity.st_ino))
        result.pop("stage")
        result["verified"] = True
    except (Exception, KeyboardInterrupt) as exc:
        result["error"] = str(exc) if isinstance(exc, InvalidCorpus) else type(exc).__name__
        if isinstance(exc, OSError):
            result["errno"] = exc.errno
        if volume and volume.action:
            result["action"] = volume.action
            print(f"Volume helper {volume.action} failed ({exc})", file=sys.stderr, flush=True)
        if root:
            # No dying process may erase an active mount or recursively delete a failed run.
            if volume and volume.mounted:
                try:
                    volume.call("eject")
                except Exception:
                    pass
            print(f"Retained failed fixture at {root}", file=sys.stderr, flush=True)
        print(f"Failed during {result['stage']} ({type(exc).__name__})", file=sys.stderr, flush=True)
    result["total_seconds"] = perf_counter() - start
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", type=Path, required=True)
    parser.add_argument("--reopen-with", type=Path, help="verify, remount and read with the other engine")
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--copies", type=int, default=2)
    parser.add_argument("--profile", choices=("builds", "development", "databases"), default="builds")
    parser.add_argument("--capacity", type=int, required=True, help="logical capacity in GiB")
    parser.add_argument("--reserve-gib", type=int, default=2, help="host space to leave free before each copy")
    parser.add_argument("--codec", choices=CODECS)
    parser.add_argument("--block-kib", type=int, choices=BLOCK_KIB)
    parser.add_argument("--limit-mib", type=int, help="maximum logical MiB in one source sample")
    parser.add_argument("--churn", action="store_true", help="replace files, remove a duplicate and compact")
    args = parser.parse_args()
    args.tool = args.tool.resolve()
    if sys.platform != "darwin" or not args.tool.is_file() or not os.access(args.tool, os.X_OK):
        parser.error("requires macOS and a built smartdisk-volume tool")
    if args.reopen_with is not None:
        args.reopen_with = args.reopen_with.resolve()
        if (not args.reopen_with.is_file() or not os.access(args.reopen_with, os.X_OK)
                or args.tool.samefile(args.reopen_with)):
            parser.error("reopen-with needs a different executable helper")
    if args.reserve_gib < 0:
        parser.error("reserve-gib must be nonnegative")
    if not args.source.is_dir() or not args.scratch.is_dir():
        parser.error("source and scratch must be existing directories")
    if args.copies < (2 if args.churn else 1) or args.capacity not in range(1, 4097):
        parser.error("use a positive copy count (two or more for churn) and 1–4096 GiB capacity")
    if args.limit_mib is not None and args.limit_mib <= 0:
        parser.error("limit-mib must be positive")
    result = run(args)
    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
