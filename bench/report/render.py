#!/usr/bin/env python3
"""Validate archived evidence and produce an offline HTML report."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re

from collect import ROOT, collect, require


HERE = Path(__file__).resolve().parent


def load(folder):
    manifest = (folder / "SHA256SUMS").read_text().splitlines()
    seen = set()
    for line in manifest:
        digest, name = line.split("  ")
        require(re.fullmatch(r"[a-z]+\.jsonl?\.gz", name) and name not in seen, "unexpected evidence name")
        seen.add(name)
        path = folder / name
        require(not path.is_symlink() and sha256(path.read_bytes()).hexdigest() == digest,
                "evidence checksum mismatch")
    required = {name + ".json.gz" for name in ("checks", "project", "corpus", "allocations",
                                                "builds", "data", "media", "toolchains", "scale", "experiments",
                                                "density", "types", "gui", "unshared")}
    if (folder / "performance.json.gz").exists():
        required.add("performance.json.gz")
    if (folder / "live.json.gz").exists():
        required.add("live.json.gz")
    if (folder / "gotools.json.gz").exists():
        required.add("gotools.json.gz")
    if (folder / "native.json.gz").exists():
        required.add("native.json.gz")
    require(seen == required | {"engines.jsonl.gz"}, "missing evidence")
    require(not any((folder / name[:-3]).exists() for name in seen), "unexpected uncompressed override")
    return collect(folder)


def render(report):
    template = (HERE / "index.html").read_text()
    for name in ("styles.css", "charts.js", "density.js", "typesweep.js", "experiments.js",
                 "mix.js", "sharing.js", "performance.js", "live_read.js"):
        template = template.replace("{{" + name + "}}", (HERE / name).read_text())
    data = json.dumps(report, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return template.replace("{{results}}", data.replace("<", "\\u003c").replace("&", "\\u0026"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ROOT / "bench/results")
    parser.add_argument("--output", type=Path, default=ROOT / ".build/SmartDisk-comparison.html")
    args = parser.parse_args()
    page = render(load(args.input))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf8") as stream:
        stream.write(page)
    print(args.output)


if __name__ == "__main__":
    main()
