"""Render one self-contained HTML file from reviewed aggregate SmartDisk measurements."""
import argparse
from datetime import timedelta
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time


HERE = Path(__file__).resolve().parent
# The introductory examples and the explanatory text refer to these four
# sections. Review that text alongside any change to the reference results.
REFERENCE = "ed1feaa0b32a205f4a47cb613671733049e161ae8ff2c01f3b58a13249e21cd7"
REPEAT = "bca5414738ff3931f7f82393ec990106faaa1529f023395ac201ce24b9101aa7"
LAYOUT = {"native": "Native APFS", "rust-lzmesh": "Rust · LZMesh", "blood-lzmesh": "Blood · LZMesh",
          "blood-lzbitmap": "Blood · LZBitmap", "rust-lzbitmap": "Rust · LZBitmap"}
PHASE = {"cold": "First build", "unchanged": "Cache check", "edit": "Edit",
         "warm": "Unchanged build", "restore": "Restoration"}
CORE = (
    "15 retained Otto checkouts", "Space and CPU across 15 checkouts",
    "Six matched edits per engine · interleaved", "Six matched edits per engine · consecutive",
    "One Otto checkout across three runs", "Retained space and helper cost for one checkout",
    "Go standard library and tools across six rotations", "Executable placement · matched tag edits",
    "Rust and Blood implementation size", "Building the block engine", "Desktop app at launch and idle"
)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def progress(lines):
    """Parse counts only. Never echo log lines, including errors or unknown paths."""
    counts = dict.fromkeys(PHASE, 0)
    samples = {k: {"cold": [], "edit": [], "warm": []} for k in LAYOUT}
    pending = None
    layout = "native"
    current = "Preparing the checkouts"
    hashes = rechecks = verified = 0
    for line in lines:
        words = line.split()
        if len(words) < 2:
            continue
        event, value = words[:2]
        if event in LAYOUT and value in PHASE:
            layout = event
            current = PHASE[value] + " · " + LAYOUT[layout]
            pending = value
        elif event in PHASE and re.fullmatch(r"\d+(?:\.\d+)?", value):
            counts[event] += 1
            if pending == event and event in samples[layout] and 0 < float(value) < 86400:
                samples[layout][event].append(float(value))
            pending = None
            if event == "restore" and counts[event] == 5:
                current = "Checking complete build trees"
        elif event in ("readback", "reread", "last_verify", "remount", "verify") and value == "0":
            hashes += event == "readback"
            rechecks += event == "reread"
            verified += event == "last_verify"
            current = "Reopening and checking all outputs"
        elif event == "Failed":
            current = "Trial stopped for inspection"
    return {"phase": current, "layout": layout, "cold": counts["cold"], "edits": counts["edit"],
            "hits": counts["warm"], "restores": counts["restore"],
            "hashes": hashes, "rechecks": rechecks, "verified": verified,
            "samples": {LAYOUT[k]: sample for k, sample in samples.items()}}


