#!/usr/bin/env python3
"""Compare disposable, offline Go and Cargo caches on native storage and language volumes."""

import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import re
import resource
import shutil
import stat
import subprocess
import sys
import tempfile
from time import perf_counter
import zipfile
import zlib

sys.dont_write_bytecode = True
from fixtures import environment

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "data"))
from test_mounted import Tool, check_offline, remove_verified_scratch

LANGUAGES = ("go", "rust")
PROFILES = LANGUAGES + ("builds",)
SCOPES = {"go": ("build", "modules", "both"), "rust": ("build", "home", "both")}
ARTIFACTS = {"go": "pkg/cache.a", "rust": "target/libcache.rlib", "builds": "out/test.legacy"}
CACHE_KEYS = ("GOCACHE", "GOMODCACHE", "CARGO_HOME", "CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR")
MODULE = "fixture.invalid/cachedep"
VERSION = "v1.0.0"
APP = "fixture.invalid/app"
# Both compilers embed and read the same generated catalog. It is deliberately
# regular and is not representative of an existing developer's cache.
CATALOG = b"".join(b"row %05d / section %03d / item %05d\n" % (i, i % 97, i * 7919 % 100000)
                   for i in range(4096))
GO_LIB = b'''package cachedep
import _ "embed"
//go:embed catalog.txt
var catalog []byte
func Value() uint64 {
    var result uint64
    for _, n := range catalog { result += uint64(n) }
    return result
}
'''
RUST_LIB = b'''pub fn value() -> u64 {
    include_bytes!("catalog.txt").iter().map(|x| u64::from(*x)).sum()
}
'''
MANIFEST = b'[package]\nname="cache_dep"\nversion="1.0.0"\nedition="2021"\n[lib]\npath="lib.rs"\n'


class Failure(Exception):
    """Only messages without project names, paths or content may reach JSON."""


def check(condition, message):
    if not condition:
        raise Failure(message)


def execute(command, cwd, env, reject=False):
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    start = perf_counter()
    result = subprocess.run(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True)
    elapsed = perf_counter() - start
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    if reject:
        check(result.returncode == 1 and result.stderr, "invalid launch was not refused")
    elif result.returncode:
        # Local-only diagnostics from isolated commands. Never copy them into a report.
        print(result.stderr[-2048:].decode(errors="replace"), file=sys.stderr)
        raise Failure("fixture command failed")
    timing = dict(wall_ms=elapsed * 1000, user_ms=(after.ru_utime - before.ru_utime) * 1000,
                  system_ms=(after.ru_stime - before.ru_stime) * 1000)
    return result.stdout, result.stderr, timing


def private_environment(work, jobs):
    env = environment(work, jobs)
    env.pop("GOSUMDB", None)  # Only the generated Go module below opts out.
    unused = work / "unused"
    env.update({key: str(unused / key) for key in (*CACHE_KEYS, "SMARTDISK_VOLUME")})
    env.update(GOPATH=str(work / "home/go"), GOTMPDIR=env["TMPDIR"], GOVCS="*:off",
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.hooksPath", GIT_CONFIG_VALUE_0=os.devnull,
               GIT_ALLOW_PROTOCOL="file", GIT_CEILING_DIRECTORIES=str(work.parent),
               CARGO_NET_GIT_FETCH_WITH_CLI="true", CARGO_NET_RETRY="0", CARGO_INCREMENTAL="0",
               RUSTC_WRAPPER="", RUSTC_WORKSPACE_WRAPPER="")
    return env


