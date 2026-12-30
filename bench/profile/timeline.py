#!/usr/bin/env python3
"""Report sampled process costs and temporal overlap with helper requests for one phase."""
from __future__ import annotations

import argparse
from bisect import bisect_right
from collections import defaultdict
import csv
from itertools import zip_longest
import json
from typing import NamedTuple


PROCESSES = ("timestamp_ns,pid,ppid,name,user_ns,system_ns,rss_bytes,read_bytes,written_bytes,"
             "faults,pageins,start_ns").split(",")
TRACE = "start_ns,op,offset,length,error,elapsed_ns".split(",")
TOOLS = {"cargo", "rustc", "clang", "ld", "rust-objcopy", "other"}
COUNTERS = ("user_ns", "system_ns", "faults", "pageins")
DISK = ("read_bytes", "written_bytes")


class Sample(NamedTuple):
    parent: int
    name: str
    counters: tuple
    rss: int
    disk: tuple
    born: int | None


def _uint(value):
    if not value.isascii() or not value.isdecimal() or len(value) > 20:
        raise ValueError("invalid unsigned CSV field")
    number = int(value)
    if number >= 1 << 64:
        raise ValueError("oversized unsigned CSV field")
    return number


def _rows(stream, header):
    reader = csv.reader(stream, strict=True)
    if next(reader, None) != header:
        raise ValueError("unexpected profile CSV header")
    for row in reader:
        if len(row) != len(header):
            raise ValueError("incomplete profile CSV row")
        yield row


def _sweeps(stream):
    current, group = None, {}
    for row in _rows(stream, PROCESSES):
        when, pid, parent = map(_uint, row[:3])
        if current is not None and when != current:
            if when < current:
                raise ValueError("out-of-order process samples")
            yield current, group
            group = {}
        current = when
        if not pid or pid in group or pid == parent:
            raise ValueError("invalid or duplicate process in sweep")
        user, system, rss = map(_uint, row[4:7])
        disk = () if row[7:9] == ["", ""] else tuple(map(_uint, row[7:9]))
        faults, pageins = map(_uint, row[9:11])
        born = _uint(row[11]) if row[11] else None
        if born is not None and born > when:
            raise ValueError("process start follows observation")
        # Only known labels can appear in public output, even for a foreign CSV.
        name = row[3] if row[3] in TOOLS else "other"
        group[pid] = Sample(parent, name, (user, system, faults, pageins), rss, disk, born)
    if group:
        yield current, group


def journal(processes, sizes, start, end):
    """Match every filesystem observation to an actual process sweep."""
    rows = _rows(sizes, ["timestamp_ns", "logical_bytes", "allocated_bytes"])
    samples = logical = allocated = 0
    for sweep, fields in zip_longest(_sweeps(processes), rows):
        if not sweep or not fields:
            raise ValueError("incomplete journal observations")
        when, length, blocks = map(_uint, fields)
        if when != sweep[0] or blocks % 512:
            raise ValueError("invalid journal observation")
        if start <= when < end:
            samples += 1
            logical = max(logical, length)
            allocated = max(allocated, blocks)
    if not samples:
        raise ValueError("no matching journal samples")
    return dict(samples=samples, logical=logical, allocated=allocated)


def _deepest(group):
    depths = {}
    for pid in group:
        chain = []
        while pid in group and pid not in depths:
            if pid in chain:
                raise ValueError("cyclic process ancestry")
            chain.append(pid)
            pid = group[pid].parent
        depth = depths.get(pid, 0)
        for child in reversed(chain):
            depth += 1
            depths[child] = depth
    deepest = max(depths.values())
    names = {group[pid].name for pid, depth in depths.items() if depth == deepest}
    return next(iter(names)) if len(names) == 1 else "ambiguous"


def _process():
    return dict(samples=0, active_samples=0, active_ns=0, peak_rss_bytes=0, peak_group_rss_bytes=0,
                counter_intervals=0, io_intervals=0, unconfirmed_intervals=0, resets=0,
                user_ns=0, system_ns=0, faults=0, pageins=0, read_bytes=0, written_bytes=0)


def _observe(stats, group, previous):
    rss = defaultdict(int)
    for pid, sample in group.items():
        row = stats[sample.name]
        row["samples"] += 1
        row["peak_rss_bytes"] = max(row["peak_rss_bytes"], sample.rss)
        rss[sample.name] += sample.rss
        old = previous.get(pid)
        if not old or old.name != sample.name:
            continue
        if (old.born != sample.born or any(a > b for a, b in zip(old.counters, sample.counters))
                or any(a > b for a, b in zip(old.disk, sample.disk))):
            row["resets"] += 1
            continue
        row["counter_intervals"] += 1
        row["unconfirmed_intervals"] += int(sample.born is None)
        for key, a, b in zip(COUNTERS, old.counters, sample.counters):
            row[key] += b - a
        if old.disk and sample.disk:
            row["io_intervals"] += 1
            for key, a, b in zip(DISK, old.disk, sample.disk):
                row[key] += b - a
    for name, total in rss.items():
        stats[name]["active_samples"] += 1
        stats[name]["peak_group_rss_bytes"] = max(stats[name]["peak_group_rss_bytes"], total)


