#!/usr/bin/env python3
"""Check whole-store allocation and mmap latency with a verified copied reader."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from relink import run as relink
from integrity.files import require_local_apfs
from records import CHUNK, InvalidCorpus, new_file, require, signature
from test_mounted import remove_verified_scratch


SAMPLES, STRIDE = 4096, 16384
STAGES = ("mapped", "random", "full", "repeat", "random_repeat", "closed")
SCAN_STAGES = ("mapped", "full", "closed")


def sample_reference(source):
    """Hash only source bytes, independently of the C reader and its mapping."""
    digest = hashlib.sha256()
    pages = set()
    state = 1729
    for _ in range(SAMPLES):
        state = (state * 1664525 + 1013904223) & 0xffffffff
        base = state % ((source.size + STRIDE - 1) // STRIDE) * STRIDE
        pages.add(base)
        offset = base + (state >> 16) % min(STRIDE, source.size - base)
        value = os.pread(source.file.fileno(), 1, offset)
        require(len(value) == 1, "short source sample")
        digest.update(value)
    source.check()
    return digest.hexdigest(), len(pages)


def copy_input(folder, name, source):
    digest = hashlib.sha256()
    source.check()
    source.file.seek(0)
    with new_file(folder, name) as out:
        for block in iter(lambda: source.file.read(CHUNK), b""):
            digest.update(block)
            require(out.write(block) == len(block), "short fixture write")
        out.flush()
        os.fchmod(out.fileno(), 0o500 if name == "reader" else 0o400)
        os.fsync(out.fileno())
        info = os.fstat(out.fileno())
        require(info.st_size == source.size, "incomplete fixture")
    source.check()
    return info.st_ino, digest.hexdigest()


def inspect_copy(folder, device, fixtures):
    require(sorted(os.listdir(folder)) == ["payload", "reader"], "unexpected fixture contents")
    allocated = 0
    for name, (source, inode, _) in fixtures.items():
        info = os.stat(name, dir_fd=folder, follow_symlinks=False)
        require(info.st_dev == device and info.st_ino == inode and stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1 and info.st_size == source.size
                and stat.S_IMODE(info.st_mode) == (0o500 if name == "reader" else 0o400),
                "unexpected fixture identity or permissions")
        allocated += info.st_blocks * 512
    return allocated


def compare(folder, name, fixture):
    """Ordinary byte-for-byte comparison outside measured intervals."""
    source, inode, expected = fixture
    source.check()
    source.file.seek(0)
    digest = hashlib.sha256()
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=folder)
    with os.fdopen(fd, "rb") as copy:
        info = os.fstat(fd)
        require(info.st_ino == inode and stat.S_ISREG(info.st_mode), "wrong file during verification")
        for block in iter(lambda: source.file.read(CHUNK), b""):
            require(copy.read(len(block)) == block, "copy differs from source")
            digest.update(block)
        require(not copy.read(1) and signature(os.fstat(fd)) == signature(info), "copy changed while reading")
    require(digest.hexdigest() == expected, "reference changed during trial")
    source.check()


def parse(line, stage, size, digest):
    require(line.endswith(b"\n"), "reader failed to complete a stage")
    fields = line.decode("ascii").split()
    require(len(fields) == 9 and fields[0] == stage, "reader protocol mismatch")
    length, ns, user, system, peak, p50, p95 = map(int, fields[1:-1])
    require(length == size and min(ns, user, system, p50, p95) >= 0 and peak > 0 and p95 >= p50,
            "invalid reader measurements")
    require(fields[-1] == digest, "mapped bytes differ from source")
    row = dict(wall_ns=ns, user_cpu_us=user, system_cpu_us=system, peak_rss_bytes=peak)
    if stage.startswith("random"):
        row.update(p50_ns=p50, p95_ns=p95)
    if stage in ("full", "repeat"):
        require(ns > 0, "invalid sequential measurement")
        row["mib_per_s"] = size / CHUNK * 1e9 / ns
    return row


def checkpoint(volume, allocated, previous=None, initial=None):
    if not volume:
        return dict(physical_bytes=allocated), None
    row = volume.call("checkpoint")
    current = row["metrics"]
    baseline = initial if initial is not None else current
    previous = previous if previous is not None else current
    helper = {key: current[key] for key in relink.GAUGES if key in current}
    helper["peak_rss_growth_bytes"] = current["peak_rss_bytes"] - baseline["peak_rss_bytes"]
    for key in relink.COUNTERS:
        helper[key] = current[key] - previous[key]
        require(helper[key] >= 0, "helper counters regressed")
    require(current["peak_rss_bytes"] >= previous["peak_rss_bytes"], "helper peak RSS regressed")
    return dict(physical_bytes=row["physical_bytes"], used_bytes=row["used_bytes"],
                checkpoint_ms=row["duration_ms"], helper=helper), current


def measure(report, root, volume, folder, device, fixtures, sampled, *, scan_only=False):
    path = (volume.folder if volume else root) / "result"
    require(os.path.samestat(path.lstat(), os.fstat(folder)), "execution directory replaced")
    allocated = inspect_copy(folder, device, fixtures)
    compare(folder, "reader", fixtures["reader"])  # Only this trusted, verified copy is executed.
    baseline, initial = checkpoint(volume, allocated)
    report["before_mapping"] = baseline
    previous = initial
    payload, _, full = fixtures["payload"]
    stages = SCAN_STAGES if scan_only else STAGES
    command = ["./reader", "--scan-only"] if scan_only else ["./reader"]
    with subprocess.Popen(command, cwd=path, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        for stage in stages:
            report["stage"] = stage
            digest = sampled if stage.startswith("random") else full if stage in ("full", "repeat") else "-"
            reading = parse(child.stdout.readline(512), stage, payload.size, digest)
            if stage == "closed":
                require(child.wait() == 0 and not child.stdout.read(1), "reader failed after close")
            allocated = inspect_copy(folder, device, fixtures)
            row, previous = checkpoint(volume, allocated, previous, initial)
            row.update(reader=reading, growth_bytes=row["physical_bytes"] - baseline["physical_bytes"])
            report["samples"][stage] = row
            if stage != "closed":
                require(child.poll() is None, "reader exited before checkpoint")
                child.stdin.write(b"\n")
                child.stdin.flush()
    report["max_open_physical_bytes"] = max(report["samples"][key]["physical_bytes"] for key in stages[:-1])
    report["payload_bytes_per_peak_backing_byte"] = payload.size / report["max_open_physical_bytes"]
    if scan_only:
        del report["stage"]


def exercise(report, root, volume, source, reader, *, independent_scan=False):
    sampled, pages = sample_reference(source)
    report.update(sample_count=SAMPLES, region_bytes=STRIDE, distinct_regions=pages)
    if volume:
        volume.call("create")
        report.update(config=volume.config, engine=volume.config["engine"])
    report["stage"] = "prepare"
    with relink.destination(root, volume) as (folder, device, inode):
        fixtures = {name: (item, *copy_input(folder, name, item))
                    for name, item in (("payload", source), ("reader", reader))}
        allocated = inspect_copy(folder, device, fixtures)
        report["prepared"] = checkpoint(volume, allocated)[0]
    if volume:
        report["stage"] = "verify_prepared"
        report["prepared_offline_bytes"] = volume.call("verify")["physical_bytes"]
    report["stage"] = "reopen"
    with relink.destination(root, volume, inode) as (folder, device, _):
        measure(report, root, volume, folder, device, fixtures, sampled)
    if volume:
        report["stage"] = "verify_after_eject"
        report["after_eject_physical_bytes"] = volume.call("verify")["physical_bytes"]
    report["stage"] = "final_byte_comparison"
    with relink.destination(root, volume, inode) as (folder, device, _):
        inspect_copy(folder, device, fixtures)
        if independent_scan:
            # Check the executable before launching. Do not read the payload
            # on this mount until the first, independently timed full scan.
            report["stage"] = "independent_scan"
            report["independent"] = dict(samples={})
            measure(report["independent"], root, volume, folder, device, fixtures, sampled, scan_only=True)
            report["stage"] = "final_byte_comparison"
        for name, fixture in fixtures.items():
            compare(folder, name, fixture)
    if volume:
        report["stage"] = "final_verify"
        report["final_offline_bytes"] = volume.call("verify")["physical_bytes"]
    # Keep the identity only in the raw measurements. The public report
    # checks that every trial read the same bytes and drops the digest.
    report["payload_sha256"] = fixtures["payload"][2]


def run(args):
    report = dict(schema=1, verified=False, stage="preflight", samples={}, macos=platform.mac_ver()[0],
                  architecture=platform.machine(), engine=None if args.tool else "native",
                  first_access="after_remount" if args.tool else "after_reopen")
    root = None
    try:
        scratch = args.scratch.resolve(strict=True)
        require(scratch.is_dir(), "choose an existing APFS directory")
        require_local_apfs(scratch)
        source = relink.Input(args.file.absolute())
        require_local_apfs(source.item.path.parent)
        require(args.reader.is_absolute(), "pass an absolute reader path")
        # macOS often supplies /var/... as TMPDIR. Pin the resolved parent
        # and still reject a symlink in the executable's final component.
        reader = relink.Input(args.reader.parent.resolve(strict=True) / args.reader.name)
        require(os.access(reader.item.path, os.X_OK) and not reader.item.path.samefile(source.item.path),
                "select a separate trusted executable reader")
        if args.tool:
            require(args.tool.is_file() and os.access(args.tool, os.X_OK)
                    and not args.tool.samefile(source.item.path) and not args.tool.samefile(args.reader),
                    "select a separate executable volume helper")
        report.update(logical_bytes=source.size, reader_bytes=reader.size)
        with source.opened(), reader.opened():
            require(shutil.disk_usage(scratch).free >= source.size + reader.size + 2 * relink.GIB,
                    "insufficient host space")
            root = Path(tempfile.mkdtemp(prefix="smartdisk-live-", dir=scratch))
            identity = root.lstat()
            require(stat.S_ISDIR(identity.st_mode) and identity.st_dev == scratch.stat().st_dev
                    and identity.st_uid == os.geteuid() and not identity.st_mode & 0o077,
                    "unexpected private directory")
            print(f"Private scratch {root}", file=sys.stderr, flush=True)
            volume = relink.Volume(root, args) if args.tool else None
            exercise(report, root, volume, source, reader, independent_scan=args.independent_scan)
        report["stage"] = "cleanup"
        require(os.listdir(root) == (["store"] if volume else ["result"]), "unexpected scratch entry")
        if volume:
            volume.check_store()
        remove_verified_scratch(root, (identity.st_dev, identity.st_ino))
        del report["stage"]
        report["verified"] = True
    except (Exception, KeyboardInterrupt) as exc:
        report["error"] = str(exc) if isinstance(exc, InvalidCorpus) else type(exc).__name__
        print(f"Failed during {report['stage']} ({exc})", file=sys.stderr, flush=True)
        if root:
            print(f"Retained failed fixture at {root}", file=sys.stderr, flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--file", type=Path, required=True)
    parser.add_argument("--reader", type=Path, required=True, help="absolute path to compiled reader.c")
    parser.add_argument("--tool", type=Path, help="trusted volume helper, omit for native APFS")
    parser.add_argument("--codec", choices=("lz4", "lzbitmap", "lzfse", "lzmesh", "lzraven", "raw"), default="lzmesh")
    parser.add_argument("--block-kib", type=int, choices=(4, 8, 16, 32, 64, 128), default=128)
    parser.add_argument("--dedup", choices=("on", "off"), default="on")
    parser.add_argument("--independent-scan", action="store_true",
                        help="also scan before any scattered reads on a separate reopen or remount")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("requires macOS")
    if args.tool:
        args.tool = args.tool.resolve(strict=True)
    os.umask(0o077)
    report = run(args)
    print(json.dumps(report, sort_keys=True, allow_nan=False), flush=True)
    return 0 if report["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