def installed_tools(work, env):
    tools = {key: shutil.which(key) for key in ("go", "cargo", "rustc")}
    check(all(tools.values()), "install Go, Cargo and Rust before running")
    rustup = shutil.which("rustup")
    if rustup and os.path.samefile(tools["cargo"], rustup):
        # Read the selected installation once. No toolchain installation or update.
        lookup = dict(env, RUSTUP_HOME=os.environ.get("RUSTUP_HOME", str(Path.home() / ".rustup")),
                      RUSTUP_AUTO_INSTALL="0", RUSTUP_NO_UPDATE_CHECK="1")
        cargo = execute([rustup, "which", "cargo"], work, lookup)[0].decode().strip()
        tools.update(cargo=cargo, rustc=str(Path(cargo).with_name("rustc")))
    versions = {}
    for key, program in tools.items():
        check(Path(program).is_absolute() and os.access(program, os.X_OK), "invalid toolchain location")
        go = key == "go"
        result = execute([program, "version" if go else "--version"], work, env)[0].decode().split()
        version = result[2 if go else 1]
        check(re.fullmatch(r"[A-Za-z0-9._+-]+", version), "unrecognized compiler version")
        versions[key] = version
    return tools, versions


def go_proxy(origin):
    """A local, one-module Go proxy. No external modules, network proxy or checksum service."""
    folder = origin / MODULE / "@v"
    folder.mkdir(parents=True)
    mod = f"module {MODULE}\n\ngo 1.20\n".encode()
    (folder / "list").write_text(VERSION + "\n")
    (folder / (VERSION + ".mod")).write_bytes(mod)
    (folder / (VERSION + ".info")).write_text(json.dumps({"Version": VERSION, "Time": "2024-01-01T00:00:00Z"}))
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name, content in (("go.mod", mod), ("library.go", GO_LIB), ("catalog.txt", CATALOG)):
            entry = zipfile.ZipInfo(f"{MODULE}@{VERSION}/{name}", (2024, 1, 1, 0, 0, 0))
            archive.writestr(entry, content, compress_type=zipfile.ZIP_DEFLATED)
    (folder / (VERSION + ".zip")).write_bytes(data.getvalue())
    return data.getvalue()


def rust_origin(origin):
    """Generate a fixed, minimal bare Git fixture without opening or changing a real repository."""
    (origin / "refs/heads").mkdir(parents=True)
    (origin / "HEAD").write_text("ref: refs/heads/main\n")
    (origin / "config").write_text("[core]\n\tbare = true\n\trepositoryformatversion = 0\n")

    def obj(kind, body):
        raw = f"{kind} {len(body)}\0".encode() + body
        oid = hashlib.sha1(raw).hexdigest()
        file = origin / "objects" / oid[:2] / oid[2:]
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(zlib.compress(raw))
        return oid

    files = (("Cargo.toml", MANIFEST), ("catalog.txt", CATALOG), ("lib.rs", RUST_LIB))
    tree = b"".join(b"100644 " + name.encode() + b"\0" + bytes.fromhex(obj("blob", data)) for name, data in files)
    author = "Fixture <fixture@invalid> 1704067200 +0000"
    commit = f'tree {obj("tree", tree)}\nauthor {author}\ncommitter {author}\n\nGenerated library\n'
    (origin / "refs/heads/main").write_text(obj("commit", commit.encode()) + "\n")


def cache_paths(root, cwd):
    project = hashlib.sha256(os.fsencode(cwd.resolve())).hexdigest()[:32]
    cargo = root / "cargo" / project
    return dict(GOCACHE=root / "go-build", GOMODCACHE=root / "go/pkg/mod", CARGO_HOME=root / "cargo-home",
                CARGO_TARGET_DIR=cargo / "target", CARGO_BUILD_BUILD_DIR=cargo / "intermediates")


def redirects(mount, cwd, profile, language=None, scope=None):
    check(profile in PROFILES and ((language is None and scope is None) or
          (profile in ("builds", language) and scope in SCOPES.get(language, ()))), "invalid cache selection")
    paths = cache_paths(mount, cwd)
    selected = ["SMARTDISK_VOLUME"]
    paths["SMARTDISK_VOLUME"] = mount
    kind = language or profile
    if kind in ("go", "builds") and scope != "modules":
        selected.append("GOCACHE")
    if kind == "go" and scope != "build":
        selected.append("GOMODCACHE")
    if kind in ("rust", "builds") and scope != "home":
        selected.extend(("CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR"))
    if kind == "rust" and scope in ("home", "both"):
        selected.append("CARGO_HOME")
    return {k: str(paths[k]) for k in selected}


