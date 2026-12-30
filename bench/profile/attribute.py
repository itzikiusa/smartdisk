#!/usr/bin/env python3
"""Estimate edit I/O by file class using two device-extent snapshots."""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
import csv
from heapq import merge
from itertools import groupby
import json
from operator import itemgetter
import re
import sys


HEADER = ["start_ns", "op", "offset", "length", "error", "elapsed_ns"]
LIMIT = 1 << 64
UNKNOWN = ("unmatched", "neither_snapshot")
REASONS = ("single_class", "same_class_overlap", "multi_class_overlap", "snapshot_conflict",
           "other_snapshot_only", "neither_snapshot")


def classify(path):
    """Return fixed labels only. Paths are never opened, included in errors or returned."""
    parts = path.lower().split("/")
    name = parts[-1]
    if name == "ottod" or re.fullmatch(r"ottod-[0-9a-f]+", name):
        # Includes internal build/.../out/ottod, target/debug/ottod and deps copies.
        return "ottod"
    if "incremental" in parts:
        if name in ("dep-graph.bin", "query-cache.bin", "work-products.bin"):
            return "incremental/" + name
        if name.endswith(".o"):
            return ".o"
        return "incremental/other"
    for suffix in (".rlib", ".rmeta", ".dylib", ".o", ".a", ".so"):
        if name.endswith(suffix):
            return suffix
    if ".fingerprint" in parts:
        return "fingerprint"
    if "build" in parts:
        return "build"
    if name.endswith(".d"):
        return ".d"
    return "other"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def number(raw, signed=False):
    require(re.fullmatch(r"-?[0-9]{1,20}" if signed else r"[0-9]{1,20}", raw), "invalid decimal field")
    value = int(raw)
    require(-LIMIT < value < LIMIT, "integer out of range")
    return value


def read_extents(stream, side, shift, events):
    count = 0
    for line in stream:
        fields = line.rstrip("\r\n").split("\t")
        require(len(fields) == 3, "invalid extent row")
        offset, length, path = fields
        start = number(offset) + shift
        end = start + number(length)
        require(0 <= start < end <= LIMIT, "invalid shifted extent")
        require(path and not path.startswith("/") and ".." not in path.split("/") and "\0" not in path,
                "expected a relative extent path")
        label = classify(path)
        events.append((start, side, label, 1))
        events.append((end, side, label, -1))
        count += 1
    return count


def ownership(primary, secondary):
    if not primary:
        return ("unmatched", "other_snapshot_only") if secondary else UNKNOWN
    if len(primary) != 1:
        return ("ambiguous", "multi_class_overlap")
    label = next(iter(primary))
    if secondary and (len(secondary) != 1 or label not in secondary):
        return ("ambiguous", "snapshot_conflict")
    overlap = primary[label] > 1 or secondary[label] > 1
    return (label, "same_class_overlap" if overlap else "single_class")


class Extents:
    """Sweep extent boundaries once, then bisect into a disjoint interval map."""
    def __init__(self, before, after, shift):
        events = []
        self.counts = dict(before=read_extents(before, 0, shift, events),
                           after=read_extents(after, 1, shift, events))
        active = (Counter(), Counter())
        self.starts = [0]
        self.labels = [(UNKNOWN, UNKNOWN)]
        events.sort(key=itemgetter(0))
        for offset, group in groupby(events, itemgetter(0)):
            for _, side, label, change in group:
                counts = active[side]
                counts[label] += change
                if not counts[label]:
                    del counts[label]
            state = (ownership(*active), ownership(*active[::-1]))
            if not offset:
                self.labels[0] = state
            elif self.labels[-1] != state:
                self.starts.append(offset)
                self.labels.append(state)

    def split(self, side, start, end):
        i = bisect_right(self.starts, start) - 1
        while start < end:
            stop = min(end, self.starts[i + 1]) if i + 1 < len(self.starts) else end
            label, reason = self.labels[i][side]
            yield label, reason, stop - start
            start = stop
            i += 1


def union(ranges):
    """Merge sorted half-open ranges, including repeats and adjacent requests."""
    low = high = 0
    for start, end in ranges:
        if start > high:
            if low < high:
                yield low, high
            low = start
        high = max(high, end)
    if low < high:
        yield low, high


def bucket():
    return dict(bytes=0, unique_bytes=0, repeated_bytes=0, requests_touched=0, elapsed_ns_proxy=0)


