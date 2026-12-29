#!/usr/bin/env python3
"""Measure the production engine source and the two local app bundles."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from statistics import median
import subprocess
import sys
import tempfile
import time

from structure import shared_sources, source_stats


ROOT = Path(__file__).resolve().parents[1]


def package_stats(helper):
    app = helper.parents[2]
    files = [p for p in app.rglob("*") if p.is_file()]
    if any(p.is_symlink() for p in files):
        raise ValueError("unexpected bundle link")
    sections = subprocess.check_output(["xcrun", "size", "-m", helper], text=True)
    text = re.findall(r"Section __text: (\d+)", sections)
    if len(text) != 1:
        raise ValueError("expected an individual Apple Silicon build")
    return dict(helper_bytes=helper.stat().st_size, helper_text_bytes=int(text[0]),
                executable_sha256={name: hashlib.sha256((helper.parent / name).read_bytes()).hexdigest()
                                   for name in ("SmartDisk", "smartdisk-volume", "smartdisk-inspect")},
                app_bytes=sum(f.stat().st_size for f in files),
                app_allocated_bytes=sum(f.stat().st_blocks * 512 for f in files),
                icon_bytes=(app / "Contents/Resources/AppIcon.icns").stat().st_size)


def timed_build(name, work, blood, warm):
    env = dict(os.environ, CARGO_TARGET_DIR=str(work / "target"),
               CARGO_BUILD_BUILD_DIR=str(work / "target"), BLOOD_JOBS="2", BLOOD_THREADS="2")
    if name == "rust":
        command = ["cargo", "build", "--offline", "--locked", "-j", "2", "--release"]
        output = work / "target/release/libsmartblocks.a"
    else:
        output = work / "libsmartblocks.a"
        command = [blood, "build", "smartblocks", "--offline", "--release", "--opt", "3",
                   "--emit", "staticlib", "--emit-header", work / "smartblocks.h", "-o", output]
    if not warm:
        source = ROOT / name.capitalize()
        for filename in (("Cargo.toml", "Cargo.lock", "src") if name == "rust" else ("package.blood", "blocks.blood")):
            if (source / filename).is_dir():
                shutil.copytree(source / filename, work / filename)
            else:
                shutil.copyfile(source / filename, work / filename)
    start = time.perf_counter()
    with subprocess.Popen(command, cwd=work, env=env, stdout=subprocess.DEVNULL) as child:
        _, status, usage = os.wait4(child.pid, 0)
        child.returncode = os.waitstatus_to_exitcode(status)
        if child.returncode != 0:
            raise subprocess.CalledProcessError(child.returncode, command)
    elapsed = time.perf_counter() - start
    if not output.stat().st_size:
        raise ValueError("missing library")
    return dict(wall_ms=elapsed * 1000, cpu_ms=1000 * (usage.ru_utime + usage.ru_stime),
                peak_rss_bytes=usage.ru_maxrss)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blood", type=Path, default=Path(os.environ.get("BLOOD", Path.home() / "blood-0.0.26/blood")))
    parser.add_argument("--rounds", type=int, choices=range(2, 25, 2), default=6)
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("requires macOS")
    blood = args.blood.resolve(strict=True)
    reports = {}
    for name in ("rust", "blood"):
        bins = ROOT / ".build" / ("SmartDisk-" + name.capitalize() + ".app") / "Contents/MacOS"
        helper = bins / "smartdisk-volume"
        archive = ROOT / ".build" / name / "libsmartblocks.a"
        revision = hashlib.sha256(archive.read_bytes()).hexdigest()
        identity = subprocess.check_output([helper, "--version"], text=True).split()
        if identity[-2:] != [name, revision]:
            raise ValueError("bundled helper differs from engine archive")
        compiler = subprocess.check_output([blood if name == "blood" else "rustc", "--version"], text=True).strip()
        reports[name] = dict(**source_stats(name), **package_stats(helper), archive_bytes=archive.stat().st_size,
                             archive_sha256=revision, compiler=compiler, fresh=[], unchanged=[])
    for i in range(args.rounds):
        order = ("rust", "blood") if i % 2 else ("blood", "rust")
        for name in order:
            with tempfile.TemporaryDirectory(prefix="smartdisk-build-time-") as temp:
                for condition in ("fresh", "unchanged"):
                    stats = timed_build(name, Path(temp), blood, condition == "unchanged")
                    reports[name][condition].append(stats)
    for report in reports.values():
        for condition in ("fresh", "unchanged"):
            report[condition + "_median"] = {key: median(row[key] for row in report[condition])
                                             for key in ("wall_ms", "cpu_ms", "peak_rss_bytes")}
    def system_info(key):
        return subprocess.check_output(["/usr/sbin/sysctl", "-n", key], text=True).strip()
    host = dict(chip=system_info("machdep.cpu.brand_string"), memory_bytes=int(system_info("hw.memsize")))
    print(json.dumps(dict(verified=True, jobs=2, host=host, rounds=args.rounds, engines=reports,
                          shared=shared_sources()), indent=2))


if __name__ == "__main__":
    main()