def rule_document(folders):
    def entry(profile, patterns, **extra):
        return dict(extension=profile, action="volume", codec="lzbitmap", blockKiB=64,
                    patterns=patterns, **extra)
    rules = [entry(name, [ARTIFACTS[name].split(".")[-1]]) for name in PROFILES]
    rules += [entry(name, ["*"], folder=str(folders[name])) for name in LANGUAGES]
    rules.append(dict(patterns=["skip"], action="native"))
    return dict(version=1, rules=rules)


def route(tool, stores, rules, profile, via_rules=False, flags=(), override=False):
    if via_rules:
        artifact = ARTIFACTS["builds" if override else profile]
        return [tool, "run-build", rules, artifact, *stores.values(), *flags, "--"]
    return [tool, "run", stores[profile], *flags, "--"]


def check_routes(tool, stores, rules, folders, root, env):
    trap = root / "unexpected-child"
    counts = dict(accepted=0, rejected=0, overrides=0)
    for via_rules in (False, True):
        for profile in PROFILES:
            def launch(flags, cwd=root, override=False, reject=False):
                prefix = route(tool, stores, rules, profile, via_rules, flags, override)
                if reject:
                    execute([*prefix, "/usr/bin/touch", trap], cwd, env, reject=True)
                    check(not os.path.lexists(trap), "refused command ran a child")
                    counts["rejected"] += 1
                    return
                output = execute([*prefix, "/usr/bin/env"], cwd, env)[0].decode()
                observed = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
                options = (flags[0].removeprefix("--").removesuffix("-caches"), flags[1]) if flags else ()
                expected = dict(env, **redirects(stores[profile] / "Volume", cwd, profile, *options))
                check(all(observed.get(k) == expected[k] for k in (*CACHE_KEYS, "SMARTDISK_VOLUME")),
                      "selected cache paths or preserved environment differ")
                counts["accepted"] += 1
                counts["overrides"] += int(override)

            launch(())
            for lang, scopes in SCOPES.items():
                flag = f"--{lang}-caches"
                for scope in scopes:
                    launch((flag, scope), reject=profile not in ("builds", lang))
            for flags in (("--go-caches",), ("--go-caches", "home"), ("--rust-caches", "modules"),
                          ("--go-caches", "build", "--go-caches", "both"),
                          ("--rust-caches", "home", "--go-caches", "modules")):
                launch(flags, reject=True)
            if via_rules and profile in LANGUAGES:
                launch((), folders[profile], override=True)
                launch((f"--{profile}-caches", "both"), folders[profile], override=True)
    return counts


def fingerprint(file, device):
    info = file.lstat()
    check(stat.S_ISREG(info.st_mode) and info.st_dev == device and file.resolve() == file,
          "unexpected dependency file")
    with file.open("rb") as handle:
        digest = hashlib.sha256()
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    # A remounted APFS volume can have a different device number. The inode
    # and contents of nonvolatile dependency files must survive unchanged.
    return info.st_ino, info.st_size, digest.digest()


def sizes(paths, device):
    """Charge hard links once across all named roots in declaration order."""
    seen = set()
    caches = {}

    def fail(error):
        raise error

    for name, path in paths.items():
        count = logical = allocated = 0
        if os.path.lexists(path):
            check(path.resolve() == path and path.is_dir() and path.stat().st_dev == device,
                  "unexpected cache location")
            for parent, directories, files in os.walk(path, onerror=fail):
                for child in directories:
                    folder = (Path(parent) / child).lstat()
                    check(stat.S_ISDIR(folder.st_mode) and folder.st_dev == device, "unexpected cache directory")
                for child in files:
                    info = (Path(parent) / child).lstat()
                    check(stat.S_ISREG(info.st_mode) and info.st_dev == device, "unexpected cache file")
                    if info.st_ino in seen:
                        continue
                    seen.add(info.st_ino)
                    count += 1
                    logical += info.st_size
                    allocated += info.st_blocks * 512
        caches[name] = dict(files=count, logical_bytes=logical, stat_allocated_bytes=allocated)
    return dict(caches=caches, logical_bytes=sum(row["logical_bytes"] for row in caches.values()),
                stat_allocated_bytes=sum(row["stat_allocated_bytes"] for row in caches.values()))


