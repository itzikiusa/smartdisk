#!/usr/bin/env python3
"""Confirm the optional Rust layout on a small, disposable bin crate."""
import argparse
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import tempfile

from optional import NativeBinary
from run import remove_verified_scratch, require


def exercise(trial):
    trial.src.mkdir()
    source = trial.src / "src/main.rs"
    source.parent.mkdir()
    manifest = trial.src / "Cargo.toml"
    manifest.write_text('[package]\nname="ottod"\nversion="0.0.0"\nedition="2021"\n')

    def check_output(expected):
        trial.check_signature()
        output = sp.check_output([trial.binary], env=trial.env, cwd=trial.src, text=True)
        require(output == expected + "\n", "Cargo supplied the wrong executable")

    def build(tag, expected):
        # Only the first invocation may create the throwaway crate's lockfile.
        if tag:
            source.write_text('compile_error!("invalid edit"); fn main() {}' if tag == "error"
                              else 'fn main() {println!("' + tag + '");}\n')
        trial.cargo_probe(fresh=tag is None, locked=tag != "first",
                          error="invalid edit" if tag == "error" else None)
        result = trial.verify_link(linked=tag not in (None, "error"))
        check_output(expected)
        return result["generation"]

    trial.volume("create", "builds", "128")
    try:
        # The helper can attach the volume before a mount validation fails.
        trial.volume("mount")
        trial.snapshot("before")
        results = [build("first", "first"), build(None, "first"), build("second", "second"),
                   build("error", "second"), build("third", "third"), build(None, "third")]
    finally:
        trial.volume("eject")
    trial.volume("verify")
    try:
        trial.volume("mount")
        trial.verify_link(linked=False)
        check_output("third")
        reopened = [build(None, "third"), build("fourth", "fourth"), build(None, "fourth")]
    finally:
        trial.volume("eject")
    trial.volume("verify")
    return dict(verified=True, generations=results, post_remount_generations=reopened,
                same_inode=trial.previous["same_inode"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("scratch", "tool", "cargo"):
        parser.add_argument("--" + name, type=lambda p: Path(p).resolve(strict=True), required=True)
    parser.set_defaults(jobs=2, incremental=True)
    args = parser.parse_args()
    os.umask(0o077)
    root = Path(tempfile.mkdtemp(prefix="smartdisk-link-", dir=args.scratch))
    st = root.lstat()
    try:
        result = exercise(NativeBinary(args, root))
        remove_verified_scratch(root, (st.st_dev, st.st_ino))
        print(json.dumps(result))
    except BaseException:
        print("Retained failed smoke test", root, file=sys.stderr)
        raise