def summary():
    reasons = {key + "_bytes": 0 for key in REASONS}
    return dict(requests=0, bytes=0, elapsed_ns=0, failed_requests=0, failed_requested_bytes=0,
                failed_elapsed_ns=0, zero_byte_requests=0, zero_byte_elapsed_ns=0,
                ambiguity=reasons, classes=defaultdict(bucket))


def account(result, index, side, offset, size, elapsed):
    result["requests"] += 1
    result["bytes"] += size
    result["elapsed_ns"] += elapsed
    # Cumulative integer rounding conserves the full request time, even for
    # a one-nanosecond request crossing several files or holes.
    touched = set()
    consumed = allocated = 0
    for label, reason, length in index.split(side, offset, offset + size):
        item = result["classes"][label]
        result["ambiguity"][reason + "_bytes"] += length
        item["bytes"] += length
        consumed += length
        share = elapsed * consumed // size
        item["elapsed_ns_proxy"] += share - allocated
        allocated = share
        touched.add(label)
    for label in touched:
        result["classes"][label]["requests_touched"] += 1


def finish(result, index, side, ranges):
    classes = result["classes"]
    for start, end in ranges:
        for label, _, length in index.split(side, start, end):
            classes[label]["unique_bytes"] += length
    for item in classes.values():
        item["repeated_bytes"] = item["bytes"] - item["unique_bytes"]
    result["unique_bytes"] = sum(i["unique_bytes"] for i in classes.values())
    result["repeated_bytes"] = result["bytes"] - result["unique_bytes"]
    result["unknown_bytes"] = sum(classes[k]["bytes"] for k in ("unmatched", "ambiguous"))
    require(sum(i["bytes"] for i in classes.values()) == sum(result["ambiguity"].values()) == result["bytes"]
            and sum(i["elapsed_ns_proxy"] for i in classes.values()) == result["elapsed_ns"],
            "inconsistent request accounting")


def analyze(trace, before, after, start, end, shift=0):
    require(0 <= start < end <= LIMIT and -LIMIT < shift < LIMIT, "invalid window or shift")
    index = Extents(before, after, shift)
    results = {op: summary() for op in ("R", "W")}
    ranges = [[], []]
    rows = csv.reader(trace, strict=True)
    require(next(rows, None) == HEADER, "invalid trace header")
    for row in rows:
        require(len(row) == len(HEADER) and row[1] in results, "invalid trace row")
        timestamp = number(row[0])
        if not start <= timestamp < end:
            continue
        op = row[1]
        side = int(op == "W")
        offset, size, error, elapsed = number(row[2]), number(row[3]), number(row[4], True), number(row[5])
        require(offset + size <= LIMIT, "request outside device address range")
        result = results[op]
        if error:
            result["failed_requests"] += 1
            result["failed_requested_bytes"] += size
            result["failed_elapsed_ns"] += elapsed
        elif not size:
            result["zero_byte_requests"] += 1
            result["zero_byte_elapsed_ns"] += elapsed
        else:
            account(result, index, side, offset, size, elapsed)
            ranges[side].append((offset, offset + size))
    for side, op in enumerate(("R", "W")):
        ranges[side].sort()
        ranges[side] = list(union(ranges[side]))
        finish(results[op], index, side, ranges[side])
    combined = sum(b - a for a, b in union(merge(*ranges)))
    return dict(schema=1, start_ns_inclusive=start, end_ns_exclusive=end, shift_bytes=shift,
                extents=index.counts, combined_unique_bytes=combined,
                combined_repeated_bytes=sum(r["bytes"] for r in results.values()) - combined,
                attribution="R uses before, W uses after. Conflicting classes are ambiguous. "
                            "Secondary-only matches are unmatched. Same-class overlaps count once.",
                scope="Successful nonempty requests starting in the window. Snapshot maps cannot prove "
                      "ownership at request time. Per-class request counts overlap.",
                time="elapsed_ns_proxy splits full request elapsed time by byte overlap. "
                     "Summed request times may overlap and do not measure wall time.", **results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("trace", "before", "after"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--start", type=int, required=True)
    parser.add_argument("--end", type=int, required=True)
    parser.add_argument("--shift", type=int, default=0, help="signed byte offset added to both extent maps")
    args = parser.parse_args()
    try:
        with open(args.trace, encoding="ascii", newline="") as trace, \
                open(args.before, encoding="utf-8", errors="surrogateescape") as before, \
                open(args.after, encoding="utf-8", errors="surrogateescape") as after:
            report = analyze(trace, before, after, args.start, args.end, args.shift)
    except (OSError, ValueError, csv.Error):
        # Do not reproduce input names or data from exceptions.
        print(json.dumps({"error": "Cannot read trace, extent maps or requested range"}), file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
