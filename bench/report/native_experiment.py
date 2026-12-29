"""Combine the independent APFS copy measurements on one Mac."""
import native_comparison
from tuning import duration, integer, matches, require


STAGES = {"opened": "Open for reading", "mapped": "Memory mapped", "read": "Fully read",
          "writable": "Open for writing", "edited": "One byte written and synced", "reopened": "Reopened"}


def edit_probe(record):
    require(record["verified"] is True and integer(record["schema"]) and record["schema"] == 1
            and integer(record["edit_bytes"]) and record["edit_bytes"] == 1
            and integer(record["checked_bytes"], 4096) and record["checked_bytes"] <= 32 << 20
            and matches("[a-f0-9]{64}", record["source_sha256"]) and duration(record["edit_ms"])
            and set(record["states"]) == STAGES.keys(), "incomplete APFS edit probe")
    states = []
    for stage, label in STAGES.items():
        row = record["states"][stage]
        require(set(row) == {"allocated_bytes", "compressed", "logical_bytes"}
                and type(row["compressed"]) is bool and integer(row["allocated_bytes"])
                and integer(row["logical_bytes"]) and row["logical_bytes"] == record["checked_bytes"],
                "inconsistent APFS edit measurements")
        states.append(dict(label=label, **row))
    require(states[0]["compressed"], "input was never compressed")
    return dict(states=states, edit_ms=record["edit_ms"])


def collect(data, host, project):
    go, cargo, edit = data["go"], data["cargo"], data["edit"]
    require(go["os"] == edit["os"] == host["macos"] and go["machine"] == edit["machine"] == host["machine"]
            and all(s["machine"] == host["machine"] and s["system"] == host["macos"]
                    and s["revision"] == project["revision"] and s["jobs"] == project["jobs"] for s in cargo),
            "one-time APFS trials use a different host, project or compiler job count")
    measurements = native_comparison.collect(cargo, go)
    measurements["edit"] = edit_probe(edit)
    return measurements


def markdown(result):
    yield from native_comparison.markdown(result)
    yield "### Editing a library on APFS"
    yield ""
    yield ("The [read and write probe](../bench/real/native_edit.py) mapped a copy of a Rust library, "
           "compared every byte, changed one byte, synced, closed and reopened it. The original matched "
           "again. The edited file differed by exactly the intended byte.")
    yield ""
    yield "| Stage | File MB | Allocated MB | APFS compressed flag |"
    yield "| --- | ---: | ---: | --- |"
    for row in result["edit"]["states"]:
        flag = "Yes" if row["compressed"] else "No"
        yield (f'| {row["label"]} | {row["logical_bytes"] / 1e6:.3f} | '
               f'{row["allocated_bytes"] / 1e6:.3f} | {flag} |')
    yield ""
