#!/usr/bin/env python3
"""Bench-only split placement for the isolated Otto comparison."""
import json
import shutil
import subprocess as sp
import sys
import time

from run import Build, GIB, HERE, check_online, main, require, tree
from feedback import validate


class NativeBinary(Build):
    """Keep the final executable on the host and the compiler cache on SmartDisk."""
    def __init__(self, args, scratch):
        super().__init__(args, scratch)
        # A no-tool control puts both directories on native APFS, retaining
        # wrapper startup, staging and the two hash reads between timed builds.
        self.native = scratch / "native"
        self.target = self.native / "target"
        self.binary = self.target / "debug/ottod"
        self.intermediate = self.root / "intermediates"
        self.env.update(CARGO_TARGET_DIR=str(self.target),
                        RUSTC_WORKSPACE_WRAPPER=str(HERE / "hotlink/wrapper.sh"),
                        SMARTDISK_HOTLINK_BIN="ottod")
        if "DYLD_FALLBACK_LIBRARY_PATH" in self.env:
            self.env["SMARTDISK_TOOL_LIB"] = self.env["DYLD_FALLBACK_LIBRARY_PATH"]
        self.previous = None

    def wrapper(self, action):
        return sp.check_output([sys.executable, "-B", HERE / "hotlink/wrapper.py", action,
                                self.target, self.intermediate, "ottod"], env=self.env, cwd=self.work)

    def verify_link(self, *, linked):
        """Time the wrapper's file reads separately from Cargo and the executable probes."""
        start = time.perf_counter()
        actual = json.loads(self.wrapper("--verify"))
        seconds = time.perf_counter() - start
        require(actual["verified"] is True and type(actual["generation"]) is int
                and type(actual["same_inode"]) is bool, "published binary failed verification")
        if self.previous is None:
            require(linked and actual["generation"] == 1, "unexpected cold link count")
        elif linked:
            require(actual["generation"] == self.previous["generation"] + 1 and
                    actual["sha256"] != self.previous["sha256"], "stale executable")
        else:
            require(actual == self.previous, "an unchanged output was replaced")
        self.previous = actual
        return dict(generation=actual["generation"], same_inode=actual["same_inode"],
                    wrapper_verify_seconds=seconds)

    def build(self, name, tag=None, tests=False):
        super().build(name, tag, tests)
        measured = self.samples[-1]
        require(measured["phase"] == name, "timing missing")
        measured.update(self.verify_link(linked=name in ("cold", "edit", "restore")))

    def cargo_probe(self, *, fresh, locked=True, error=None):
        """Ask Cargo whether the binary was reused. Keep its paths and diagnostics private."""
        if self.tool:
            check_online(self.store)
        cmd = [self.args.cargo, "build", "-p", "ottod", "--offline", "-j", str(self.args.jobs),
               "--message-format=json"]
        if locked:
            cmd.append("--locked")
        with self.log.open("ab") as log:
            start = time.perf_counter()
            proc = sp.run(cmd, cwd=self.src, env=self.env, stdout=sp.PIPE, stderr=log)
            seconds = time.perf_counter() - start
            log.write(proc.stdout)
        validate(proc.stdout, proc.returncode, fresh, error)
        return seconds

    def check_reopen(self):
        # Check the reattached files before Cargo could repair a missing output.
        before = self.verify_link(linked=False)
        super().check_reopen()
        require(shutil.disk_usage(self.work).free >= 32 * GIB, "less than 32 GiB free")
        seconds = self.cargo_probe(fresh=True)
        after = self.verify_link(linked=False)
        super().check_reopen()
        self.record("reopen-reuse", seconds=seconds, fresh=True, verified=True,
                    before_wrapper_verify_seconds=before["wrapper_verify_seconds"], **after)

    def snapshot(self, name):
        if name == "before":
            self.native.mkdir()
            self.wrapper("--init")
        super().snapshot(name)
        current = self.samples[-1]
        host = tree(self.native)
        current["native_files"] = host["files"]
        current["native_bytes"] = host["apfs_unique_bytes"]
        current["native_allocation"] = host
        current["native_logical"] = host["logical_bytes"]
        build_cost = current["physical_bytes"] if self.tool else current["apfs_unique_bytes"]
        current["combined_bytes"] = current["native_bytes"] + build_cost

    def run(self):
        result = super().run()
        result["layout"] = "native-binary"
        return result


if __name__ == "__main__":
    main(NativeBinary)