def _requests():
    return dict(requests=0, reads=0, writes=0, read_bytes=0, written_bytes=0, errors=0,
                elapsed_ns=0, read_elapsed_ns=0, write_elapsed_ns=0)


def _timeline(stream, start, end):
    stats = defaultdict(_process)
    overlap = defaultdict(lambda: dict(_requests(), active_ns=0))
    starts, tools = [], []
    samples = covered = gap = 0

    def segment(left, right, name):
        if left >= right:
            return
        # The helper logs completions, so arrivals need random access. Index
        # only changes of label and stream the much larger request CSV once.
        if not tools or tools[-1] != name:
            starts.append(left)
            tools.append(name)
        overlap[name]["active_ns"] += right - left

    previous, last = {}, None
    for stamp, group in _sweeps(stream):
        if stamp < start:
            last, previous = stamp, group
            continue
        left, right = max(last, start) if last is not None else start, min(stamp, end)
        if previous and right > left:
            segment(left, right, _deepest(previous))
            for name in {p.name for p in previous.values()}:
                stats[name]["active_ns"] += right - left
            covered += right - left
            gap = max(gap, stamp - last)
        elif not previous:
            segment(left, right, "unobserved")
        if stamp >= end:
            last = end
            break
        _observe(stats, group, previous if last is not None and last >= start else {})
        samples += 1
        last, previous = stamp, group
    segment(start if last is None else max(start, last), end, "unobserved")
    for row in stats.values():
        row["cpu_ns"] = row["user_ns"] + row["system_ns"]
        if not row["io_intervals"]:
            row["read_bytes"] = row["written_bytes"] = None
    result = dict(schema=1, phase_ns=end - start, samples=samples, sampled_ns=covered, max_gap_ns=gap,
                  processes=dict(stats), overlap=dict(overlap), requests=_requests())
    return result, starts, tools


def summarize(processes, trace, start, end):
    """Read two open CSV streams. Request completions can arrive out of order."""
    if not (type(start) is int and type(end) is int and 0 <= start < end < 1 << 64):
        raise ValueError("expected an increasing monotonic phase range")
    result, starts, tools = _timeline(processes, start, end)
    for timestamp, op, offset, length, error, elapsed in _rows(trace, TRACE):
        stamp = _uint(timestamp)
        if not start <= stamp < end:
            continue
        if op not in ("R", "W"):
            raise ValueError("invalid helper operation")
        _uint(offset)
        size = _uint(length)
        latency = _uint(elapsed)
        failed = _uint(error.removeprefix("-")) != 0
        name = tools[bisect_right(starts, stamp) - 1]
        for row in (result["requests"], result["overlap"][name]):
            row["requests"] += 1
            row["reads" if op == "R" else "writes"] += 1
            row["read_bytes" if op == "R" else "written_bytes"] += size
            row["read_elapsed_ns" if op == "R" else "write_elapsed_ns"] += latency
            row["elapsed_ns"] += latency
            row["errors"] += int(failed)
    result["notes"] = [
        "Request start in [start, end) selects the phase and deepest sampled process name. "
        "This is temporal overlap only. It cannot identify which process issued I/O.",
        "A sweep holds until the next sweep. Gaps outside the sampled range are unobserved. "
        "Ties between different deepest names are ambiguous. Concurrent tools can overlap in active_ns.",
        "Samples count sweeps at the top level and process observations per tool. "
        "RSS peaks are single-process and simultaneous group sums, including shared pages.",
        "CPU, faults and physical disk bytes sum nondecreasing deltas between consecutive in-phase samples "
        "of the same PID, name and start. Short tasks and unsampled edges are missed. "
        "Unconfirmed intervals lack process start times. Null disk totals mean no measured interval.",
        "Helper bytes are requested lengths including errors. Summed elapsed time includes full requests "
        "crossing the end and concurrent waits, so it can exceed phase wall time."
    ]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--processes", required=True)
    parser.add_argument("--trace", required=True)
    parser.add_argument("--start", required=True, type=int)
    parser.add_argument("--end", required=True, type=int)
    args = parser.parse_args()
    try:
        with open(args.processes, encoding="utf-8", newline="") as processes, \
                open(args.trace, encoding="utf-8", newline="") as trace:
            result = summarize(processes, trace, args.start, args.end)
    except (OSError, ValueError, csv.Error):
        parser.error("unreadable or invalid profile input or phase bounds")
    print(json.dumps(result, allow_nan=False, sort_keys=True))


if __name__ == "__main__":
    main()