def sharing(snapshot):
    s = snapshot["sharing"]
    keys = ("slots", "objects", "stored_bytes", "unshared_bytes")
    check(all(type(s[k]) is int and s[k] >= 0 for k in keys), "invalid sharing counters")
    slots, objects, stored, full = (s[k] for k in keys)
    check(0 < objects <= slots and objects <= stored <= full and (objects == slots) == (stored == full)
          and slots - objects <= full - stored, "inconsistent sharing counters")
    return {k: s[k] for k in keys}


class Volume:
    def __init__(self, helper, store, profile, policy=None):
        self.helper, self.store, self.profile = helper, store, profile
        self.creation = (profile, "2")
        self.codec, self.kib, self.shared = "lzbitmap", 64, True
        if policy is not None:
            self.codec, self.kib, self.shared = policy
            check(self.codec in ("lz4", "lzbitmap", "lzfse", "lzmesh", "lzraven", "raw")
                  and self.kib in (4, 8, 16, 32, 64, 128) and type(self.shared) is bool, "invalid language policy")
            self.creation += ("--codec", self.codec, "--block-kib", str(self.kib),
                              "--dedup", "on" if self.shared else "off")
        self.mount = store / "Volume"
        self.config = None
        self.verifications = []
        self.command("create")

    def command(self, action):
        args = self.creation if action == "create" else ()
        start = perf_counter()
        online = action in ("mount", "checkpoint")
        row = self.helper.check(action, self.store, self.profile, online, *args)
        elapsed = (perf_counter() - start) * 1000
        keys = ("id", "engine", "engine_build", "codec", "block_bytes", "shared_blocks", "capacity_bytes")
        config = {k: row[k] for k in keys}
        check(config["engine"] in ("blood", "rust") and re.fullmatch(r"[A-Za-z0-9._+-]{1,128}", config["engine_build"])
              and config["codec"] == self.codec and config["block_bytes"] == self.kib * 1024
              and config["shared_blocks"] is self.shared, "unexpected language profile")
        check(not row["cleanup_pending"] and not row["verification_required"] and not row.get("storage_error")
              and row["physical_bytes"] > 0 and (self.config is None or self.config == config),
              "volume state or settings changed")
        self.config = config
        if online:
            counters = row["metrics"]
            keys = ("user_cpu_us", "system_cpu_us", "peak_rss_bytes", "reads", "writes", "read_bytes",
                    "written_bytes", "syncs", "commits", "errors")
            optional = ("heap_bytes_in_use", "heap_blocks_in_use", "heap_bytes_allocated")
            row["metrics"] = {k: counters[k] for k in keys}
            row["metrics"].update({k: counters[k] for k in optional if k in counters})
            check(not counters["errors"] and all(type(v) is int and v >= 0 for v in row["metrics"].values()),
                  "volume measurement failed")
        return row, elapsed

    @contextmanager
    def attached(self, stage):
        try:
            # A mount can succeed before its returned configuration fails validation.
            mounted, mount_ms = self.command("mount")
            yield
        finally:
            _, eject_ms = self.command("eject")
        verified, verify_ms = self.command("verify")
        self.verifications.append(dict(stage=stage, physical_bytes=verified["physical_bytes"],
                                       mount_ms=mount_ms, eject_ms=eject_ms, verify_ms=verify_ms,
                                       initial_metrics=mounted["metrics"], sharing=sharing(verified)))

    def checkpoint(self):
        row, ms = self.command("checkpoint")
        return dict(physical_bytes=row["physical_bytes"], used_bytes=row["used_bytes"],
                    metrics=row["metrics"], checkpoint_ms=ms)


def cargo_artifacts(output):
    packages = {}
    for raw in output.splitlines():
        item = json.loads(raw)
        if item.get("reason") == "compiler-artifact":
            name = item["target"]["name"]
            check(name not in packages and type(item["fresh"]) is bool, "invalid Cargo status")
            packages[name] = item
    check(set(packages) == {"cache-app", "cache_dep"}, "missing Cargo dependency or binary")
    dep, app = packages["cache_dep"], packages["cache-app"]
    libraries = [Path(p) for p in dep["filenames"] if p.endswith(".rlib")]
    check(len(libraries) == 1, "missing compiled Rust archive")
    return app["fresh"], dep["fresh"], Path(app["executable"]), libraries[0]


