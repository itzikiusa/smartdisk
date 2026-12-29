#!/usr/bin/env python3
"""Compare both release archives through one compiled C workload on macOS."""

import argparse
from hashlib import sha256
import json
import math
import os
import platform
import stat
import subprocess
import sys
import tempfile
from itertools import product
from pathlib import Path
from statistics import median


ROOT = Path(__file__).resolve().parents[2]
ENGINES = ("blood", "rust")
BUFFERS = ("request", "reuse")
# Numeric IDs match measure.c and SmartBlocksABI.h.
CODECS = ("raw", "lz4", "lzfse", "lzbitmap", "lzmesh", "lzraven")
PAYLOADS = ("compressible", "duplicate", "entropy", "zero", "file")
WORKLOADS = ("seq_read", "seq_write", "random_read", "random_write",
             "partial_write", "hot_read", "hot_write")
ERRORS = {2: "arguments", 3: "allocation", 4: "input", 5: "setup", 6: "timer",
          7: "engine", 8: "read_mismatch", 9: "image_mismatch",
          10: "footprint_mismatch", 11: "payload_mismatch"}
SHAPE = ("request_bytes", "encoded_bytes", "holes", "raw", "packed")
MIB = 1024 * 1024
CHUNK = 128 * 1024


def emit(record):
    print(json.dumps(record, separators=(",", ":"), allow_nan=False), flush=True)


def choices(text, allowed, parser, option):
    values = text.split(",")
    if len(values) != len(set(values)) or any(value not in allowed for value in values):
        parser.error(f"{option} must be a comma-separated selection from {','.join(allowed)}")
    return values


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", action="store_true", help="small defaults for quick verification")
    parser.add_argument("--rounds", type=int, help="even number of process pairs per case (default 4)")
    parser.add_argument("--ops", type=int, help="requests per timed sample, 1..1024 (default 128)")
    parser.add_argument("--mib", type=int, help="logical image or file prefix in MiB, 1..64 (default 4)")
    parser.add_argument("--seed", type=int, default=7291)
    parser.add_argument("--blocks", help="comma-separated block sizes in KiB (default 8,16,32)")
    parser.add_argument("--codecs", help="comma-separated codecs (default all)")
    parser.add_argument("--buffers", choices=(*BUFFERS, "both"), default="both")
    parser.add_argument("--payloads", help="comma-separated input types (default all available)")
    parser.add_argument("--workloads", default=",".join(WORKLOADS), help="comma-separated test names")
    parser.add_argument("--file", type=Path, help="also use a read-only snapshot of a binary")
    parser.add_argument("--include-rounds", action="store_true", help="include raw per-process metrics")
    args = parser.parse_args()
    if args.rounds is None:
        args.rounds = 2 if args.smoke else 4
    if args.ops is None:
        args.ops = 16 if args.smoke else 128
    if args.mib is None:
        args.mib = 1 if args.smoke else 4
    if args.rounds < 2 or args.rounds % 2:
        parser.error("--rounds must be an even number >= 2 for balanced order")
    if not (1 <= args.ops <= 1024 and 1 <= args.mib <= 64 and 0 <= args.seed < 2**64):
        parser.error("expected 1..1024 operations, 1..64 MiB and an unsigned 64-bit seed")
    blocks = choices(args.blocks or ("16" if args.smoke else "8,16,32"),
                     ("4", "8", "16", "32", "64", "128"), parser, "--blocks")
    args.blocks = [1024 * int(b) for b in blocks]
    major = int(platform.mac_ver()[0].split(".")[0] or "0")
    available_codecs = CODECS if major >= 27 else CODECS[:4]
    args.codecs = choices(args.codecs or ("lz4" if args.smoke else ",".join(available_codecs)),
                          available_codecs, parser, "--codecs")
    available = PAYLOADS if args.file else PAYLOADS[:-1]
    args.payloads = choices(args.payloads or ",".join(available), available, parser, "--payloads")
    if args.file and "file" not in args.payloads:
        parser.error("include file in --payloads or omit --file")
    args.workloads = choices(args.workloads, WORKLOADS, parser, "--workloads")
    args.buffers = BUFFERS if args.buffers == "both" else (args.buffers,)
    return args


def snapshot(path, size):
    if path is None:
        return None
    # Read just once. No sample, filename or identifying digest goes to the logs.
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("sample must be a regular file")
            data = stream.read(size)
    except OSError:
        raise ValueError("sample could not be read") from None
    if len(data) < CHUNK:
        raise ValueError("sample must be at least 128 KiB")
    return data[:len(data) - len(data) % CHUNK]


def build(directory):
    libraries = {name: Path(".build") / name / "libsmartblocks.a" for name in ENGINES}
    for name, lib in libraries.items():
        if not (ROOT / lib).is_file():
            raise ValueError(f"missing optimized {name} archive, build both engines first")
    obj = directory / "measure.o"
    cc = ["xcrun", "clang", "-O3"]
    subprocess.run([*cc, "-std=c11", "-D_DARWIN_C_SOURCE", "-Wall", "-Wextra", "-Werror",
                    "-ISources/ImageStore", "-c", "bench/engines/measure.c", "-o", obj],
                   cwd=ROOT, check=True)
    binaries = {}
    for name, lib in libraries.items():
        binaries[name] = directory / name
        subprocess.run([*cc, obj, lib, "-lcompression", "-liconv", "-o", binaries[name]],
                       cwd=ROOT, check=True)
    revisions = {name: sha256((ROOT / archive).read_bytes()).hexdigest() for name, archive in libraries.items()}
    return binaries, revisions


