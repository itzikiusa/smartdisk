"""Reconcile an isolated edit capture and compare cold read-cache policies."""
import argparse
from bisect import bisect_left
import csv
import json
from pathlib import Path
import re
import subprocess
import sys

import attribute
import timeline


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def reconcile(trace, phases):
    """Find complete checkpoint intervals enclosing each command using independent totals."""
    with trace.open() as stream:
        reader = csv.reader(stream, strict=True)
        check(next(reader, []) == attribute.HEADER, "unexpected trace schema")
        requests = []
        for stamp, op, _address, count, error, _elapsed in reader:
            check(op in ("R", "W") and int(error) == 0 and int(count) > 0, "unexpected failed request")
            requests.append((int(stamp), op, int(count)))
    requests.sort(key=lambda r: r[0])
    times = [r[0] for r in requests]
    prefix = [(0, 0, 0)]
    for _, op, length in requests:
        count, rd, wr = prefix[-1]
        prefix.append((count + (op == "R"), rd + (length if op == "R" else 0),
                       wr + (length if op == "W" else 0)))
    previous = 0
    for p in phases:
        left = bisect_left(times, p.get("total_start", p["start"]))
        right = bisect_left(times, p["end"])
        m = p["metrics"]
        total = m["reads"] + m["writes"]
        want = m["reads"], m["read_bytes"], m["written_bytes"]
        # A post-Cargo checkpoint can flush asynchronous writes. Allow activity
        # between the first checkpoint response and launching the child too.
        # Earliest matching end leaves the widest possible next interval.
        for i in range(max(previous, right - total), min(left, len(times) - total) + 1):
            if tuple(b - a for a, b in zip(prefix[i], prefix[i + total])) == want:
                previous = i + total
                break
        else:
            raise ValueError("no complete request interval matches the checkpoint counters")


def replay_rows(executable, trace, start, end, requests):
    output = subprocess.run([executable, trace, str(start), str(end)], check=True,
                            text=True, stdout=subprocess.PIPE).stdout
    rows = []
    for line in csv.DictReader(output.splitlines()):
        row = {k: v if k in ("read_policy", "write_policy") else int(v) for k, v in line.items()}
        check(all(value >= 0 for value in row.values() if isinstance(value, int)), "negative replay result")
        check(row["errors"] == 0 and all(row[k] == requests[k] for k in ("reads", "writes", "read_bytes"))
              and row["write_bytes"] == requests["written_bytes"]
              and row["read_ns"] == requests["read_elapsed_ns"], "replay totals differ from trace")
        check(row["reads"] == row["full_hit_reads"] + row["partial_hit_reads"] + row["full_miss_reads"]
              and row["hit_bytes"] == row["full_hit_bytes"] + row["partial_hit_bytes"]
              and row["read_bytes"] == row["hit_bytes"] + row["miss_bytes"]
              and row["avoided_ns"] <= row["read_ns"], "replay violates accounting")
        rows.append(row)
    keys = [(r["capacity_bytes"], r["line_bytes"], r["ways"], r["read_policy"], r["write_policy"]) for r in rows]
    check(len(set(keys)) == len(keys) == 1321 and keys[0] == (0, 0, 0, "none", "invalidate")
          and rows[0]["hit_bytes"] == 0, "incomplete replay")
    return rows


def analyze(folder, replay, shift=0):
    data = json.loads((folder / "phases.json").read_text())
    check(data["verified"] is True, "capture not verified")
    trace = folder / "raw/requests.csv"
    reconcile(trace, data["phases"])
    before = folder / "before.tsv"
    results = []
    for p in data["phases"]:
        name = p["phase"]
        if not re.fullmatch("edit-[0-5]|restore", name):
            continue
        check(p["verified"] is True and p["metrics"]["errors"] == 0, "failed phase")
        start, end = p["start"], p["end"]
        after = folder / ("after.tsv" if name == "restore" else name + ".tsv")
        with trace.open() as stream, (folder / (name + ".csv")).open() as tools:
            times = timeline.summarize(tools, stream, start, end)
        with trace.open() as stream, before.open() as old, after.open() as new:
            files = attribute.analyze(stream, old, new, start, end, shift)
        req = times["requests"]
        check(times["sampled_ns"] >= 0.95 * (end - start) and times["max_gap_ns"] <= 100_000_000,
              "too few samples, a gap over 100 ms or incorrect clock")
        check(not req["errors"] and req["requests"] > 0
              and req["read_bytes"] == files["R"]["bytes"]
              and req["written_bytes"] == files["W"]["bytes"], "profile totals differ")
        # The command window excludes the filesystem flushes after Cargo exits.
        for key in ("reads", "writes", "read_bytes", "written_bytes"):
            check(req[key] <= p["metrics"][key], "requests exceed checkpoint counters")
        configs = replay_rows(replay, trace, start, end, req)
        best = []
        for mib in (0, 16, 64, 256, 1024):
            eligible = (r for r in configs if r["capacity_bytes"] <= mib * 2**20)
            best.append(max(eligible, key=lambda r: (r["avoided_ns"], -r["extra_read_bytes"],
                                                       -r["capacity_bytes"], r["hit_bytes"])))
        results.append(dict(phase=name, seconds=p["seconds"], metrics=p["metrics"], times=times,
                            files=files, candidates=len(configs)-1, best=best,
                            total_seconds=p.get("total_seconds", p["seconds"]), advice=p.get("advice")))
        before = after
    check(len(results) >= 2 and [r["phase"] for r in results] ==
          [f"edit-{i}" for i in range(len(results) - 1)] + ["restore"], "incomplete edit set")
    return dict(verified=True, reconciled=True, config=data["config"], helper=data["helper"], results=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--replay", type=Path, required=True)
    parser.add_argument("--shift", type=int, default=0)
    args = parser.parse_args()
    report = analyze(args.directory, args.replay, args.shift)
    json.dump(report, sys.stdout, allow_nan=False, indent=2)
