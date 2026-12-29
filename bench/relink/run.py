#!/usr/bin/env python3
"""Isolate large sequential rewrites and publication. The artifact is never executed."""
import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import re
import resource
import shutil
import stat
import sys
import tempfile
from time import perf_counter_ns

sys.dont_write_bytecode = True
BENCH = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(BENCH / "corpus"), str(BENCH / "data")]
from records import CHUNK, InvalidCorpus, Item, dataless, new_file, open_directory, require, signature
from test_mounted import Tool, check_offline, check_online, mount_table, remove_verified_scratch, sharing

GIB = 1024 ** 3
CAPACITY = 12
OFFSET = 64
WIDTH = 8
COUNTERS = ("reads", "writes", "read_bytes", "written_bytes", "syncs", "commits", "errors",
            "user_cpu_us", "system_cpu_us")
GAUGES = ("peak_rss_bytes", "heap_bytes_in_use", "heap_bytes_allocated", "heap_blocks_in_use")
REUSE = ("reuse_checks", "reused_blocks")
TIMINGS = ("read_ns", "write_ns", "commit_ns", "save_ns", "fetch_ns", "write_fetch_ns",
           "encode_ns", "checkpoint_ns", "write_commit_ns")


def counters(raw):
    keys = COUNTERS + tuple(k for k in GAUGES if k in raw)
    if any(k in raw for k in TIMINGS):
        keys += TIMINGS
    if any(k in raw for k in REUSE):
        keys += REUSE
    require(all(type(raw.get(k)) is int and raw[k] >= 0 for k in keys), "invalid helper counters")
    require(raw.get("peak_rss_bytes", 0) > 0 and raw["errors"] == 0, "helper failure")
    return {k: raw[k] for k in keys}


def metrics(before, after):
    require(before.keys() == after.keys(), "helper counters changed")
    delta = {k: after[k] if k in GAUGES else after[k] - before[k] for k in before}
    require(min(delta.values()) >= 0, "helper counters regressed")
    require(delta.get("reused_blocks", 0) <= delta.get("reuse_checks", 0), "impossible reuse count")
    delta["cpu_ms"] = (delta["system_cpu_us"] + delta["user_cpu_us"]) / 1000
    if "read_ns" not in delta:
        return delta, None
    # The engine timer encloses the callbacks. A commit triggered by the size
    # of a write is also part of write_ns. Count each wall interval once.
    parts = dict(codec_dispatch=delta["encode_ns"] - delta["save_ns"] - delta["write_fetch_ns"],
                 save=delta["save_ns"], write_fetch=delta["write_fetch_ns"],
                 write_other=delta["write_ns"] - delta["encode_ns"] - delta["write_commit_ns"],
                 read=delta["read_ns"], commit=delta["commit_ns"], checkpoint=delta["checkpoint_ns"])
    require(min(parts.values()) >= 0 and delta["write_commit_ns"] <= delta["commit_ns"]
            and 0 <= delta["fetch_ns"] - delta["write_fetch_ns"] <= delta["read_ns"],
            "inconsistent nested helper timings")
    parts["backend"] = sum(parts.values())
    return delta, parts


def cpu():
    return tuple(resource.getrusage(who) for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN))


