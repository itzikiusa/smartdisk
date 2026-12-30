"""Join SQLite COMMIT and xSync events, checking lifetime counters for a single mount."""
import argparse
from collections import defaultdict
import csv
import json
from math import ceil
from pathlib import Path
from statistics import median

HEADER = "start_ns,op,file,source,dirty_bytes,error,elapsed_ns,flags,commit_start_ns".split(",")
SOURCES = ("auto", "sync", "checkpoint", "other")
FILES = ("wal", "main", "other")


def check(condition, message):
    if not condition:
        raise ValueError(message)


def read(stream):
    reader = csv.DictReader(stream, strict=True)
    check(reader.fieldnames == HEADER, "bad trace header")
    commits, syncs = {}, defaultdict(list)
    for row in reader:
        check(None not in row and None not in row.values(), "missing or extra fields")
        for field in ("start_ns", "dirty_bytes", "error", "elapsed_ns", "flags", "commit_start_ns"):
            check(row[field].isascii() and row[field].isdecimal() and len(row[field]) <= 20,
                  "invalid trace integer")
            row[field] = int(row[field])
        key = row["commit_start_ns"]
        check(row["error"] == 0 and row["source"] in SOURCES and row["file"] in FILES, "failed barrier")
        if row["op"] == "commit":
            check(key == row["start_ns"] > 0 and key not in commits and row["file"] == "other"
                  and not row["flags"], "invalid commit")
            commits[key] = row
        else:
            check(row["op"] == "sync" and (key or not row["dirty_bytes"]), "invalid sync")
            if key:
                syncs[key].append(row)
    for key, group in syncs.items():
        check(key in commits, "sync has no matching commit")
        c = commits[key]
        last = key
        for sync in sorted(group, key=lambda row: row["start_ns"]):
            check(sync["source"] == c["source"] and sync["dirty_bytes"] == c["dirty_bytes"]
                  and last <= sync["start_ns"], "mismatched or overlapping sync")
            last = sync["start_ns"] + sync["elapsed_ns"]
        check(last <= key + c["elapsed_ns"], "sync outlasts commit")
    return [dict(c, syncs=syncs[t]) for t, c in sorted(commits.items()) if c["dirty_bytes"]]


def summarize(rows):
    times = sorted(r["elapsed_ns"] for r in rows)
    syncs = [s for r in rows for s in r["syncs"]]
    kinds = {file: sum(s["elapsed_ns"] for s in syncs if s["file"] == file) for file in FILES}
    return dict(commits=len(rows), dirty_bytes=sum(r["dirty_bytes"] for r in rows), commit_ns=sum(times),
                median_ns=median(times) if times else None, p95_ns=times[ceil(len(times)*0.95)-1] if times else None,
                syncs=len(syncs), sync_ns=sum(kinds.values()), by_file_ns=kinds)


def report(stream, data):
    check(data["verified"] is True, "unverified run")
    rows = read(stream)
    out = []
    for p in data["phases"]:
        m = p["metrics"]
        start = p["first_commit"]
        stop = start + m["commits"]
        check(p["verified"] is True and not m["errors"] and 0 <= start <= stop <= len(rows),
              "invalid commit range")
        batch = rows[start:stop]
        total = summarize(batch)
        check(total["dirty_bytes"] == m["written_bytes"] and total["sync_ns"] <= total["commit_ns"]
              <= m["commit_ns"] and all(p["checkpoint_start"] <= r["start_ns"] and
              r["start_ns"] + r["elapsed_ns"] <= p["checkpoint_end"] for r in batch),
              "barriers do not match captured counters")
        out.append(dict(phase=p["phase"], totals=total, by_source={
            key: summarize([r for r in batch if r["source"] == key]) for key in SOURCES}))
    return dict(verified=True, phases=out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    folder = parser.parse_args().capture
    with (folder / "raw/barriers.csv").open(encoding="ascii", newline="") as f:
        print(json.dumps(report(f, json.loads((folder / "phases.json").read_text())), allow_nan=False))