def go_status(stderr):
    # Go -v reports packages as they are compiled. Link-only work may still
    # run even when both packages are fresh.
    names = stderr.decode().splitlines()
    return APP not in names, MODULE not in names


def check_fresh(phase, lang, main, dependency):
    check(main == (phase not in ("cold", "edit_a", "switch", "edit_b")),
          f"unexpected {lang} main cache status during {phase}")
    check(dependency == (phase != "cold" and not (phase == "switch" and lang == "rust")),
          f"unexpected {lang} dependency cache status during {phase}")


class Trial:
    def __init__(self, root, lang, jobs, tools, runner=None, volume=None):
        self.lang, self.jobs, self.tools = lang, jobs, tools
        self.runner, self.volume = runner, volume
        self.work = root / (("disk-" if volume else "host-") + lang)
        self.work.mkdir()
        self.cache = volume.mount if volume else self.work / "cache"
        if not volume:
            self.cache.mkdir()
        self.origin = self.work / ("proxy" if lang == "go" else "fixture.git")
        self.trees = {key: self.work / ("checkout " + key) for key in ("a", "b")}
        self.environments, self.paths = {}, {}
        self.tags, self.binaries, self.archives = {}, {}, {}
        self.dependencies, self.samples, self.checkpoints = {}, [], []
        self.reuse_checks = 0
        if lang == "go":
            self.zip = go_proxy(self.origin)
        else:
            rust_origin(self.origin)
        for key, tree in self.trees.items():
            tree.mkdir()
            self.paths[key] = cache_paths(self.cache, tree)
            env = private_environment(tree, jobs)
            if not volume:
                env.update(redirects(self.cache, tree, lang, lang, "both"))
                env.pop("SMARTDISK_VOLUME")
            self.environments[key] = env
            if lang == "go":
                env["GOSUMDB"] = "off"
                (tree / "go.mod").write_text(f"module {APP}\n\ngo 1.20\n\nrequire {MODULE} {VERSION}\n")
            else:
                env.update(RUSTC=tools["rustc"], RUSTDOC=str(Path(tools["rustc"]).with_name("rustdoc")))
                (tree / "src").mkdir()
                (tree / ".cargo").mkdir()
                (tree / "empty-vendor").mkdir()
                (tree / ".cargo/config.toml").write_text(
                    '[source.crates-io]\nreplace-with="empty"\n[source.empty]\ndirectory="empty-vendor"\n')
                (tree / "Cargo.toml").write_text(
                    '[package]\nname="cache-app"\nversion="0.1.0"\nedition="2021"\n[workspace]\n'
                    '[dependencies]\ncache_dep = { git = "' + self.origin.as_uri() + '" }\n')
            self.edit(key, "initial")
        self.parts = self.cache_roots()

    def cache_roots(self):
        a = self.paths["a"]
        if self.lang == "go":
            return dict(modules=a["GOMODCACHE"], build=a["GOCACHE"])
        parts = dict(home=a["CARGO_HOME"])
        for key, paths in self.paths.items():
            parts["target_" + key] = paths["CARGO_TARGET_DIR"]
            parts["intermediates_" + key] = paths["CARGO_BUILD_BUILD_DIR"]
        check(len(set(parts.values())) == len(parts), "Rust build roots overlap")
        return parts

    def edit(self, key, suffix):
        tag = key + "-" + suffix
        self.tags[key] = tag
        if self.lang == "go":
            (self.trees[key] / "main.go").write_text(
                'package main\nimport ("fmt"; "' + MODULE + '")\n'
                'func main() { fmt.Println("' + tag + '", cachedep.Value()) }\n')
        else:
            (self.trees[key] / "src/main.rs").write_text(
                'fn main() { println!("' + tag + ' {}", cache_dep::value()); }\n')

    def command(self, key, args, fetch=False):
        env = self.environments[key].copy()
        if fetch:
            # Only the synthetic local origin exists. No fallback proxy or registry.
            if self.lang == "go":
                env["GOPROXY"] = self.origin.as_uri()
            else:
                env["CARGO_NET_OFFLINE"] = "false"
        prefix = []
        if self.runner:
            tool, stores, rules = self.runner
            via = key == "b"
            flags = ("--rust-caches", "both") if self.lang == "rust" else (
                ("--go-caches", "both") if via else ())
            prefix = route(tool, stores, rules, self.lang, via, flags, override=via)
        binary = self.tools["go" if self.lang == "go" else "cargo"]
        return execute([*prefix, binary, *args], self.trees[key], env)

    def fetch(self):
        if self.lang == "go":
            args, lock = ["mod", "tidy"], "go.sum"
        else:
            args, lock = ["fetch"], "Cargo.lock"
        _, _, self.fetch_timing = self.command("a", args, fetch=True)
        first, second = self.trees.values()
        lock_bytes = (first / lock).read_bytes()
        check(lock_bytes, "missing generated dependency lock")
        (second / lock).write_bytes(lock_bytes)
        if self.lang == "go":
            (second / "go.mod").write_bytes((first / "go.mod").read_bytes())
            base = self.parts["modules"]
            checkout = base / (MODULE + "@" + VERSION)
            archive = base / "cache/download" / MODULE / "@v" / (VERSION + ".zip")
            originals = {checkout / "catalog.txt": CATALOG, checkout / "library.go": GO_LIB, archive: self.zip}
        else:
            check(b"git+file:" in lock_bytes, "dependency lock does not use the fixture")
            roots = list(self.parts["home"].glob("git/checkouts/*/*/lib.rs"))
            check(len(roots) == 1, "missing shared Cargo checkout")
            checkout = roots[0].parent
            originals = {checkout / "catalog.txt": CATALOG, checkout / "lib.rs": RUST_LIB,
                         checkout / "Cargo.toml": MANIFEST}
        for file, expected in originals.items():
            token = fingerprint(file, self.device)
            check(token[2] == hashlib.sha256(expected).digest(), "downloaded bytes differ from the generator")
            self.dependencies[file] = token
        # Take the original URI out of service for the entire remaining test.
        # Keep the fixture inside the private root for diagnostics on failure.
        self.origin.rename(self.work / "detached")
        check(not os.path.lexists(self.origin), "dependency origin still reachable")

    def verify_dependencies(self):
        check(not os.path.lexists(self.origin), "dependency origin unexpectedly present")
        for file, identity in [*self.dependencies.items(), *self.archives.items()]:
            check(fingerprint(file, self.device) == identity, "cached file identity or contents changed")
        self.reuse_checks += 1

    def binary(self, key):
        if self.lang == "go":
            return self.trees[key] / "cache-app"
        return self.paths[key]["CARGO_TARGET_DIR"] / "debug/cache-app"

    def verify_executable(self, key, reopening=False):
        executable = self.binary(key)
        device = self.trees[key].stat().st_dev if self.lang == "go" else self.device
        token = fingerprint(executable, device)
        if reopening:
            check(token == self.binaries[key], "previous executable changed across restart")
        expected = f"{self.tags[key]} {sum(CATALOG)}\n".encode()
        actual = execute([executable], self.trees[key], self.environments[key])[0]
        check(actual == expected, "incorrect executable tag or dependency output")
        self.binaries[key] = token

    def build(self, key, phase):
        if phase.startswith("edit_"):
            self.edit(key, "edited")
        if self.lang == "go":
            flags = ["-trimpath", "-buildvcs=false", "-mod=readonly", "-p", str(self.jobs), "-v"]
            _, trace, timing = self.command(key, ["build", *flags, "-o", self.binary(key), "."])
            main, dep = go_status(trace)
            # Ask the Go tool which compiled package it would use. Neither
            # the lookup nor the second checkout may rebuild the dependency.
            output, listing, _ = self.command(key, ["list", *flags, "-export", "-f", "{{.Export}}", MODULE])
            archive = Path(output.decode().strip())
            check(go_status(listing)[1] and archive.is_relative_to(self.parts["build"]),
                  "Go dependency missing from the shared build cache")
        else:
            output, _, timing = self.command(key, ["build", "--locked", "--offline", "-j", str(self.jobs),
                                                    "--message-format=json"])
            main, dep, binary, archive = cargo_artifacts(output)
            check(binary == self.binary(key) and archive.is_relative_to(self.parts["intermediates_" + key]),
                  "Cargo output escaped its checkout-specific directories")
        check_fresh(phase, self.lang, main, dep)
        current = fingerprint(archive, self.device)
        if not dep:
            check(archive not in self.archives and all(t[0] != current[0] for t in self.archives.values()),
                  "two compilations reused the same dependency output")
            self.archives[archive] = current
        check(self.archives.get(archive) == current, "dependency archive was not reused")
        self.verify_executable(key)
        self.verify_dependencies()
        check(not (self.trees[key] / "target").exists() and not (self.trees[key] / "unused").exists(),
              "the toolchain wrote to an unintended cache")
        self.samples.append(dict(phase=phase, checkout=key, verified=True, main_fresh=main,
                                 dependency_fresh=dep, **timing))

    def checkpoint(self, stage):
        check(self.cache.stat().st_dev == self.device, "cache device changed")
        measured = sizes(self.parts, self.device)
        caches = measured["caches"]
        expected = {"home"} if self.lang == "rust" else {"modules"}
        if stage != "fetched":
            if self.lang == "go":
                expected.add("build")
            else:
                expected.update(("target_a", "intermediates_a"))
                if stage == "first":
                    check(not caches["target_b"]["files"] and not caches["intermediates_b"]["files"],
                          "second Cargo checkout was populated early")
                else:
                    expected.update(("target_b", "intermediates_b"))
        check(all(caches[k]["logical_bytes"] > 0 for k in expected), "expected cache is empty")
        if self.volume:
            measured.update(self.volume.checkpoint())
        self.checkpoints.append(dict(stage=stage, **measured))

    def run(self):
        phases = (
            ("first", (("a", "cold"), ("a", "edit_a"), ("a", "warm_a"))),
            ("second", (("a", "resume_a"), ("b", "switch"), ("b", "edit_b"),
                        ("b", "warm_b"), ("a", "switch_back"))),
            ("final", (("a", "final_a"), ("b", "final_b"))),
        )
        for stage, operations in phases:
            print(self.lang, "mounted" if self.volume else "native", stage, file=sys.stderr, flush=True)
            with ExitStack() as stack:
                if self.volume:
                    stack.enter_context(self.volume.attached(stage))
                self.device = self.cache.stat().st_dev
                check((self.device != self.work.stat().st_dev) == bool(self.volume), "unexpected cache device")
                if stage == "first":
                    check(not sizes(self.parts, self.device)["logical_bytes"], "expected an empty cache")
                    self.fetch()
                    self.checkpoint("fetched")
                else:
                    self.verify_dependencies()
                    for key in self.binaries:
                        self.verify_executable(key, reopening=True)
                for key, phase in operations:
                    self.build(key, phase)
                if self.lang == "go":
                    stdout, _, _ = self.command(operations[-1][0], ["mod", "verify"])
                    check(stdout.strip() == b"all modules verified", "Go module verification failed")
                self.checkpoint(stage)
        check(len(self.archives) == (1 if self.lang == "go" else 2), "wrong number of compiled dependencies")
        reuse = dict(verified=True, source_detached=True, dependency_files=len(self.dependencies),
                     dependency_bytes=sum(t[1] for t in self.dependencies.values()),
                     compiled_archives=len(self.archives), identity_checks=self.reuse_checks,
                     shared_build_cache=self.lang == "go", isolated_outputs=self.lang == "rust")
        return dict(config=self.volume.config if self.volume else None, fetch=self.fetch_timing,
                    samples=self.samples, checkpoints=self.checkpoints, reuse=reuse,
                    verifications=self.volume.verifications if self.volume else [])