def one_process(executable, command, data):
    run = subprocess.run([executable, *map(str, command)], input=data, capture_output=True,
                         stdin=None if data is not None else subprocess.DEVNULL)
    if run.returncode:
        return {"error": ERRORS.get(run.returncode, f"exit_{run.returncode}")}
    try:
        sample = json.loads(run.stdout)
        values = (*SHAPE, "wall_ns", "user_us", "sys_us", "peak_rss_bytes", "p50_ns", "p95_ns")
        if not all(math.isfinite(sample[k]) and sample[k] >= 0 for k in values):
            raise ValueError
        if not sample["wall_ns"] or not sample["peak_rss_bytes"]:
            raise ValueError
        return sample
    except (ValueError, KeyError, TypeError):
        return {"error": "invalid_result"}


def metrics(samples, nbytes):
    def med(fn):
        return round(median(fn(s) for s in samples), 4)

    return {
        "wall_ms": med(lambda s: s["wall_ns"] / 1e6),
        "user_ms": med(lambda s: s["user_us"] / 1000),
        "sys_ms": med(lambda s: s["sys_us"] / 1000),
        "cpu_ms": med(lambda s: (s["user_us"] + s["sys_us"]) / 1000),
        "peak_rss_bytes": int(median(s["peak_rss_bytes"] for s in samples)),
        "max_peak_rss_bytes": max(s["peak_rss_bytes"] for s in samples),
        "mib_s": med(lambda s: nbytes * 1e9 / (MIB * s["wall_ns"])),
        "p50_us": med(lambda s: s["p50_ns"] / 1000),
        "p95_us": med(lambda s: s["p95_ns"] / 1000),
    }


def paired_delta(pairs, value):
    ratios = []
    for pair in pairs:
        baseline = value(pair["rust"])
        if not baseline:
            return None
        ratios.append(100 * (value(pair["blood"]) / baseline - 1))
    return round(median(ratios), 3)


def measure(args, binaries, case, case_number, data):
    block, codec, payload, work, buffers = case
    if payload != "file":
        data = None
    size = len(data) if data is not None else args.mib * MIB
    command = (size, block, CODECS.index(codec), args.ops, args.seed, PAYLOADS.index(payload),
               WORKLOADS.index(work), BUFFERS.index(buffers))
    pairs, errors = [], []
    shape = None
    for i in range(args.rounds):
        order = ENGINES[::-1] if (i + case_number) % 2 else ENGINES
        pair = {"first": order[0]}
        for engine in order:
            sample = one_process(binaries[engine], command, data)
            if "error" in sample:
                errors.append([i + 1, engine, sample["error"]])
            else:
                current = {k: sample.pop(k) for k in SHAPE}
                if shape is None:
                    shape = current
                elif current != shape:
                    errors.append([i + 1, engine, "pair_footprint_mismatch"])
            pair[engine] = sample
        pairs.append(pair)

    result = dict(type="workload", block_bytes=block, codec=codec, payload=payload,
                  workload=work, buffers=buffers, seed=args.seed, image_bytes=size,
                  operations=args.ops, rounds=args.rounds, first=pairs[0]["first"], failures=len(errors))
    if args.include_rounds:
        result["samples"] = pairs
    if errors:
        # A failed pair invalidates the whole case, including its faster samples.
        result["errors"] = errors
        return result
    result.update(shape)
    result["timed_bytes"] = args.ops * shape["request_bytes"]
    for name in ENGINES:
        result[name] = metrics([pair[name] for pair in pairs], result["timed_bytes"])
    result["blood_vs_rust_pct"] = {
        "wall": paired_delta(pairs, lambda s: s["wall_ns"]),
        "cpu": paired_delta(pairs, lambda s: s["user_us"] + s["sys_us"]),
        "peak_rss": paired_delta(pairs, lambda s: s["peak_rss_bytes"]),
        "p95": paired_delta(pairs, lambda s: s["p95_ns"]),
    }
    return result


def main():
    args = arguments()
    if sys.platform != "darwin":
        raise ValueError("macOS is required for Apple Compression and Darwin byte units for peak RSS")
    data = snapshot(args.file, args.mib * MIB)
    cases = list(product(args.blocks, args.codecs, args.payloads, args.workloads, args.buffers))
    failures = 0
    with tempfile.TemporaryDirectory(prefix="smartdisk-engines-") as work:
        binaries, revisions = build(Path(work))
        emit(dict(type="start", schema=1, machine=platform.machine(), macos=platform.mac_ver()[0],
                  engine_builds=revisions,
                  seed=args.seed, cases=len(cases), rounds=args.rounds, operations=args.ops,
                  buffers=args.buffers, processes=len(cases) * args.rounds * 2))
        for i, case in enumerate(cases):
            record = measure(args, binaries, case, i, data)
            emit(record)
            failures += record["failures"]
    emit(dict(type="summary", cases=len(cases), failures=failures))
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ValueError as exc:
        print(f"Engine benchmark failed: {exc}", file=sys.stderr)
        sys.exit(2)
    except (OSError, subprocess.CalledProcessError):
        print("Engine benchmark failed to build or start.", file=sys.stderr)
        sys.exit(2)
