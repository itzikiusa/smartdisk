#!/usr/bin/env python3
"""Compare Apple compression on sampled build artifacts, source code and optional Go and Cargo caches."""

import argparse
import hashlib
import json
import os
import platform
import re
import stat
import sys
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path

sys.dont_write_bytecode = True
import run
from native import APPLE
from records import InvalidCorpus, Item, dataless, open_directory, require, select, signature

BUILD_TYPES = ("rlib", "rmeta", "executable", "dylib", "a", "o")
SOURCE_SUFFIXES = (".rs", ".swift", ".ts")
BLOCKS = (64, 128)
CACHE_NAME = re.compile(r"[0-9a-f]{64}-[ad]")
DEPENDENCIES = {
    "go_modules": (("go_module_source", (), ".go"), ("go_module_zip", ("cache", "download"), ".zip")),
    "cargo_registry": (("cargo_registry_source", ("src",), ".rs"), ("cargo_registry_crate", ("cache",), ".crate")),
}
EXCLUDED = {"vcs", "git", "hg", "svn", "cvs", "bzr", "_darcs", "config", "configs", "config.toml",
            "credential", "credentials", "credentials.toml"}


def root(path):
    require(not path.is_symlink(), "cannot select a symbolic link as the root")
    return path.resolve(strict=True)


def build_category(item):
    suffix = item.path.suffix
    if suffix in (".rlib", ".rmeta", ".dylib", ".a", ".o"):
        return suffix[1:]
    if not suffix and item.length:
        info = item.path.lstat()
        require(signature(info) == item.identity, "build artifact changed during classification")
        if info.st_mode & 0o111:
            return "executable"
    return None


def local_info(folder, name, device):
    info = os.stat(name, dir_fd=folder, follow_symlinks=False)
    if info.st_dev == device and not dataless(info) and not stat.S_ISLNK(info.st_mode):
        return info
    return None


def go_items(path, digest):
    """Bound memory to one hash bucket plus multiply linked inodes. Never call Go's cache API."""
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and not dataless(info), "Go cache must be a local directory")
    device = info.st_dev
    seen = set()
    with open_directory(path, device) as top:
        for prefix in sorted(os.listdir(top)):
            if not re.fullmatch(r"[0-9a-f]{2}", prefix):
                continue
            directory = local_info(top, prefix, device)
            if not directory or not stat.S_ISDIR(directory.st_mode):
                continue
            with open_directory(prefix, device, dir_fd=top) as bucket:
                for key in sorted(os.listdir(bucket)):
                    if not key.startswith(prefix) or not CACHE_NAME.fullmatch(key):
                        continue
                    entry = local_info(bucket, key, device)
                    if not entry:
                        continue
                    name = path / prefix / key
                    # Current Go caches can store executable output as a directory
                    # named after the output key with a single binary inside it.
                    if stat.S_ISDIR(entry.st_mode) and key.endswith("-d"):
                        with open_directory(key, device, dir_fd=bucket) as child:
                            names = os.listdir(child)
                            if len(names) != 1:
                                continue
                            name = name / names[0]
                            entry = local_info(child, names[0], device)
                    if not entry or not stat.S_ISREG(entry.st_mode):
                        continue
                    if entry.st_nlink > 1:
                        if entry.st_ino in seen:
                            continue
                        seen.add(entry.st_ino)
                    identity = signature(entry)
                    digest.update(repr(identity).encode("ascii"))
                    yield Item(name, identity, entry.st_blocks * 512)


@contextmanager
def dependency_scope(path, subtree):
    """Open each component separately to reject linked caches, placeholders and mount crossings."""
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and not dataless(info), "dependency root must be a local directory")
    device = info.st_dev
    with ExitStack() as stack:
        folder = stack.enter_context(open_directory(path, device))
        directory = path
        for part in subtree:
            child = local_info(folder, part, device)
            require(child and stat.S_ISDIR(child.st_mode), "invalid dependency cache subtree")
            folder = stack.enter_context(open_directory(part, device, dir_fd=folder))
            directory /= part
        yield directory, folder, device


