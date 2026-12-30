"""Assemble the reviewed measurement suite from private trial files without copying any logs."""
import argparse
import gzip
import json
from pathlib import Path

import measured
import archive
import panels
import experiments
import publish
import workload_panels


def assemble(root, checks, status):
    raw = measured.read(root, "toolchains")
    tools = raw["engines"]
    archives = measured.identity(raw)
    measured.require(publish.run_identity(measured.read(root, "active-joint")) == publish.REPEAT,
                     "dashboard repeat settings differ from the verified comparison")
    result = measured.load(root)
    measured.require(not result["warnings"], "one or more captures failed validation")
    data = {key:status[key] for key in ("time", "stage", "current", "activity")}
    data.update(live=False, follow=True, tables=result["tables"],
                extra=panels.native(root) + panels.payloads(root), file_choices=panels.file_choices(root),
                results=panels.profile(measured.read(root, "profileB-analysis")),
                joint=measured.joint(root, archives, tools),
                day=measured.day(root, archives, tools),
                media=workload_panels.media(root, archives),
                churn=workload_panels.churn(root, archives),
                safety=panels.safety(root, checks, archives),
                experiments=experiments.compare(root, archives, experiments.TRIALS + experiments.CHECKPOINT)
                            + experiments.repeat_journal(root, archives),
                operations=measured.operations(root))
    # This report must correspond to the original, reviewed baseline.
    publish.render(data)
    return data


def save(data, output):
    payload = archive.encode(data)
    with output.open("xb") as f:
        f.write(gzip.compress(payload, mtime=0))
    measured.require(publish.load_snapshot(output) == data, "snapshot round trip failed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path, help="private folder with all captures")
    parser.add_argument("checks", type=Path, help="successful mounted stress evidence")
    parser.add_argument("status", type=Path, help="reviewed time and stage, current and activity strings")
    parser.add_argument("destination", type=Path, help="a new .json.gz file")
    args = parser.parse_args()
    if not args.destination.name.endswith(".json.gz"):
        parser.error("choose a new .json.gz destination")
    report = assemble(args.runs, args.checks, json.loads(args.status.read_text(encoding="utf-8")))
    save(report, args.destination)