def usage(before):
    result = {}
    for key, start, end in zip(("process", "children"), before, cpu()):
        result[key + "_user_ms"] = 1000 * (end.ru_utime - start.ru_utime)
        result[key + "_system_ms"] = 1000 * (end.ru_stime - start.ru_stime)
        require(min(result.values()) >= 0, "process CPU regressed")
    result["process_peak_rss_bytes"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return result


class Volume:
    """One purpose-built image. Never adopt or eject an existing store."""
    def __init__(self, root, args):
        self.store = root / "store"
        self.folder = self.store / "Volume"
        self.parent_id = root.lstat()
        self.store_id = None
        self.tool = Tool(args.tool, root)
        self.options = ["builds", str(CAPACITY), "--codec", args.codec, "--block-kib", str(args.block_kib)]
        # Earlier helpers use sharing by default and do not know this option.
        if args.dedup == "off":
            self.options.extend(["--dedup", "off"])
        self.config = dict(codec=args.codec, block_bytes=args.block_kib * 1024,
                           capacity_bytes=CAPACITY * GIB, shared_blocks=args.dedup == "on", id="builds")
        self.mounted = False

    def check_store(self):
        require(os.path.samestat(self.store.parent.lstat(), self.parent_id), "scratch directory changed")
        if self.store_id is None:
            require(not os.listdir(self.store.parent), "scratch directory is not empty")
        else:
            require(os.path.samestat(self.store.lstat(), self.store_id), "store directory changed")

    def call(self, action):
        self.check_store()
        if action == "verify":
            check_offline(self.store)
        start_cpu = cpu()
        start = perf_counter_ns()
        row = self.tool.invoke(action, self.store, *(self.options if action == "create" else []))
        duration_ms = (perf_counter_ns() - start) / 1e6
        cpu_used = usage(start_cpu)
        online = action in ("mount", "checkpoint")
        require(row["path"] == str(self.store) and row["mountpoint"] == str(self.folder) and
                row["mounted"] is online, "wrong volume or mount state")
        if action == "mount":
            self.mounted = True
        if action == "create":
            self.store_id = self.store.lstat()
            require(stat.S_ISDIR(self.store_id.st_mode) and self.store_id.st_dev == self.parent_id.st_dev,
                    "unexpected store directory")
            require(row["engine"] in ("blood", "rust") and re.fullmatch(r"[0-9a-f]{64}", row["engine_build"]),
                    "missing engine identity")
            self.config.update(engine=row["engine"], engine_build=row["engine_build"])
        self.check_store()
        require(all(row[k] == value and type(row[k]) is type(value) for k, value in self.config.items()),
                "different helper or storage settings")
        require(row["cleanup_pending"] is False and row["verification_required"] is False
                and not row.get("storage_error"), "unclean storage status")
        require(type(row["physical_bytes"]) is int and row["physical_bytes"] > 0, "invalid physical size")
        result = dict(physical_bytes=row["physical_bytes"], duration_ms=duration_ms, usage=cpu_used)
        if online:
            check_online(self.store)
            device = self.folder.stat().st_dev
            if action == "checkpoint":
                require(device == self.device, "mounted device changed")
            self.device = device
            require(type(row["used_bytes"]) is int and 0 <= row["used_bytes"] <= CAPACITY * GIB,
                    "invalid APFS size")
            result.update(used_bytes=row["used_bytes"], metrics=counters(row["metrics"]))
        else:
            check_offline(self.store)
            self.mounted = False
            if action == "verify" and "sharing" in row:
                result["sharing"] = sharing(row)
        return result


class Input:
    """One read-only descriptor for the entire run, including both readbacks."""
    def __init__(self, path):
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) and not dataless(info), "select a downloaded regular file")
        require(OFFSET + WIDTH <= info.st_size <= CAPACITY * GIB // 3, "file must be 72 bytes to 4 GiB")
        self.item = Item(path, signature(info), info.st_blocks * 512)
        self.size = info.st_size

    def check(self):
        for info in (os.fstat(self.file.fileno()), self.item.path.lstat()):
            require(signature(info) == self.item.identity and not dataless(info), "source changed")

    @contextmanager
    def opened(self):
        with self.item.open() as source:
            self.file = source
            self.original = os.pread(source.fileno(), WIDTH, OFFSET)
            require(len(self.original) == WIDTH, "incomplete source")
            yield
            self.check()

    def tag(self, generation):
        return bytes(b ^ generation for b in self.original)


def output(directory, name, device, size):
    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    require(stat.S_ISREG(info.st_mode) and info.st_dev == device and info.st_size == size
            and info.st_nlink == 1 and info.st_uid == os.geteuid() and not info.st_mode & 0o111,
            "unexpected output entry")
    return info


def publish(source, directory, device, generation, previous, buffer):
    source.check()
    source.file.seek(0)
    tag = source.tag(generation)
    before = cpu()
    start = perf_counter_ns()
    with new_file(directory, "new") as writer:
        created = os.fstat(writer.fileno())
        require(created.st_dev == device, "staging on wrong device")
        count = 0
        while count < source.size:
            n = source.file.readinto(buffer)
            require(0 < n <= source.size - count, "input length changed")
            require(writer.write(buffer[:n]) == n, "short write")
            count += n
        writer.seek(OFFSET)
        require(writer.write(tag) == WIDTH, "short marker write")
        writer.flush()
        streamed = perf_counter_ns()
        os.fsync(writer.fileno())
        synced = perf_counter_ns()
    source.check()
    staged = output(directory, "new", device, source.size)
    require(staged.st_ino == created.st_ino, "staged file replaced")
    if previous is None:
        require(os.listdir(directory) == ["new"], "unexpected entry before first rename")
    else:
        require(signature(output(directory, "artifact", device, source.size)) == previous, "previous file changed")
    os.replace("new", "artifact", src_dir_fd=directory, dst_dir_fd=directory)
    end = perf_counter_ns()
    result = dict(generation=generation, write_ms=(streamed - start) / 1e6, fsync_ms=(synced - streamed) / 1e6,
                  replace_ms=(end - synced) / 1e6, wall_ms=(end - start) / 1e6, **usage(before))
    info = output(directory, "artifact", device, source.size)
    require(info.st_ino == created.st_ino, "published file replaced")
    result["allocated_bytes"] = info.st_blocks * 512
    return result, signature(info)


def verify(source, directory, device, generation, inode, expected_sha256=None):
    source.check()
    digest = sha256() if expected_sha256 is not None else None
    require(os.listdir(directory) == ["artifact"], "wrong file list after publication")
    item = output(directory, "artifact", device, source.size)
    require(item.st_ino == inode, "unexpected output identity")
    source.file.seek(0)
    fd = os.open("artifact", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    with os.fdopen(fd, "rb") as reader:
        require(signature(os.fstat(fd)) == signature(item), "output changed before readback")
        count = 0
        while count < source.size:
            expected = source.file.read(CHUNK)
            require(0 < len(expected) <= source.size - count, "source changed during readback")
            if digest:
                digest.update(expected)
            if count == 0:
                marker = bytes(b ^ generation for b in expected[OFFSET:OFFSET + WIDTH])
                expected = expected[:OFFSET] + marker + expected[OFFSET + WIDTH:]
            require(reader.read(len(expected)) == expected, "output bytes changed")
            count += len(expected)
        require(not reader.read(1) and signature(os.fstat(fd)) == signature(item), "output changed during readback")
    source.check()
    require(signature(output(directory, "artifact", device, source.size)) == signature(item),
            "output changed after readback")
    if digest:
        require(digest.hexdigest() == expected_sha256, "input digest does not match")
    return dict(verified=True, compared_bytes=count)


@contextmanager
def destination(root, volume, inode=None):
    """Pin both directories until all artifact descriptors have been closed."""
    try:
        if volume:
            volume.call("mount")
            parent, device = volume.folder, volume.device
        else:
            parent, device = root, root.stat().st_dev
        with open_directory(parent, device) as outer:
            if inode is None:
                os.mkdir("result", 0o700, dir_fd=outer)
            with open_directory("result", device, dir_fd=outer) as folder:
                current = os.fstat(folder)
                require(inode is None or current.st_ino == inode, "result folder changed")
                yield folder, device, current.st_ino
                closed = os.stat("result", dir_fd=outer, follow_symlinks=False)
                require(os.path.samestat(closed, current), "result folder replaced")
    finally:
        if volume and volume.mounted:
            volume.call("eject")


def exercise(report, root, volume, source):
    if volume:
        report["stage"] = "create"
        volume.call("create")
        report.update(config=volume.config, engine=volume.config["engine"])

    report["stage"] = "prepare"
    buffer = memoryview(bytearray(CHUNK))
    with destination(root, volume) as (folder, device, inode):
        baseline = volume.call("checkpoint") if volume else dict(physical_bytes=0)
        report["initial_physical_bytes"] = baseline["physical_bytes"]
        report["timing_counters"] = "read_ns" in baseline["metrics"] if volume else None
        previous = None
        for generation in range(report["edits"] + 1):
            report["stage"] = "publish"
            # Preserve free space on the host and allow for the full replacement
            # on APFS while the previous generation still occupies the volume.
            require(shutil.disk_usage(root).free >= source.size + 4 * GIB, "insufficient host space")
            if volume:
                require(shutil.disk_usage(folder).free >= source.size + GIB, "insufficient volume space")
            row, previous = publish(source, folder, device, generation, previous, buffer)
            report["samples"].append(row)
            report["stage"] = "checkpoint"
            current = volume.call("checkpoint") if volume else dict(physical_bytes=row["allocated_bytes"])
            delta, parts = metrics(baseline["metrics"], current["metrics"]) if volume else (None, None)
            row.update(checkpoint_ms=current.get("duration_ms"), checkpoint_usage=current.get("usage"),
                       physical_bytes=current["physical_bytes"], used_bytes=current.get("used_bytes"),
                       growth_bytes=current["physical_bytes"] - baseline["physical_bytes"],
                       metrics=delta, breakdown_ns=parts)
            baseline = current
        report["stage"] = "readback"
        report["readback"] = verify(source, folder, device, report["edits"], previous[1], report.get("source_sha256"))

    if volume:
        report["stage"] = "first_verify"
        report["first_verify"] = volume.call("verify")
        report["stage"] = "remount_readback"
        with destination(root, volume, inode) as (folder, device, _):
            report["remount_readback"] = verify(source, folder, device, report["edits"], previous[1],
                                                report.get("source_sha256"))
        report["stage"] = "final_verify"
        report["final_verify"] = volume.call("verify")


def run(args):
    report = dict(schema=1, verified=False, stage="preflight", edits=args.edits, samples=[],
                  config=None, engine=None if args.tool else "native", buffer_bytes=CHUNK,
                  first_verify=None, remount_readback=None, final_verify=None)
    root = None
    try:
        require(1 <= args.edits <= 255, "edits must be between 1 and 255")
        if getattr(args, "expect_sha256", None) is not None:
            require(re.fullmatch("[a-f0-9]{64}", args.expect_sha256), "expected a lowercase SHA-256 digest")
            report["source_sha256"] = args.expect_sha256
        scratch = args.scratch.resolve(strict=True)
        require(scratch.is_dir(), "select an existing scratch directory")
        table = mount_table()
        require(next(table.get(str(p)) for p in (scratch, *scratch.parents) if str(p) in table) == "apfs",
                "scratch must be on APFS")
        source = Input(args.file.absolute())
        if args.tool:
            require(args.tool.is_file() and os.access(args.tool, os.X_OK) and not args.tool.samefile(args.file),
                    "select a separate executable volume helper")
        report.update(logical_bytes=source.size, macos=platform.mac_ver()[0], architecture=platform.machine())
        with source.opened():
            require(shutil.disk_usage(scratch).free >= source.size + 4 * GIB, "insufficient host space")
            report["stage"] = "scratch_creation"
            root = Path(tempfile.mkdtemp(prefix="smartdisk-relink-", dir=scratch))
            identity = root.lstat()
            require(stat.S_ISDIR(identity.st_mode) and identity.st_dev == scratch.stat().st_dev
                    and identity.st_uid == os.geteuid() and not identity.st_mode & 0o077,
                    "unexpected scratch directory")
            print(f"Private scratch {root}", file=sys.stderr, flush=True)
            volume = Volume(root, args) if args.tool else None
            exercise(report, root, volume, source)
        report["stage"] = "cleanup"
        require(os.listdir(root) == (["store"] if volume else ["result"]), "unexpected scratch entry")
        if volume:
            volume.check_store()
        remove_verified_scratch(root, (identity.st_dev, identity.st_ino))
        del report["stage"]
        report["verified"] = True
    except (Exception, KeyboardInterrupt) as exc:
        report["error"] = str(exc) if isinstance(exc, InvalidCorpus) else type(exc).__name__
        if isinstance(exc, OSError):
            report["errno"] = exc.errno
        print(f"Failed during {report['stage']} ({exc})", file=sys.stderr, flush=True)
        if root:
            print(f"Retained failed fixture at {root}", file=sys.stderr, flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, required=True, help="existing local APFS scratch directory")
    parser.add_argument("--file", type=Path, required=True, help="read-only input, no symbolic links")
    parser.add_argument("--tool", type=Path, help="trusted SmartDisk volume helper, omit for native APFS")
    parser.add_argument("--codec", choices=("lz4", "lzbitmap", "lzfse", "lzmesh", "lzraven", "raw"),
                        default="lzbitmap")
    parser.add_argument("--block-kib", type=int, choices=(4, 8, 16, 32, 64, 128), default=64)
    parser.add_argument("--dedup", choices=("on", "off"), default="on")
    parser.add_argument("--edits", type=int, default=5)
    parser.add_argument("--expect-sha256", help="check the input at each readback and include its digest in JSON")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("requires macOS")
    if args.tool:
        args.tool = args.tool.resolve()
    os.umask(0o077)
    report = run(args)
    print(json.dumps(report, sort_keys=True), flush=True)
    return 0 if report["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
