#!/usr/bin/env python3
"""Measure verified, independent compressed blocks without creating a store or writing files."""

import argparse
import ctypes as c
import hashlib
import json
import platform
import sys
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter_ns, process_time_ns

sys.dont_write_bytecode = True
from native import ALGORITHMS, Libraries, memcmp

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "corpus"))
from records import CHUNK, InvalidCorpus, require, select

BLOCK_KIB = (64, 128, 1024)
DIGEST_BYTES = 32


def window_indexes(total, sample_mib, unit=CHUNK):
    """Take the midpoint of each stratum of whole windows. Include the tail on full reads."""
    count = (total + unit - 1) // unit
    if sample_mib is None or count <= sample_mib:
        return range(count)
    whole = total // unit
    return [((2 * i + 1) * whole) // (2 * sample_mib) for i in range(sample_mib)]


def read_windows(items, indexes, total, stats, unit=CHUNK):
    """Read only selected spans in a virtual concatenation. Each view expires at next yield."""
    data = memoryview(bytearray(unit))
    index = base = filled = 0
    offset = indexes[0] * unit
    for item in items:
        end = base + item.length
        if offset < end:
            with item.open() as handle:
                stats["files_read"] += 1
                while offset < end:
                    handle.seek(offset - base)
                    length = min(end - offset, unit - filled)
                    require(handle.readinto(data[filled:filled + length]) == length, "short source read")
                    filled += length
                    offset += length
                    if filled == unit or offset == total:
                        yield data[:filled]
                        index += 1
                        if index == len(indexes):
                            return
                        filled = 0
                        offset = indexes[index] * unit
        base = end
    raise InvalidCorpus("incomplete source sample")


def ratio(logical, stored):
    return logical / stored if stored else None


class Timer:
    def __init__(self):
        self.wall = self.cpu = 0

    def call(self, method, dst, capacity, src, length):
        cpu = process_time_ns()
        wall = perf_counter_ns()
        result = method(dst, capacity, src, length)
        self.wall += perf_counter_ns() - wall
        self.cpu += process_time_ns() - cpu
        return result

    def report(self, size):
        seconds = self.wall / 1e9
        return dict(wall_seconds=seconds, cpu_seconds=self.cpu / 1e9,
                    mib_per_s=ratio(size / CHUNK, seconds))


class Buffers:
    def __init__(self, largest):
        # Measure and round-trip even streams that would expand and be discarded.
        # The decoder gets one spare byte so a clipped output cannot pass by length.
        self.capacity = 2 * largest + 65536
        self.encoded = c.create_string_buffer(self.capacity)
        self.decoded = c.create_string_buffer(largest + 1)
        self.zeros = c.create_string_buffer(largest)


class Measurement:
    def __init__(self, algorithm, kib, codec):
        self.algorithm = algorithm
        self.kib = kib
        self.codec = codec
        self.encode, self.decode = Timer(), Timer()
        self.logical = self.blocks = self.frames = 0
        self.raw = self.raw_blocks = self.compressed = self.compressed_blocks = 0
        self.zero = self.zero_blocks = self.hole_gain = 0
        self.duplicates = self.duplicate_blocks = self.dedup_gain = self.shared_digest = 0

    def process(self, buffers, address, size, zero, duplicate):
        count = self.encode.call(self.codec.encode, buffers.encoded, buffers.capacity, address, size)
        # This bounds check also excludes libzstd's negative error codes cast to size_t.
        require(0 < count <= buffers.capacity, "encoder failed")
        decoded = self.decode.call(self.codec.decode, buffers.decoded, size + 1, buffers.encoded, count)
        require(decoded == size, "decoded length mismatch")
        require(memcmp(address, buffers.decoded, size) == 0, "decoded bytes differ")
        self.scratch = self.codec.scratch_stats()
        self.frames += count
        self.logical += size
        self.blocks += 1
        packed = count + DIGEST_BYTES
        if zero:
            self.zero_blocks += 1
            self.zero += size
            self.hole_gain += min(packed, size)
            return
        if packed < size:
            self.compressed += count
            self.compressed_blocks += 1
        else:
            self.raw += size
            self.raw_blocks += 1
        if duplicate:
            self.duplicate_blocks += 1
            self.duplicates += size
            self.dedup_gain += min(packed, size)
            self.shared_digest += DIGEST_BYTES if packed < size else 0

    def report(self):
        digests = self.compressed_blocks * DIGEST_BYTES
        payload = self.raw + self.compressed + digests
        unique = payload - self.dedup_gain
        return dict(
            algorithm=self.algorithm, block_kib=self.kib, logical_bytes=self.logical, blocks=self.blocks,
            encode=self.encode.report(self.logical), decode=self.decode.report(self.logical),
            scratch=self.scratch, all_encoded_bytes=self.frames,
            compressed_blocks=self.compressed_blocks, compressed_stream_bytes=self.compressed,
            digest_bytes=digests, raw_blocks=self.raw_blocks, raw_bytes=self.raw,
            zero_blocks=self.zero_blocks, zero_logical_bytes=self.zero, zero_saved_bytes=self.hole_gain,
            bytes_before_zero_elision=payload + self.hole_gain,
            payload_bytes=payload, logical_per_payload_byte=ratio(self.logical, payload),
            duplicate_blocks=self.duplicate_blocks, duplicate_logical_bytes=self.duplicates,
            dedup_saved_bytes=self.dedup_gain, unique_digest_bytes=digests - self.shared_digest,
            unique_payload_bytes=unique, logical_per_unique_payload_byte=ratio(self.logical, unique))


def sweep(windows, rows, progress):
    """All algorithms consume the same bytes in one pass. Block boundaries align to source offsets."""
    buffers = Buffers(max(rows) * 1024)
    seen = {kib: set() for kib in rows}
    for window in windows:
        base = c.addressof(c.c_char.from_buffer(window))
        for kib, measurements in rows.items():
            size = kib * 1024
            for start in range(0, len(window), size):
                block = window[start:start + size]
                address = base + start
                zero = block[0] == 0 and memcmp(address, buffers.zeros, len(block)) == 0
                duplicate = False
                if not zero:
                    key = len(block), hashlib.sha256(block).digest()
                    duplicate = key in seen[kib]
                    seen[kib].add(key)
                for measurement in measurements:
                    progress.update(algorithm=measurement.algorithm, block_kib=kib)
                    measurement.process(buffers, address, len(block), zero, duplicate)
    progress.clear()
    return [row.report() for measurements in rows.values() for row in measurements]


def model():
    return dict(scope="payload_only_lower_bound", store_metadata_included=False,
                layout="concatenated_regular_file_bytes", digest_bytes_per_compressed_block=DIGEST_BYTES,
                raw_fallback=True, zero_elision=True, sharing="aligned_nonzero_blocks")


def measure_set(items, total, requested, libs, names, block_kib, progress):
    """One independent stream of bytes, with a new duplicate index and timers for each set."""
    indexes = window_indexes(total, requested)
    sampled = sum(min(CHUNK, total - i * CHUNK) for i in indexes)
    sample = dict(requested_mib=requested, alignment_bytes=CHUNK, windows=len(indexes),
                  logical_bytes=sampled, fraction=sampled / total, files_read=0,
                  method="full" if total == sampled else "stratified_midpoints")
    enabled = [name for name in names if name not in libs.unavailable]
    require(enabled, "no codecs available")
    with ExitStack() as stack:
        rows = {kib: [Measurement(name, kib, libs.codec(stack, name)) for name in enabled]
                for kib in block_kib}
        results = sweep(read_windows(items, indexes, total, sample), rows, progress)
    require(all(row["logical_bytes"] == sampled for row in results), "sample coverage mismatch")
    return dict(sample=sample, rows=results)


def measure(args, progress):
    require(sys.platform == "darwin", "requires macOS")
    require(not args.source.is_symlink(), "cannot select a symbolic link as the root")
    source = args.source.resolve(strict=True)
    items, inventory = select(source)
    requested = None if args.full else args.sample_mib
    version = platform.mac_ver()[0]
    names = args.algorithms or ALGORITHMS
    libs = Libraries(names, int(version.split(".")[0]))
    if args.algorithms and libs.unavailable:
        progress["unavailable"] = libs.unavailable
        raise InvalidCorpus("requested algorithm unavailable")
    results = measure_set(items, inventory["logical_bytes"], requested, libs, names, args.block_kib, progress)
    return dict(schema=1, verified=True, macos=version, zstd_version_number=libs.zstd_version,
                unavailable=libs.unavailable, source=inventory, model=model(), **results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="explicit, idle source directory")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sample-mib", type=int, default=64, help="evenly stratified sample size (default 64)")
    mode.add_argument("--full", action="store_true", help="stream the entire eligible tree once")
    parser.add_argument("--algorithms", choices=ALGORITHMS, nargs="+", help="default all available")
    parser.add_argument("--block-kib", choices=BLOCK_KIB, type=int, nargs="+", default=BLOCK_KIB)
    args = parser.parse_args()
    if args.sample_mib < 1:
        parser.error("sample-mib must be positive")
    if len(args.block_kib) != len(set(args.block_kib)) or (
            args.algorithms and len(args.algorithms) != len(set(args.algorithms))):
        parser.error("choose each algorithm and block size once")
    progress = {}
    started, cpu = perf_counter_ns(), process_time_ns()
    try:
        result = measure(args, progress)
    except (Exception, KeyboardInterrupt) as exc:
        # Never serialize exceptions that could embed paths, source bytes or digests.
        result = dict(schema=1, verified=False, **progress,
                      error=str(exc) if isinstance(exc, InvalidCorpus) else type(exc).__name__)
        if isinstance(exc, OSError):
            result["errno"] = exc.errno
    result.update(total_wall_seconds=(perf_counter_ns() - started) / 1e9,
                  total_cpu_seconds=(process_time_ns() - cpu) / 1e9)
    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
