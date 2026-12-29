#!/usr/bin/env python3
"""Collect numeric evidence from a completed comparison, excluding logs and local paths."""
import argparse
import gzip
from hashlib import sha256
import json
from pathlib import Path
import re
import tempfile

from collect import ENGINES, SIDES, collect, read, require
from density import SETTINGS


def abi(path, engine):
    pattern = (engine.capitalize() + r" C ABI tests passed \(\d+ policies, \d+ block sizes, "
               r"(\d+) randomized writes, (\d+) injected decoder errors, (\d+) digest tamper cases\)\.")
    matches = re.findall(pattern, path.read_text())
    require(len(matches) == 1 and all(int(value) for value in matches[0]), "missing ABI checks")
    return dict(zip(("abi_edits", "decoder_errors", "digest_errors"), map(int, matches[0])))


def fallback(path):
    pattern = r"Verified failed-encoding recovery in (\d+) configurations \((\d+) reopens\)\."
    matches = re.findall(pattern, path.read_text())
    require(len(matches) == 1, "missing fallback checks")
    configurations, reopens = map(int, matches[0])
    require(configurations in range(2, 11, 2) and reopens == 13 * configurations,
            "incomplete failed-encoding recovery checks")
    return dict(fallback_configs=configurations, fallback_reopens=reopens)


def read_ranges(path, configs):
    pattern = r"Verified (\d+) read ranges and (\d+) rejected reads in (\d+) configurations\."
    matches = re.findall(pattern, path.read_text())
    require(len(matches) == 1, "missing range checks")
    ranges, errors, total = map(int, matches[0])
    require(total == configs * 3 and ranges == total * 214 and errors == total * 64,
            "incomplete read ranges or missing injected failures")
    return dict(range_configs=total, read_ranges=ranges, rejected_reads=errors)


def guarded_writes(path, configs):
    pattern = r"Verified (\d+) guarded writes, (\d+) rollbacks and (\d+) reopens in (\d+) configurations\."
    matches = re.findall(pattern, path.read_text())
    require(len(matches) == 1, "missing guarded writes")
    writes, aborts, reopens, total = map(int, matches[0])
    # Three block sizes per codec/sharing pair, plus raw with and without sharing.
    require(total == (configs + 2) * 3 and writes == total * 56 and aborts == total * 6
            and reopens == total * 7, "incomplete guarded write coverage")
    return dict(write_configs=total, guarded_writes=writes, aborted_writes=aborts, write_reopens=reopens)


def reuse_checks(path, configs):
    pattern = (r"Verified (\d+) reuse comparisons, (\d+) rejected candidates and (\d+) tasks "
               r"in (\d+) configurations\.")
    matches = re.findall(pattern, path.read_text())
    require(len(matches) == 1, "missing reuse checks")
    compared, rejected, tasks, total = map(int, matches[0])
    # Four injected failures on each sharing-enabled configuration.
    require(total == configs * 3 and rejected == total * 2 and compared == total * 14 + rejected
            and tasks == total, "incomplete reuse checks")
    return dict(reuse_configs=total, reuse_images=compared, rejected_candidates=rejected, task_checks=tasks)


def checks(folder):
    require((folder / "passed.txt").read_text().strip() == "Passed SmartDisk checks (mounted=1, stress=1).",
            "requires a completed mounted stress run")
    results = dict(interop=read(folder, "interop.json"), ejection=read(folder, "ejection.json"))
    for name in ENGINES:
        events = read(folder, name + "-faults.jsonl", True)
        require(events[0]["event"] == "start" and events[-1]["event"] == "pass", "incomplete fault run")
        report = {suite: read(folder, name + "-" + suite + ".json")
                  for suite in ("io", "life", "data", "files", "portable", "transactions", "large",
                                "commands", "languages", "cargo-edits")}
        report["faults"] = events[-1]
        report["fault_events"] = events[:-1]
        report["abi"] = abi(folder / (name + "-build.log"), name)
        report["fallback"] = fallback(folder / (name + "-direct.log"))
        report["ranges"] = read_ranges(folder / (name + "-direct.log"), report["fallback"]["fallback_configs"])
        report["guarded"] = guarded_writes(folder / (name + "-direct.log"), report["fallback"]["fallback_configs"])
        report["reuse"] = reuse_checks(folder / (name + "-direct.log"), report["fallback"]["fallback_configs"])
        success = "Verified two mounted storage policies and three selected files after remount."
        require((folder / (name + "-copy.log")).read_text().count(success) == 1,
                "missing mounted copy verification")
        report["rule_copy"] = dict(verified=True, policies=2, selected=3)
        results[name] = report
    return results