def reference_digest(data):
    fields = {k: data[k] for k in ("tables", "results", "extra", "operations")}
    encoded = json.dumps(fields, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(encoded).hexdigest()


def run_identity(record):
    """Bind a repeat to the same revision, machine class, tools and storage configurations."""
    keys = ("system", "machine", "rustc", "revision", "helpers", "jobs", "incremental",
            "keep_debug_info", "edit_mode", "edit_order", "edits", "schema")
    fields = {key: record[key] for key in keys}
    fields["storage"] = {name: r["config"] for name, r in record["trials"].items()}
    return hashlib.sha256(json.dumps(fields, allow_nan=False, sort_keys=True).encode()).hexdigest()


def validate_choices(choices, tables):
    """Every calculator option must agree with its measured file-type table."""
    require(len(choices) == 12 and len(tables) == 2, "incomplete file-type comparison")
    for kib, panel in zip(("128", "64"), tables):
        require(panel["title"] == f"File types · {kib} KiB blocks" and len(panel["columns"]) == 6
                and len(panel["rows"]) == len(choices), "incorrect file-type table")
        for item, displayed in zip(choices, panel["rows"]):
            require(type(item["sample_bytes"]) is int and 0 < item["sample_bytes"] <= 16 * 1024**2
                    and set(item["rows"]) == {"64", "128"}, "invalid file-type sample")
            row = [item["label"]]
            for v in item["rows"][kib]:
                require(set(v) == {"ratio", "encode", "decode"} and
                        all(type(x) in (int, float) and math.isfinite(x) and x > 0 for x in v.values())
                        and v["ratio"] >= 1, "invalid codec measurement")
                row.append(f'{v["ratio"]:.2f}× · {v["encode"]:,.0f} / {v["decode"]:,.0f}')
            require(row == displayed, "calculator differs from file-type table")


def render(data):
    require(type(data["live"]) is bool and math.isfinite(data["time"]) and data["time"] > 0, "bad timestamp")
    require(type(data.get("follow", False)) is bool, "bad refresh mode")
    require(all(isinstance(data[k], str) for k in ("stage", "current", "activity")), "expected status text")
    # The highlights describe this measured suite. Never combine them with
    # a partial or substituted set of evidence.
    require(not data.get("warnings") and tuple(t["title"] for t in data["tables"]) == CORE
            and [len(t["rows"]) for t in data["tables"]] == [3, 3, 6, 4, 4, 3, 3, 8, 2, 4, 2]
            and len(data.get("results", [])) >= 4 and len(data.get("extra", [])) >= 5
            and len(data.get("operations", {}).get("cases", {})) == 2520, "incomplete measurement suite")
    require(reference_digest(data) == REFERENCE, "review the dashboard highlights against the changed results")
    if "file_choices" in data:
        validate_choices(data["file_choices"], data["extra"][3:])
    if data.get("churn"):
        labels = ["Source files", "Rotating logs", "SQLite WAL", "SQLite rollback"]
        rows = data["churn"][0]["rows"]
        require([row[:2] for row in rows] == [[label, engine] for label in labels for engine in ("Rust", "Blood")]
                and all(len(row) == 8 for row in rows), "wrong storage categories")
    if "joint" in data or "day" in data:
        day = data.get("day", [])
        joint = data.get("joint", [])
        require([len(t["rows"]) for t in joint] == [5, 5, 4, 10] and len(day) == 5, "missing matched builds")
        require([row["label"] for row in day] == [row[0] for row in joint[0]["rows"]]
                == [row[0] for row in joint[1]["rows"]] == joint[3]["columns"][1:]
                == ["APFS", *list(LAYOUT.values())[1:]]
                and [r[0] for r in joint[3]["rows"]] == [str(i) for i in range(1, 11)]
                and all(len(r) == 6 for r in joint[3]["rows"]),
                "mismatched build calculator")
        for side, (plan, times, sizes) in enumerate(zip(day, joint[0]["rows"], joint[1]["rows"])):
            require(all(0 < plan[k] < 86400 for k in ("cold", "edit", "warm", "ratio", "total"))
                    and math.isclose(10 * (plan["edit"] + plan["warm"]), plan["total"])
                    and times[1] == f'{plan["cold"]:.2f}' and times[7] == f'{plan["total"]:.2f}'
                    and sizes[4] == f'{plan["ratio"]:.2f}×', "calculator differs from observed session")
            pairs = [r[side+1] for r in joint[3]["rows"]]
            require(all(re.fullmatch(r"\d+\.\d{3} · \d+\.\d{3}", v) for v in pairs), "invalid timing pair")
            for i, key in enumerate(("edit", "warm")):
                mean = sum(float(v.split(" · ")[i]) for v in pairs) / len(pairs)
                require(abs(mean - plan[key]) <= 0.000500001, "calculator mean differs from timing pairs")
            misses = plan.get("slow")
            require(isinstance(misses, list) and len({r["index"] for r in misses}) == len(misses)
                    and (times[4] == f"{10-len(misses)}/10" if side else not misses),
                    "incorrect edit exception count")
            for r in misses:
                require(type(r["index"]) is int and 1 <= r["index"] <= 10
                        and 0 < r["native"] * 1.05 < r["seconds"] < 86400, "unexpected slow edit")
                pair = joint[3]["rows"][r["index"]-1]
                require(pair[1].split()[0] == f'{r["native"]:.3f}'
                        and pair[side+1].split()[0] == f'{r["seconds"]:.3f}', "wrong matched edit")
    for key in ("tables", "results", "joint", "extra", "experiments", "media", "churn", "safety"):
        for item in data.get(key, []):
            require(isinstance(item["title"], str) and isinstance(item["note"], str), "invalid panel")
            if "columns" in item or "rows" in item:
                count = len(item["columns"])
                require(count > 0 and item["rows"] and all(len(row) == count for row in item["rows"]),
                        "incomplete table")
    template = (HERE / "dashboard.html").read_text(encoding="utf-8")
    require(template.count("{{DATA}}") == 1, "expected one data block")
    # JSON appears in an inert script element. The UI inserts strings with textContent.
    payload = json.dumps(data, allow_nan=False, ensure_ascii=False, separators=(",", ":")).replace("<", r"\u003c")
    page = template.replace("{{DATA}}", payload)
    require(not any(s in page for s in ("/Users/", "/private/var", "/var/folders/", "/tmp/", "@gmail", "BEGIN PRIVATE")),
            "unexpected private path or identifier")
    return page.encode("utf-8")


def publish(output, data, expected=None):
    """Create exclusively or refresh an unchanged regular file owned by this user."""
    content = render(data)
    digest = hashlib.sha256(content).hexdigest()
    with tempfile.NamedTemporaryFile(dir=output.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
            if expected is None:
                os.link(temp, output)
            else:
                info = output.lstat()
                require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                        and info.st_nlink == 1 and info.st_size <= 16 * 1024 * 1024
                        and hashlib.sha256(output.read_bytes()).hexdigest() == expected,
                        "report changed outside the publisher")
                now = output.lstat()
                require(os.path.samestat(info, now) and info.st_mtime_ns == now.st_mtime_ns
                        and info.st_ctime_ns == now.st_ctime_ns, "report changed during update")
                os.replace(temp, output)
        finally:
            temp.unlink(missing_ok=True)
    return digest


def load_snapshot(path):
    """Read a reviewed bundle. Compressed snapshots are unpacked only in the publisher."""
    if path.suffix == ".gz":
        with gzip.open(path, "rb") as f:
            content = f.read(8 * 1024**2 + 1)
    else:
        with path.open("rb") as f:
            content = f.read(8 * 1024**2 + 1)
    require(len(content) <= 8 * 1024**2, "oversized snapshot")
    return json.loads(content.decode("utf-8"))


def complete_run(data, record, counts):
    """Refresh the five-way comparison only after validating the new measurement."""
    import measured

    totals = dict(cold=5, edits=50, hits=50, restores=5, hashes=5, rechecks=5, verified=4)
    require(all(counts[k] == v for k, v in totals.items()), "incomplete five-way progress log")
    require(run_identity(record) == REPEAT and record["verified"] is True, "unexpected benchmark or helper")
    archives = {e: record["trials"][e + "-lzmesh"]["config"]["engine_build"] for e in ("rust", "blood")}
    tools = {e: {"executable_sha256": {"smartdisk-volume": v}} for e, v in record["helpers"].items()}
    _, entries = measured.compare_cases(record, archives, tools)
    tables = measured.build_tables(record, entries)
    plans = measured.cost_scenarios(entries)
    eligible = [r for r in plans[1:] if r["ratio"] >= 2 and r["total"] <= 1.05 * plans[0]["total"]]
    best = min(eligible or plans[1:], key=lambda p: p["total"])
    summary = ("The fastest setup meeting both targets was" if eligible else
               "No setup met both targets. The shortest mounted time came from")
    refreshed = dict(data, live=False, follow=True, time=time.time(), joint=tables, day=plans,
                     stage="Verified ten new edits and ten unchanged builds per setup",
                     current=(f'{summary} {best["label"]} at {best["total"]:.2f} seconds '
                              f'and {best["ratio"]:.2f}× compression. Native APFS took {plans[0]["total"]:.2f} seconds.'),
                     activity="The matched edits, active space ratios and daily calculator use this run. "
                              "Other sections retain the reference measurements.")
    refreshed.pop("progress", None)
    render(refreshed)
    return refreshed


def watch_run(path, output, expected, pid, progress_log, result=None):
    """Foreground view of a running five-way trial. No work is scheduled or launched here."""
    require(pid > 1 and pid != os.getpid(), "expected the PID of the benchmark")
    reviewed = load_snapshot(path)
    require(reviewed["live"] is False and not reviewed.get("progress"), "expected a completed reference")
    render(reviewed)
    if expected is not None:
        # A previous repeat may be newer than the packaged snapshot. Retain it
        # across this run and restore its exact bytes if verification fails.
        previous = output.lstat()
        require(stat.S_ISREG(previous.st_mode) and previous.st_uid == os.geteuid()
                and previous.st_nlink == 1 and previous.st_size <= 16 * 1024 * 1024, "unexpected live file")
        content = output.read_bytes()
        require(hashlib.sha256(content).hexdigest() == expected, "report changed outside the publisher")
        if content != render(reviewed):
            payload = content.partition(b'<script type="application/json" id="measurements">')[2]
            last = json.loads(payload.partition(b"</script>")[0])
            require(last["live"] is False and not last.get("progress") and render(last) == content,
                    "expected the last verified report")
            reviewed = last
    if result is not None:
        info = result.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
                and info.st_size == 0, "follow a new empty file redirected from benchmark stdout")
    started = time.monotonic()
    while True:
        data = dict(reviewed)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            if result is None:
                return publish(output, data, expected)
            try:
                now = result.lstat()
                require(os.path.samestat(info, now) and 0 < now.st_size <= 8 * 1024**2,
                        "benchmark output missing or replaced")
                with progress_log.open(encoding="utf-8", errors="replace") as source:
                    counts = progress(source)
                record = load_snapshot(result)
                end = result.lstat()
                require(os.path.samestat(now, end) and end.st_ctime_ns == now.st_ctime_ns,
                        "benchmark output changed during verification")
                updated = complete_run(data, record, counts)
            except Exception:
                # Do not leave interim counters on screen when a run fails validation.
                print(publish(output, data, expected), flush=True)
                raise ValueError("trial did not validate, restored the reviewed snapshot") from None
            return publish(output, updated, expected)
        with progress_log.open(encoding="utf-8", errors="replace") as source:
            stats = progress(source)
        stats["elapsed"] = str(timedelta(seconds=int(time.monotonic() - started)))
        data.update(time=time.time(), live=True, progress=stats, stage="Comparing five Rust build setups",
                    current="The live counters show this run. The tables show the previous verified measurements.",
                    activity="Elapsed time starts when the viewer starts. " +
                             ("The comparison updates after verification." if result is not None else
                              "New results need readback and review."))
        expected = publish(output, data, expected)
        print(expected, flush=True)
        time.sleep(10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="reviewed .json or .json.gz, never raw traces or logs")
    parser.add_argument("output", type=Path)
    parser.add_argument("--replace-sha256", help="previous digest for an in-place update")
    parser.add_argument("--live-pid", type=int, help="follow this running five-way trial until it exits")
    parser.add_argument("--progress-log", type=Path, help="stderr of bench/real/commands.py --compare-active")
    parser.add_argument("--result-json", type=Path, help="fresh benchmark stdout for a verified update")
    args = parser.parse_args()
    if (args.live_pid is None) != (args.progress_log is None):
        parser.error("--live-pid and --progress-log are required together")
    if args.result_json is not None and args.live_pid is None:
        parser.error("--result-json needs --live-pid and --progress-log")
    if args.live_pid is not None:
        print(watch_run(args.snapshot, args.output, args.replace_sha256, args.live_pid, args.progress_log,
                        args.result_json))
    else:
        print(publish(args.output, load_snapshot(args.snapshot), args.replace_sha256))