def dependency_items(path, digest, *, subtree, suffix):
    """Walk one explicit source or archive scope. Never unpack archives or invoke a package manager."""

    def walk(directory, folder, eligible):
        for name in sorted(os.listdir(folder), key=os.fsencode):
            lower = name.casefold()
            if lower.startswith(".") or lower.removesuffix(suffix) in EXCLUDED:
                continue
            if directory == path and lower == "cache":
                continue  # The Go source walk never enters the download cache or cache/vcs.
            entry = local_info(folder, name, device)
            if not entry:
                continue
            item = directory / name
            if stat.S_ISDIR(entry.st_mode):
                module = eligible or bool(re.fullmatch(r"[^@]+@v[0-9].*", name))
                with open_directory(name, device, dir_fd=folder) as child:
                    yield from walk(item, child, module)
            elif (eligible and name.endswith(suffix) and stat.S_ISREG(entry.st_mode)
                  and entry.st_nlink == 1):
                identity = signature(entry)
                # Compare ordering and identity across passes without emitting either.
                digest.update(os.fsencode(item) + b"\0" + repr(identity).encode("ascii"))
                yield Item(item, identity, entry.st_blocks * 512)

    with dependency_scope(path, subtree) as (directory, folder, device):
        yield from walk(directory, folder, eligible=suffix != ".go")


def inventory(items):
    count = total = allocated = 0
    for item in items:
        count += 1
        total += item.length
        allocated += item.allocated
    return dict(files=count, logical_bytes=total, allocated_bytes=allocated)


def measure(args, progress):
    require(sys.platform == "darwin", "requires macOS")
    version = platform.mac_ver()[0]
    require(re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", version), "unknown macOS version")
    major = int(version.split(".")[0])
    require(major >= 26, "requires macOS 26 or newer")
    libs = run.Libraries(APPLE, major)
    groups = {}

    def group(key, items, counts=None):
        progress["category"] = key
        counts = counts or inventory(items)
        if not counts["logical_bytes"]:
            return
        results = run.measure_set(items, counts["logical_bytes"], args.sample_mib, libs, APPLE, BLOCKS, progress)
        groups[key] = dict(source=counts, **results)

    build_files, builds = select(root(args.builds))
    classified = {key: [] for key in BUILD_TYPES}
    for item in build_files:
        kind = build_category(item)
        if kind:
            classified[kind].append(item)
    for key in BUILD_TYPES:
        group(key, classified[key])
    require(groups, "no eligible build artifacts")
    del build_files, classified

    source_files, _ = select(root(args.sources))
    group("source", [item for item in source_files if item.path.suffix in SOURCE_SUFFIXES])
    require("source" in groups, "no eligible source files")
    del source_files

    def cache_group(key, path, select_items):
        progress["category"] = key
        first, second = hashlib.sha256(), hashlib.sha256()
        counts = inventory(select_items(path, first))
        require(counts["logical_bytes"], "no eligible Go build cache entries" if key == "go"
                else "no eligible dependency files")
        items = select_items(path, second)
        try:
            group(key, items, counts)
            # read_windows stops at the final selected byte. Finish checking
            # metadata so an intervening cache change cannot alter the sample.
            for _ in items:
                pass
        finally:
            items.close()
        require(first.digest() == second.digest(), "Go cache changed while sampling" if key == "go"
                else "dependency cache changed while sampling")

    if args.go_cache:
        progress["category"] = "go"
        cache_group("go", root(args.go_cache), go_items)
    requested = {}
    for option, scopes in DEPENDENCIES.items():
        directory = getattr(args, option, None)
        if directory is not None:
            path = root(directory)
            # Check both halves before visiting source files. In particular, a
            # mistaken Go root without cache/download must never be traversed.
            for key, subtree, _ in scopes:
                progress["category"] = key
                with dependency_scope(path, subtree):
                    pass
            for key, subtree, suffix in scopes:
                cache_group(key, path, partial(dependency_items, subtree=subtree, suffix=suffix))
            requested[option + "_requested"] = True
    return dict(schema=1, verified=True, macos=version, sample_mib=args.sample_mib,
                builds=builds, go_cache_requested=bool(args.go_cache), groups=groups,
                model=run.model(), unavailable=libs.unavailable, **requested)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--builds", type=Path, required=True, help="idle build output tree")
    parser.add_argument("--sources", type=Path, required=True, help="trusted source archive extracted locally")
    parser.add_argument("--go-cache", type=Path, help="optional idle Go build cache root")
    parser.add_argument("--go-modules", type=Path, metavar="ROOT", help="idle GOMODCACHE with unpacked modules and ZIP downloads")
    parser.add_argument("--cargo-registry", type=Path, metavar="ROOT", help="trusted idle Cargo registry with src and cache")
    parser.add_argument("--sample-mib", type=int, default=16, help="budget per category (default 16 MiB)")
    args = parser.parse_args()
    if args.sample_mib < 1:
        parser.error("sample-mib must be positive")
    progress = {}
    try:
        result = measure(args, progress)
    except (Exception, KeyboardInterrupt) as exc:
        result = dict(schema=1, verified=False, **progress,
                      error=str(exc) if isinstance(exc, InvalidCorpus) else type(exc).__name__)
        if isinstance(exc, OSError):
            result["errno"] = exc.errno
    print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
