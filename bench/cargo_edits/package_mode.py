"""Run real Cargo after the compiled helper selects a native package directory."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess as sp
import time

from workloads import require


class PackageProbe:
    def __init__(self, args, root, store, env, *, active=False):
        self.root = root
        self.store = store
        self.env = env
        self.active = active
        name = "active" if active else "direct"
        self.native = root / (name + " native")
        self.project = root / (name + " unit project")
        self.src = self.project / "src/main.rs"
        self.src.parent.mkdir(parents=True)
        (self.project / "Cargo.toml").write_text('[package]\nname="demo-app"\nversion="0.0.1"\nedition="2021"\n')
        (self.project / "Cargo.lock").write_text('version = 4\n\n[[package]]\nname = "demo-app"\nversion = "0.0.1"\n')
        rules = root / (name + "-rules.json")
        rule = dict(extension="builds", action="volume", codec="lzbitmap", blockKiB=64, patterns=["rlib"])
        rules.write_text(json.dumps(dict(version=1, rules=[rule])))
        self.command = [args.cargo, "rustc" if active else "build", "--offline", "--locked", "--package", "demo-app",
                        "--bin", "demo-app", "--jobs", "2", "--message-format=json"]
        self.direct = [args.tool, "run", store, "--rust-package-dir"]
        self.routed = [args.tool, "run-build", rules, "target/example.rlib", store, "--rust-package-dir"]
        self.public = self.native / "target/debug/demo-app"
        self.records = []
        self.rejected = []

    def invoke(self, *, native=None, routed=False, extra=(), env=None, change_mode=False):
        prefix = self.routed if routed else self.direct
        command = self.command.copy()
        if change_mode:
            command[1] = "build" if self.active else "rustc"
        return sp.run([*prefix, native or self.native, "--", *command, *extra], cwd=self.project,
                      env=env or self.env, capture_output=True)

    def check_incremental(self, native):
        directory = native / "incremental"
        if not self.active:
            require(not os.path.lexists(directory), "unrequested native incremental directory")
            return
        graph, = directory.glob("demo_app-*/*/dep-graph.bin")
        for file in (graph, graph.with_name("query-cache.bin")):
            require(file == file.resolve(strict=True) and file.stat().st_dev == self.root.stat().st_dev
                    and file.is_file() and file.stat().st_size > 0, "expected native incremental output")

    def build(self, edit, expected, routed):
        if edit:
            self.src.write_text('compile_error!("invalid edit"); fn main() {}\n' if edit == "error" else
                                'fn main() { println!("' + edit + '"); }\n')
        before = self.public.read_bytes() if self.public.exists() else None
        start = time.perf_counter()
        proc = self.invoke(routed=routed)
        wall = time.perf_counter() - start
        failure = edit == "error"
        if proc.returncode != (101 if failure else 0):
            raise RuntimeError(proc.stderr.decode(errors="replace")[-1500:])
        events = [json.loads(line) for line in proc.stdout.splitlines()]
        require([e["success"] for e in events if e["reason"] == "build-finished"] == [not failure],
                "missing Cargo outcome")
        artifacts = [e for e in events if e["reason"] == "compiler-artifact" and e["target"]["name"] == "demo-app"]
        if failure:
            require(not artifacts and b"invalid edit" in proc.stdout and self.public.read_bytes() == before,
                    "failed compile must retain previous executable")
        else:
            unit, = (self.native / "package").glob("*/out/demo_app")
            self.check_incremental(self.native)
            require(unit.resolve(strict=True) == unit and unit.stat().st_dev == self.root.stat().st_dev
                    and unit.read_bytes() == self.public.read_bytes() and len(artifacts) == 1
                    and artifacts[0]["fresh"] is (edit is None)
                    and artifacts[0]["executable"] == str(self.public), "invalid native outputs")
        require(self.public.resolve(strict=True) == self.public and self.public.stat().st_dev == self.root.stat().st_dev
                and sp.check_output([self.public], env=self.env, text=True) == expected + "\n", "stale direct output")
        data = self.public.read_bytes()
        if edit is None:
            require(data == before, "fresh command changed the executable bytes")
        self.records.append(dict(status=proc.returncode, fresh=None if failure else edit is None, verified=True,
                                 wall_seconds=wall, routed=routed, binary_bytes=len(data),
                                 sha256=hashlib.sha256(data).hexdigest()))

    def refusals(self):
        before = self.public.read_bytes()

        def reject(label, **options):
            proc = self.invoke(**options)
            require(proc.returncode == 1 and proc.stderr and not proc.stdout and self.public.read_bytes() == before,
                    "expected a safe package refusal for " + label)
            self.rejected.append(label)

        for flags in (["--release"], ["--jobs", "8"], ["--config", "build.jobs=1"],
                      ["--target-dir", str(self.root / "forbidden")]):
            reject(flags[0][2:], extra=flags)
        require(not (self.root / "forbidden").exists(), "conflicting output override ran")
        for key in ("CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR", "RUSTC_WRAPPER", "RUSTFLAGS", "RUSTC",
                    "CARGO_BUILD_RUSTFLAGS", "CARGO_PROFILE_DEV_DEBUG"):
            reject(key, env=dict(self.env, **{key: "conflicting"}))
        with (self.native / "session.json").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            reject("busy")
        reject("existing", native=self.root)
        reject("checkout", native=self.project / "out")
        reject("in-volume", native=self.store / "Volume/other")
        reject("changed-home", env=dict(self.env, CARGO_HOME=str(self.root / "new-home")))
        reject("changed-incremental", env=dict(self.env, CARGO_INCREMENTAL="1"))
        reject("changed-mode", change_mode=True)
        reject("extra-compiler-argument", extra=("--", "-Cincremental=" + str(self.root / "forbidden")))
        require(not os.path.lexists(self.root / "forbidden"), "compiler override ran")
        if self.active:
            reject("disabled-incremental", env=dict(self.env, CARGO_INCREMENTAL="0"))
            folder = self.native / "incremental"
            child = folder / "redirect"
            child.symlink_to(self.root)
            try:
                reject("incremental-child")
            finally:
                child.unlink()
            original = self.native / "saved"
            folder.rename(original)
            try:
                folder.symlink_to(original)
                try:
                    reject("redirected-incremental")
                finally:
                    folder.unlink()
                folder.mkdir(mode=0o700)
                try:
                    reject("replaced-incremental")
                finally:
                    folder.rmdir()
            finally:
                original.rename(folder)
        root, = [path for path in (self.store / "Volume").glob(".smartdisk-package-*")
                 if (path / "intermediates/debug/build/demo-app").resolve() == self.native / "package"]
        if self.active:
            require(not any((root / "intermediates/debug/incremental").glob("demo_app-*")),
                    "unexpected second incremental cache")
        packages = root / "intermediates/debug/build"
        link = packages / "demo-app"
        require(link.is_symlink() and link.samefile(self.native / "package"), "unexpected package link")
        sibling = packages / "wrong-package"
        sibling.symlink_to(self.root)
        try:
            reject("sibling")
        finally:
            sibling.unlink()
        for label, item in (("redirected", link), ("missing-marker", self.native / "session.json"),
                            ("wrong-token", root / "id"), ("redirected-dep-info", self.public.with_suffix(".d"))):
            other = item.with_name(item.name + "-saved")
            require(not os.path.lexists(other), "unexpected scratch file")
            item.rename(other)
            try:
                if label == "redirected":
                    item.symlink_to(self.root)
                elif label == "wrong-token":
                    item.write_bytes(b"X" * 36)
                elif label == "redirected-dep-info":
                    item.symlink_to(other)
                if label == "missing-marker":
                    reject(label)
                else:
                    try:
                        reject(label)
                    finally:
                        item.unlink()
            finally:
                other.rename(item)
        require(self.public.read_bytes() == before, "previous output changed during refusal tests")

    def exercise(self, first):
        if first:
            for edit, expected in [("first", "first"), (None, "first"), ("second", "second"),
                                   ("error", "second"), ("fixed", "fixed"), (None, "fixed")]:
                self.build(edit, expected, routed=False)
            self.refusals()
        else:
            require(sp.check_output([self.public], env=self.env) == b"fixed\n", "lost output after remount")
            for edit, expected in [(None, "fixed"), ("fourth", "fourth"), (None, "fourth")]:
                self.build(edit, expected, routed=True)
            home = Path(self.env["HOME"]) / "Library/Caches"
            home.mkdir(parents=True, exist_ok=True)
            previous = set(home.glob("SmartDisk-*"))
            for fresh in (False, True):
                proc = self.invoke(native="auto")
                if proc.returncode:
                    raise RuntimeError(proc.stderr.decode(errors="replace")[-1500:])
                auto, = set(home.glob("SmartDisk-*")) - previous
                self.check_incremental(auto)
                records = [json.loads(line) for line in proc.stdout.splitlines()]
                artifact, = [r for r in records if r["reason"] == "compiler-artifact"]
                require(artifact["fresh"] is fresh and artifact["executable"] == str(auto / "target/debug/demo-app")
                        and sp.check_output([artifact["executable"]], env=self.env) == b"fourth\n",
                        "automatic package directory was not isolated or reusable")
            # Do these last. Even renaming an executable back changes ctime.
            # Reuse must stay disabled until the user chooses a fresh pair.
            for label, location, name in (("redirected-public", self.native, self.native),
                                          ("changed-unit", auto, "auto")):
                public = location / "target/debug/demo-app"
                expected = public.read_bytes()
                unit, = (location / "package").glob("*/out/demo_app")
                item = public if label == "redirected-public" else unit
                saved = item.with_name(item.name + "-saved")
                require(not os.path.lexists(saved), "existing package fixture")
                item.rename(saved)
                if label == "redirected-public":
                    item.symlink_to(saved)
                else:
                    item.write_bytes(bytes(len(expected)))
                    item.chmod(0o755)
                try:
                    rejected = self.invoke(native=name)
                    require(rejected.returncode == 1 and not rejected.stdout and rejected.stderr
                            and public.read_bytes() == expected, "invalid executable was reused")
                    self.rejected.append(label)
                finally:
                    item.unlink()
                    saved.rename(item)

    def result(self):
        return dict(verified=True, rows=self.records, rejections=self.rejected, automatic_builds=2,
                    native_incremental=self.active)