def exercise(tool, root, jobs, programs, versions, env):
    helper = Tool(tool, root)
    stores = {profile: root / ("volume " + profile) for profile in PROFILES}
    volumes = {name: Volume(helper, store, name) for name, store in stores.items()}
    config = volumes["go"].config
    check(all(v.config[k] == config[k] for v in volumes.values() for k in ("engine", "engine_build")),
          "mismatched language helper versions")
    rules = root / "cache rules.json"
    mounted = {lang: Trial(root, lang, jobs, programs, (tool, stores, rules), volumes[lang]) for lang in LANGUAGES}
    folders = {lang: trial.trees["b"] for lang, trial in mounted.items()}
    rules.write_text(json.dumps(rule_document(folders)))
    with ExitStack() as stack:
        for volume in volumes.values():
            stack.enter_context(volume.attached("routes"))
        routes = check_routes(tool, stores, rules, folders, root, env)
    for volume in volumes.values():
        volume.verifications.clear()  # Empty routing controls are outside the compiler experiment.

    languages = {}
    for lang in LANGUAGES:
        native = Trial(root, lang, jobs, programs)
        sides = {"native": native, "mounted": mounted[lang]}
        order = ("native", "mounted") if lang == "go" else ("mounted", "native")
        languages[lang] = {side: sides[side].run() for side in order}
        check(languages[lang]["native"]["reuse"] == languages[lang]["mounted"]["reuse"],
              "different native and mounted reuse evidence")
    return dict(schema=1, verified=True, engine=config["engine"], engine_build=config["engine_build"],
                jobs=jobs, versions=versions, routes=routes, languages=languages)


