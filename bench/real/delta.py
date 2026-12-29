#!/usr/bin/env python3
"""Link on native scratch, then publish verified changes to the measured APFS volume."""
import argparse
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import tempfile

from run import Build, HERE, main as project_main, remove_verified_scratch, require, revision
from optional import NativeBinary
from smoke import exercise

sys.path.insert(0, str(HERE))
from deltalink.wrapper import counters, patch_path


class DeltaBinary(NativeBinary):
    """Reuse split trial verification, keeping all persistent Cargo output on the volume."""

    def __init__(self, args, scratch):
        super().__init__(args, scratch)
        self.native = scratch / "delta-scratch"
        self.target = self.root / "target"
        self.binary = self.target / "debug/ottod"
        self.env.pop("SMARTDISK_HOTLINK_BIN")
        self.env.update(CARGO_TARGET_DIR=str(self.target),
                        RUSTC_WORKSPACE_WRAPPER=str(HERE / "deltalink/wrapper.sh"),
                        SMARTDISK_DELTA_BIN="ottod", SMARTDISK_DELTA_SCRATCH=str(self.native),
                        SMARTDISK_DELTA_PATCH=str(patch_path(args.patch)))
        self.publications = []
        self.after_cargo = False

    def build(self, name, tag=None, tests=False):
        # NativeBinary.build calls --verify only after the compiler succeeds.
        self.after_cargo = True
        try:
            return super().build(name, tag, tests)
        finally:
            self.after_cargo = False

    def cargo_probe(self, *, fresh, locked=True, error=None):
        elapsed = super().cargo_probe(fresh=fresh, locked=locked, error=error)
        self.after_cargo = error is None
        return elapsed

    def wrapper(self, action):
        if action == "--verify" and self.after_cargo:
            action = "--verify-cargo"
        self.after_cargo = False
        return sp.check_output([sys.executable, "-I", "-B", HERE / "deltalink/wrapper.py", action,
                                self.target, self.intermediate, "ottod"], env=self.env, cwd=self.work)

    def verify_link(self, *, linked):
        prior_bytes = self.previous["binary_bytes"] if self.previous else 0
        row = super().verify_link(linked=linked)
        require(not any(self.native.iterdir()), "native scratch survived")
        size = self.previous.get("public_bytes", 0)
        allocated = self.previous.get("public_allocated_bytes", 0)
        require(type(size) is int and type(allocated) is int and allocated >= 0
                and size == (0 if row["same_inode"] else self.previous["binary_bytes"])
                and (not row["same_inode"] or allocated == 0), "invalid public copy accounting")
        row.update(public_bytes=size, public_allocated_bytes=allocated)
        if linked:
            row["delta"] = counters(self.previous["delta"], self.previous["binary_bytes"],
                                    prior_bytes, published=True)
            self.publications.append(row)
        return row

    def snapshot(self, name):
        if name == "before":
            self.wrapper("--init")
        require(not any(self.native.iterdir()), "nonempty native scratch at checkpoint")
        # Both output trees and the private hard link are already covered by tree(root).
        Build.snapshot(self, name)
        self.samples[-1]["native_scratch_bytes"] = 0

    def edit_source(self, tag):
        return revision(self.original, tag)

    def check_reopen(self):
        super().check_reopen()
        tag = f"edit-{self.args.edits}"
        edited = self.edit_source(tag)
        require(self.entry.resolve(strict=True) == self.entry and self.entry.stat().st_nlink == 1
                and self.entry.read_text() == self.original, "unexpected source before remount edit")
        self.entry.write_text(edited)
        for phase, fresh in (("reopen-edit", False), ("reopen-warm", True), ("reopen-restore", False)):
            if phase == "reopen-restore":
                require(self.entry.resolve(strict=True) == self.entry and self.entry.stat().st_nlink == 1
                        and self.entry.read_text() == edited, "changed source during remount edit")
                self.entry.write_text(self.original)
            seconds = self.cargo_probe(fresh=fresh)
            row = self.verify_link(linked=not fresh)
            if phase == "reopen-restore":
                Build.check_reopen(self)
            else:
                self.check_signature()
                actual = sp.check_output([self.binary, "smartdisk-benchmark"], env=self.env, cwd=self.src)
                require(actual == (tag + "\n").encode(), "incorrect post-remount revision")
                row["tag"] = tag
            self.record(phase, seconds=seconds, fresh=fresh, verified=True, **row)
        require(b"stripping debug info with" not in self.log.read_bytes(), "rust-objcopy failed")

    def scratch_summary(self):
        require(self.publications and not any(self.native.iterdir()), "invalid final scratch state")
        self.native.rmdir()
        return dict(native_final_bytes=0,
                    native_peak_bytes=max(s["delta"]["native_peak_bytes"] for s in self.publications),
                    native_peak_allocated_bytes=max(s["delta"]["native_peak_allocated_bytes"]
                                                    for s in self.publications))

    def run(self):
        result = super().run()
        result.update(layout="delta-link", **self.scratch_summary())
        # Keep private executable and manifest digests within the verification process.
        for row in result["samples"]:
            row.pop("sha256", None)
        return result


def smoke(args):
    os.umask(0o077)
    root = Path(tempfile.mkdtemp(prefix="smartdisk-delta-", dir=args.scratch))
    identity = root.lstat()
    try:
        trial = DeltaBinary(args, root)
        result = exercise(trial)
        require(b"stripping debug info with" not in trial.log.read_bytes(), "rust-objcopy failed")
        result.update(layout="delta-link", publications=trial.publications,
                      config=trial.config, **trial.scratch_summary())
        report = json.dumps(result, allow_nan=False, sort_keys=True)
        remove_verified_scratch(root, (identity.st_dev, identity.st_ino))
        print(report)
    except BaseException:
        print("Retained failed delta smoke test", root, file=sys.stderr)
        raise


def main():
    # Delegate all project arguments and cleanup to run.py, keeping the patch
    # binary scoped to this experiment and out of the shared benchmark CLI.
    small = "--smoke" in sys.argv[1:]
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False, add_help=small)
    parser.add_argument("--patch", type=patch_path, required=small or not {"--help", "-h"}.intersection(sys.argv),
                        help="absolute executable built from bench/relink/patch.c")
    if small:
        parser.add_argument("--smoke", action="store_true")
        for name in ("scratch", "tool", "cargo"):
            parser.add_argument("--" + name, type=lambda p: Path(p).resolve(strict=True), required=True)
        parser.set_defaults(jobs=2, incremental=True)
        return smoke(parser.parse_args())

    extra, rest = parser.parse_known_args()
    if "--help" in rest or "-h" in rest:
        parser.print_help()

    def trial(args, scratch):
        args.patch = extra.patch
        return DeltaBinary(args, scratch)

    original = sys.argv
    try:
        sys.argv = [original[0], *rest]
        project_main(trial)
    finally:
        sys.argv = original


if __name__ == "__main__":
    main()
