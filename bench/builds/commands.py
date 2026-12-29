#!/usr/bin/env python3
"""Exercise the bundled run command with real Cargo and Go compilers on macOS."""
import argparse
from contextlib import ExitStack
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace

from fixtures import checkout, toolchain

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "data"))
from test_mounted import Tool, remove_verified_scratch, require


def check_routes(helper, root, tool, rules, main, trap):
    """Use real mounted stores. Failed selections must not start any child."""
    extra, duplicate = root / "Fast writes", root / "Another match"
    separate = root / "No block sharing"
    for folder in (extra, duplicate):
        tool.check("create", folder, "builds", False, "builds", "2", "--codec", "lz4", "--block-kib", "16")
    separate_config = tool.check("create", separate, "builds", False, "builds", "2",
                                 "--codec", "lz4", "--block-kib", "16", "--dedup", "off")
    require(separate_config["shared_blocks"] is False, "block sharing remained enabled")

    checks = 0
    def route(path, stores, expected=None):
        nonlocal checks
        action = ["/usr/bin/printenv", "SMARTDISK_VOLUME"] if expected else ["/usr/bin/touch", trap]
        result = subprocess.run([helper, "run-build", rules, path, *stores, "--", *action],
                                cwd=root, capture_output=True, text=True)
        if expected:
            require(result.returncode == 0 and result.stdout.strip() == str(expected / "Volume"),
                    "routed to the wrong mounted volume")
        else:
            require(result.returncode == 1 and result.stderr and not os.path.lexists(trap),
                    "unsafe placement ran the command")
        checks += 1

    route("target/example.rlib", [extra, main])  # All offline.
    with ExitStack() as stack:
        for folder in (main, extra):
            tool.check("mount", folder, "builds", True)
            stack.callback(tool.check, "eject", folder, "builds", False)
        route("target/example.rlib", [main, extra], extra)
        route("go-build/example.a", [extra, main], extra)
        route("target/example.rlib", [main])  # Wrong codec and block size.
        route("target/stay.mp4", [main, extra])
        route("target/example.rlib", [extra, extra], extra)
        tool.check("mount", separate, "builds", True)
        stack.callback(tool.check, "eject", separate, "builds", False)
        route("target/cache.shared", [separate, extra], extra)
        route("target/cache.separate", [extra, separate], separate)
        route("target/cache.shared", [separate])
        route("target/cache.separate", [extra])
        route("target/example.rlib", [separate, extra], extra)  # Automatic uses the build default.
        tool.check("mount", duplicate, "builds", True)
        stack.callback(tool.check, "eject", duplicate, "builds", False)
        route("target/example.rlib", [extra, duplicate, main])  # Ambiguous.
        route("target/../example.rlib", [extra])  # Parent traversal.
    for folder in (extra, duplicate, separate, main):
        tool.check("verify", folder, "builds", False)
    return checks


def exercise(helper, root):
    store = root / "Builds & test"
    mount = store / "Volume"
    tool = Tool(helper, root)
    creation = tool.check("create", store, "builds", False, "builds", "2")
    versions = {}
    trees = {}
    settings = SimpleNamespace(placement="runner", git_worktrees=True, jobs=4)
    trap = root / "must remain absent"
    rules = root / "Build rules.json"
    entries = [dict(patterns=["rlib", "a"], action="volume", extension="builds", codec="lz4", blockKiB=16),
               dict(patterns=["shared"], action="volume", extension="builds", codec="lz4",
                    blockKiB=16, deduplicate=True),
               dict(patterns=["separate"], action="volume", extension="builds", codec="lz4",
                    blockKiB=16, deduplicate=False),
               dict(patterns=["mp4"], action="native")]
    for lang in ("rust", "go"):
        tools = toolchain(lang, versions)
        folder = root / (lang + " checkouts")
        folder.mkdir()
        for suffix in ("a", "b"):
            tree = checkout(folder, suffix, lang, tools, settings, None, "first-" + suffix, mount)
            expected = {key: tree.env[key] for key in
                        ("CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR", "GOCACHE", "SMARTDISK_VOLUME")}
            for key in expected:
                tree.env[key] = str(trap)
            prefix = [helper, "run", store, "--"]
            if suffix == "b":
                entries.append(dict(folder=str(tree.root), patterns=["*"], action="volume",
                                    extension="builds", codec="lzbitmap", blockKiB=64))
                artifact = "target/example.rlib" if lang == "rust" else "go-build/example.a"
                prefix = [helper, "run-build", rules, artifact, store, "--"]
            tree.command = [*prefix, *tree.command]
            trees[lang, suffix] = tree, expected

    rules.write_text(json.dumps(dict(version=1, rules=entries)))
    route_checks = check_routes(helper, root, tool, rules, store, trap)
    previous = {}
    builds = 0
    checkpoints = []
    for phase in ("first", "after-remount", "final"):
        tool.check("mount", store, "builds", True)
        try:
            for key, (tree, expected) in trees.items():
                lang, suffix = key
                if phase != "first":
                    require(sha256(tree.binary.read_bytes()).hexdigest() == previous[key],
                            "previous binary changed")
                tree.build()
                builds += 1
                if phase != "final":
                    tree.build(phase + "-edit-" + suffix)
                    builds += 1
                previous[key] = sha256(tree.binary.read_bytes()).hexdigest()
                require(not os.path.lexists(trap), "a preexisting build setting leaked through")
                require(not (tree.root / "target").exists(), "Cargo used the source checkout")
                paths = ("CARGO_TARGET_DIR", "CARGO_BUILD_BUILD_DIR") if lang == "rust" else ("GOCACHE",)
                for name in paths:
                    folder = Path(expected[name])
                    require(folder.is_dir() and folder.stat().st_dev == mount.stat().st_dev and
                            any(folder.iterdir()), "expected build output missing from volume")
                if lang == "go":
                    cache = subprocess.check_output([*tree.command[:tree.command.index("--") + 2],
                                                     "env", "GOCACHE"], env=tree.env, cwd=tree.root, text=True)
                    require(cache.strip() == expected["GOCACHE"], "Go used a different cache")
            status = tool.check("checkpoint", store, "builds", True)
            require(not status["metrics"]["errors"] and not status.get("storage_error"),
                    "storage error during command")
            checkpoints.append(status["physical_bytes"])
        finally:
            tool.check("eject", store, "builds", False)
        tool.check("verify", store, "builds", False)
    return dict(verified=True, engine=creation["engine"], engine_build=creation["engine_build"],
                versions=versions, checked_builds=builds, checked_routes=route_checks,
                rule_builds=builds // 2, physical_bytes=checkpoints)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--tool", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    root = Path(tempfile.mkdtemp(prefix="smartdisk-commands-", dir=args.scratch.resolve(strict=True)))
    info = root.stat()
    try:
        result = exercise(args.tool.resolve(strict=True), root)
        remove_verified_scratch(root, (info.st_dev, info.st_ino))
        print(json.dumps(result))
    except BaseException:
        print("Retained command test", root, file=sys.stderr)
        raise