def cleanup(root, identity):
    """Restore directory write permission only inside this run's native module cache."""
    info = root.lstat()
    check(root.name.startswith("smartdisk-languages-") and root.resolve() == root
          and stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
          and (info.st_dev, info.st_ino) == identity, "refusing to clean an unexpected directory")
    check_offline(root)
    modules = root / "host-go/cache/go/pkg/mod"
    check(modules.resolve(strict=True) == modules, "refusing to follow a module cache link")
    for _, _, _, fd in os.fwalk(modules, follow_symlinks=False):
        item = os.fstat(fd)
        check(item.st_dev == info.st_dev and item.st_uid == info.st_uid, "unexpected module cache owner or device")
        if not item.st_mode & stat.S_IWUSR:
            os.fchmod(fd, stat.S_IMODE(item.st_mode) | stat.S_IWUSR)
    remove_verified_scratch(root, identity)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", required=True, type=Path)
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--jobs", type=int, default=2, choices=range(1, 9))
    args = parser.parse_args()
    if sys.platform != "darwin" or not args.scratch.is_dir() or not args.tool.is_file() or not os.access(args.tool, os.X_OK):
        parser.error("requires macOS, a local scratch directory and a built smartdisk-volume helper")
    os.umask(0o077)
    root = Path(tempfile.mkdtemp(prefix="smartdisk-languages-", dir=args.scratch.resolve(strict=True)))
    info = root.stat()
    print("Private fixture", root, file=sys.stderr, flush=True)
    saved = os.environ.copy()
    try:
        # Cargo also searches ancestors outside CARGO_HOME for workspace
        # configuration. Reject such scratch locations before launching it.
        check(not any(os.path.lexists(directory / ".cargo" / name)
                      for directory in root.parents for name in ("config", "config.toml")),
              "choose scratch outside a Cargo-configured tree")
        env = private_environment(root, args.jobs)
        programs, versions = installed_tools(root, env)
        # Child helpers, including diskutil, receive no inherited credentials.
        os.environ.clear()
        os.environ.update(env)
        result = exercise(args.tool.resolve(strict=True), root, args.jobs, programs, versions, env)
        cleanup(root, (info.st_dev, info.st_ino))
    except (Exception, KeyboardInterrupt) as exc:
        print("Retained failed fixture", root, file=sys.stderr)
        print(str(exc), file=sys.stderr)
        result = dict(schema=1, verified=False, error=str(exc) if isinstance(exc, Failure) else type(exc).__name__)
    finally:
        os.environ.clear()
        os.environ.update(saved)
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
