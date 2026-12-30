#!/usr/bin/env python3
"""Private .rlib first-touch TSV for advise.c.

Use a complete, quiescent before.tsv from extents.c. Check its separate
diagnostics for zero skipped, unmapped and hole bytes first. File offsets
depend on every extent appearing in logical order for that file. Only the
TSV on stdout includes paths. Keep it local to the disposable benchmark.
"""
import argparse
from bisect import bisect_right
from collections import defaultdict
import csv
from itertools import groupby
import json
from operator import itemgetter
import mmap
import re
import sys

if __package__:
    from .attribute import HEADER, LIMIT, number, require
else:
    from attribute import HEADER, LIMIT, number, require


MIB = 1 << 20
MAX_ROWS = 32768
MAX_INPUT = 4 * MIB


def valid_path(path):
    """Match advise.c's ASCII component, filename and macOS path constraints."""
    if len(path) >= 1024 or not path.endswith(".rlib"):
        return False
    parts = path.split("/")
    return len(parts[-1]) > 5 and all(
        p not in (".", "..") and p.strip(" ") == p and re.fullmatch(r"[A-Za-z0-9_.+ -]{1,255}", p)
        for p in parts)


def physical_map(before, shift, prefix, page):
    # Unsupported paths and non-archives must participate in the overlap
    # sweep. Otherwise a shared address could appear to have one owner.
    sizes, owners, events = defaultdict(int), [], []
    prefix = prefix.rstrip("/") + "/" if prefix else ""
    require(not prefix or all(p not in ("", ".", "..") for p in prefix[:-1].split("/")),
            "invalid prefix")
    for i, line in enumerate(before):
        fields = line.rstrip("\r\n").split("\t")
        require(len(fields) == 3, "invalid extent row")
        start, length = number(fields[0]) + shift, number(fields[1])
        require(0 <= start < start + length <= LIMIT, "invalid shifted extent")
        path = fields[2][len(prefix):] if fields[2].startswith(prefix) else ""
        if valid_path(path):
            owners.append((path, sizes[path] - start))
            sizes[path] += length
            require(sizes[path] < 1 << 63, "invalid archive length")
        else:
            owners.append(None)
        events.extend(((start, i, True), (start + length, i, False)))

    events.sort(key=itemgetter(0))
    active, previous = set(), 0
    pieces = defaultdict(list)
    for position, changes in groupby(events, itemgetter(0)):
        if len(active) == 1:
            owner = owners[next(iter(active))]
            if owner:
                path, delta = owner
                pieces[path].append((previous + delta, position + delta, delta))
        for _, i, add in changes:
            if add:
                active.add(i)
            else:
                active.remove(i)
        previous = position

    # advise.c rounds outwards. Keep only complete unambiguous logical pages
    # even across physical fragments, plus an unambiguous short final page.
    index = []
    for path, spans in pieces.items():
        spans.sort()
        i = 0
        while i < len(spans):
            j = i + 1
            while j < len(spans) and spans[j - 1][1] == spans[j][0]:
                j += 1
            low = (spans[i][0] + page - 1) // page * page
            high = spans[j - 1][1]
            if high < sizes[path]:
                high -= high % page
            for first, last, delta in spans[i:j]:
                left, right = max(low, first), min(high, last)
                if left < right:
                    index.append((left - delta, right - delta, path, delta))
            i = j
    index.sort()
    return index, sizes


def successful_reads(trace, start, end):
    rows = csv.reader(trace, strict=True)
    require(next(rows, None) == HEADER, "invalid trace header")
    reads = []
    for row in rows:
        require(len(row) == len(HEADER) and row[1] in ("R", "W"), "invalid trace row")
        t = number(row[0])
        if row[1] != "R" or not start <= t < end:
            continue
        offset, length = number(row[2]), number(row[3])
        require(offset + length <= LIMIT, "invalid request range")
        number(row[5])
        if number(row[4], True) == 0 and length:
            reads.append((t, offset, offset + length))
    reads.sort(key=itemgetter(0))  # Stable for ties, independent of completion order.
    return reads


def first_touches(reads, index, page, max_pages):
    starts = [span[0] for span in index]
    seen = set()
    for _, left, right in reads:
        i = max(0, bisect_right(starts, left) - 1)
        while i < len(index) and index[i][0] < right:
            start, end, path, delta = index[i]
            if left < end:
                first = (max(start, left) + delta) // page * page
                last = min(end, right) + delta
                for offset in range(first, last, page):
                    key = (path, offset)
                    if key not in seen:
                        seen.add(key)
                        yield key
                        if len(seen) == max_pages:
                            return
            i += 1


def plan(trace, before, start, end, shift=0, budget_mib=1024, prefix="", page=None):
    page = mmap.PAGESIZE if page is None else page
    require(0 <= start < end <= LIMIT and -LIMIT < shift < LIMIT, "invalid window or shift")
    require(1 <= budget_mib <= 1024 and page > 0 and MIB % page == 0, "invalid budget or page size")
    index, sizes = physical_map(before, shift, prefix, page)
    reads = successful_reads(trace, start, end)
    budget = budget_mib * MIB
    rows = []
    for path, offset in first_touches(reads, index, page, budget // page):
        # Preserve first-touch priority for a smaller budget supplied to
        # advise.c. Only combine consecutive pages in that same order.
        if rows and rows[-1][0] == path and rows[-1][2] == offset:
            rows[-1][2] += page
        else:
            rows.append([path, offset, offset + page])

    output = bytearray()
    files = set()
    requested = aligned = count = 0
    for path, offset, stop in rows:
        length = min(stop, sizes[path]) - offset
        line = f"{path}\t{offset}\t{length}\n".encode("ascii")
        if count >= MAX_ROWS or len(output) + len(line) > MAX_INPUT:
            break
        output.extend(line)
        files.add(path)
        count += 1
        aligned += stop - offset
        requested += length
    return bytes(output), dict(files=len(files), ranges=count, successful_reads=len(reads),
                               page_bytes=page, requested_bytes=requested, aligned_bytes=aligned,
                               budget_bytes=budget, advise_input_truncated=count < len(rows))


class PrivateParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid range arguments. See --help.\n")


def main():
    parser = PrivateParser(description=__doc__)
    parser.add_argument("--trace", required=True)
    parser.add_argument("--before", required=True)
    parser.add_argument("--start", type=int, required=True, help="inclusive request start in ns")
    parser.add_argument("--end", type=int, required=True, help="exclusive request start in ns")
    parser.add_argument("--shift", type=int, default=0, help="signed bytes added to extent addresses")
    parser.add_argument("--budget-mib", type=int, default=1024, help="page-aligned limit, 1 to 1024 MiB")
    parser.add_argument("--prefix", default="", help="optional extent subdirectory matching the advice root")
    args = parser.parse_args()
    try:
        with open(args.trace, encoding="ascii", newline="") as trace, \
                open(args.before, encoding="utf-8", errors="surrogateescape") as before:
            output, stats = plan(trace, before, args.start, args.end, args.shift, args.budget_mib, args.prefix)
        print(json.dumps(stats, sort_keys=True), file=sys.stderr)
        if not output:
            return 1
        sys.stdout.buffer.write(output)
        sys.stdout.buffer.flush()
    except (OSError, ValueError, csv.Error):
        print('{"error":"Cannot create archive advice plan"}', file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