def encode(data):
    text = json.dumps(data, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    require(not re.search(r"(/Users/|/private/|/tmp/|/var/folders/|file://|/Volumes/|@|https?://)",
                          text, re.I), "inspect machine-specific data before archiving")
    return text.encode("utf8") + b"\n"


def package(args, destination):
    evidence = checks(args.checks)
    if args.replay:
        require(re.fullmatch(r"[a-zA-Z0-9_-]+\.json", args.replay), "supply a replay filename")
        evidence["replay"] = read(args.runs, args.replay)
    trials = []
    for trial in range(1, args.rounds + 1):
        for side in SIDES:
            record = read(args.runs, f"{args.project}-{trial}-{side}.json")
            require((record["config"] or dict(engine="native"))["engine"] == side,
                    "incorrectly labeled project benchmark")
            trials.append(record)
    alternatives = {}
    for prefix, count in ((args.feedback, args.feedback_rounds), (args.split, args.split_rounds)):
        for i in range(1, count + 1):
            for side in SIDES:
                record = read(args.runs, f"{prefix}-{i}-{side}.json")
                require((record["config"] or dict(engine="native"))["engine"] == side,
                        "incorrectly labeled experiment")
                alternatives.setdefault(record["layout"], []).append(record)
    field_trials = []
    for run in args.active:
        require(Path(run).name == run and run.endswith(".json"), "supply a trial filename")
        field_trials.append(read(args.runs, run))
    files = {
        "checks.json": evidence, "project.json": trials,
        "experiments.json": alternatives,
        "density.json": dict(sample=read(args.runs, "density.json"), active=field_trials,
                             mounted=[read(args.runs, f"dense-{engine}-{codec}-{block}.json")
                                      for codec, block in SETTINGS for engine in ENGINES]),
        "gui.json": read(args.runs, "gui.json"),
        "types.json": read(args.runs, "types.json"),
        "corpus.json": {engine: read(args.runs, "corpus-" + engine + ".json") for engine in ENGINES},
        "scale.json": read(args.runs, "scale.json"),
        "allocations.json": read(args.runs, args.allocations),
        "builds.json": read(args.runs, args.builds),
        "unshared.json": read(args.runs, args.unshared),
        "data.json": read(args.runs, args.data),
        "media.json": read(args.runs, "media.json"),
        "toolchains.json": read(args.runs, "toolchains.json"),
    }
    if args.performance:
        import performance
        files["performance.json"] = performance.package(args.runs, args.performance)
    if args.go_tools:
        require(len(args.go_tools) == len(set(args.go_tools))
                and all(re.fullmatch(r"[a-zA-Z0-9_-]+\.json", name) for name in args.go_tools),
                "expected distinct Go toolchain filenames")
        files["gotools.json"] = [read(args.runs, name) for name in args.go_tools]
    if args.native_cargo or args.native_go or args.native_edit:
        names = [*args.native_cargo, args.native_go, args.native_edit]
        require(args.native_cargo and len(names) == len(set(names)) and
                all(name and re.fullmatch(r"[a-zA-Z0-9_-]+\.json", name) for name in names),
                "supply distinct native Cargo, Go and single-edit filenames")
        files["native.json"] = dict(cargo=[read(args.runs, name) for name in args.native_cargo],
                                    go=read(args.runs, args.native_go), edit=read(args.runs, args.native_edit))
    if args.live:
        require(len(set(args.live)) == len(args.live) and
                all(re.fullmatch(r"[a-zA-Z0-9_-]+\.json", name) for name in args.live),
                "expected distinct live read filenames")
        files["live.json"] = [read(args.runs, name) for name in args.live]
    for name, data in files.items():
        (destination / (name + ".gz")).write_bytes(gzip.compress(encode(data), mtime=0))
    lines = read(args.runs, args.engines, True)
    (destination / "engines.jsonl.gz").write_bytes(gzip.compress(b"".join(map(encode, lines)), mtime=0))
    collect(destination)
    listing = sorted(destination.glob("*.gz"))
    hashes = "".join(sha256(p.read_bytes()).hexdigest() + "  " + p.name + "\n" for p in listing)
    (destination / "SHA256SUMS").write_text(hashes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=Path, required=True, help="directory of successful JSON reports")
    parser.add_argument("--checks", type=Path, required=True, help="evidence folder printed by scripts/check.sh")
    parser.add_argument("--output", type=Path, required=True, help="new destination folder")
    parser.add_argument("--engines", default="engines.jsonl")
    parser.add_argument("--allocations", default="allocations.json")
    parser.add_argument("--project", default="project", help="prefix for project-1-native.json etc.")
    parser.add_argument("--active", action="append", default=[], help="additional project run with a denser codec")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--feedback", default="feedback")
    parser.add_argument("--feedback-rounds", type=int, default=3)
    parser.add_argument("--split", default="split")
    parser.add_argument("--split-rounds", type=int, default=1)
    parser.add_argument("--builds", default="builds.json")
    parser.add_argument("--unshared", default="unshared.json")
    parser.add_argument("--data", default="data.json")
    parser.add_argument("--performance", help="optimization run plan filename under --runs")
    parser.add_argument("--go-tools", action="append", help="Go toolchain cache experiment under --runs, preset first")
    parser.add_argument("--native-cargo", action="append", default=[], help="one-time APFS Cargo trial")
    parser.add_argument("--native-go", help="one-time APFS Go comparison")
    parser.add_argument("--native-edit", help="single-byte edit to a natively compressed file")
    parser.add_argument("--replay", help="mounted codec regression evidence filename under --runs")
    parser.add_argument("--live", action="append", help="verified live read trial filename under --runs")
    args = parser.parse_args()
    if args.output.exists() or min(args.rounds, args.feedback_rounds, args.split_rounds) < 1:
        parser.error("choose a new output directory and positive trial count")
    with tempfile.TemporaryDirectory(dir=args.output.parent) as temporary:
        destination = Path(temporary) / "results"
        destination.mkdir()
        package(args, destination)
        destination.rename(args.output)


if __name__ == "__main__":
    main()
