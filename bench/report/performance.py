"""Validate the optimization runs independently of the default workload table."""
import argparse
import json
from pathlib import Path
import re

from collect import ROOT, SIDES, projects, require
import paired_builds
import read_tuning
import tuning
import worktree_storage
import workflows


def package(directory, plan):
    """Resolve only flat filenames in a local run plan. Embed the records, never their paths."""
    def record(name):
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*\.json", name), "expected a report filename")
        path = directory / name
        require(path.is_file() and not path.is_symlink(), "expected a local report")
        return json.loads(path.read_text())

    plan = record(plan)
    base = plan["baseline"]
    base["runs"] = [record(name) for name in base["runs"]]
    for group in [*plan["tuning"]["groups"], *plan.get("read_tuning", [])]:
        for case in group["cases"]:
            case["runs"] = [record(name) for name in case["runs"]]
    for run in plan["paired"]["runs"]:
        run["record"] = record(run["record"])
    for group in plan["trees"]["groups"]:
        group["runs"] = [record(name) for name in group["runs"]]
    def command(item):
        if isinstance(item, str):
            return record(item)
        require(set(item) == {"record", "label"}, "expected a command trial and label")
        tuning.title(item["label"])
        trial = record(item["record"])
        require("variant" not in trial, "command trial already labeled")
        return dict(trial, variant=item["label"])

    plan["commands"] = [command(item) for item in plan.get("commands", [])]
    return plan


def original_builds(baseline, project, archives):
    """Pin the earlier archives separately. Never pool them with current runs."""
    require(re.fullmatch("[0-9a-f]{40}", baseline["commit"]), "missing original implementation")
    initial = baseline.get("engine_builds", archives)
    require(set(initial) == set(archives) == {"rust", "blood"}
            and all(re.fullmatch(r"[0-9a-f]{64}", value) for value in initial.values()),
            "missing original archive identities")
    for run in baseline["runs"]:
        require(all(run[k] == v for k, v in project.items()), "mismatched original build settings")
        if run["config"]:
            c = run["config"]
            require(c["engine"] in initial and c["engine_build"] == initial[c["engine"]],
                    "unexpected original archive")
            require(c["codec"] == "lzbitmap" and c["block_bytes"] == 65536 and c["shared_blocks"],
                    "unexpected original settings")
    return projects(baseline["runs"])


def collect(raw, project, current, archives):
    """Only compare paired workloads and tuning experiments on current archives."""
    baseline = raw["baseline"]
    before = original_builds(baseline, project, archives)
    plan = {k: project[k] for k in ("revision", "rustc", "jobs", "incremental")}

    def check(config):
        if config:
            require(config["engine_build"] == archives[config["engine"]], "unexpected block archive")

    for item in raw["paired"]["runs"]:
        run = item["record"]
        require(all(run[k] == v for k, v in plan.items()), "paired build used a different project")
        for trial in run["trials"].values():
            check(trial["config"])
    for group in raw["tuning"]["groups"]:
        for case in group["cases"]:
            for run in case["runs"]:
                check(run["config"])
    for group in raw["trees"]["groups"]:
        for run in group["runs"]:
            check(run["config"])
            require(all(run[k] == v for k, v in plan.items()), "worktrees use a different project")
    rewrite = tuning.collect(raw["tuning"])
    return dict(before=before, baseline=baseline["commit"], current=current,
                baseline_archives=baseline.get("engine_builds", archives), current_archives=archives,
                commands=workflows.collect(raw.get("commands", []), project, archives),
                paired=paired_builds.collect(raw["paired"]), tuning=rewrite,
                read_tuning=read_tuning.collect(raw.get("read_tuning", []), archives, rewrite),
                trees=worktree_storage.collect(raw["trees"]))


def markdown(data):
    yield "# Faster builds on compressed storage\n"
    yield from workflows.markdown(data)
    yield "## Original and updated storage implementations\n"
    yield (f'The original runs used the storage implementation at `{data["baseline"][:10]}`. '
           "The table compares separate runs on a shared Mac. Host load varied. "
           "Use the alternating edits below to compare changes under similar load.\n")
    if data.get("baseline_archives") != data.get("current_archives"):
        yield ("The original builds predate the fix for rejected compression candidates. "
               "The alternating builds and tuning trials all use the updated engines. "
               "Only the historical table uses the earlier binaries.\n")
        yield "| Engine | Original archive SHA-256 | Updated archive SHA-256 |"
        yield "| --- | --- | --- |"
        for engine in sorted(data["current_archives"]):
            yield (f'| {engine.capitalize()} | `{data["baseline_archives"][engine]}` | '
                   f'`{data["current_archives"][engine]}` |')
        yield ""
    yield "| Version | Storage | Clean build | Edited build | No changes after edit | After tests |"
    yield "| --- | --- | ---: | ---: | ---: | ---: |"
    for group, label in (("before", "Original"), ("current", "Updated")):
        for side in SIDES:
            row = data[group][side]
            t = row["timings_ms"]
            s = row["stages"]["tested"]
            n = s["physical_bytes"] if side != "native" else s.get("apfs_unique_bytes")
            size = f"{n/1e9:.2f} GB" if n is not None else "Unmeasured¹"
            name = "Native APFS" if side == "native" else side.capitalize()
            yield (f'| {label} | {name} | {t["cold"]/1000:.2f} s | {t["edit"]/1000:.2f} s | '
                   f'{t["warm"]/1000:.3f} s | {size} |')
    yield ""
    yield "¹ The first runs predate the APFS clone inventory. Native file totals would double count shared blocks.\n"
    for module in (paired_builds, worktree_storage, read_tuning, tuning):
        yield from module.markdown(data)
        yield ""


if __name__ == "__main__":
    from render import load

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ROOT / "bench/results")
    args = parser.parse_args()
    print("\n".join(markdown(load(args.input)["performance"])).rstrip())
