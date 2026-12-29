#!/usr/bin/env python3
"""Opt-in macOS integration probe. Creates, mounts and ejects only fresh test stores."""
import argparse
import hashlib
import json
import mmap
import os
import plistlib
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

sys.dont_write_bytecode = True
from workloads import make_workload, require

EXTENSIONS = ("development", "builds", "databases")
CAPACITY = 2 * 1024**3


def sharing(status):
    """Retain only verified counters, never paths or checksums of private data."""
    raw = status["sharing"]
    keys = ("slots", "objects", "stored_bytes", "unshared_bytes")
    require(all(type(raw[key]) is int and raw[key] >= 0 for key in keys), "invalid sharing measurements")
    slots, objects, stored, unshared = (raw[key] for key in keys)
    require(objects <= slots <= status["capacity_bytes"] // status["block_bytes"]
            and (objects == 0) == (slots == 0) == (stored == 0)
            and objects <= stored <= objects * status["block_bytes"]
            and slots - objects <= unshared - stored <= (slots - objects) * status["block_bytes"]
            and (status["shared_blocks"] or slots == objects), "inconsistent sharing measurements")
    return {key: raw[key] for key in keys}


def mount_table():
    # The source field of local transport mounts is private. Keep mountpoints only.
    table = {}
    for line in subprocess.check_output(["/sbin/mount"], text=True).splitlines():
        left, separator, options = line.rpartition(" (")
        if separator and " on " in left:
            name = left.split(" on ", 1)[1].replace("\\040", " ")
            table[name] = options.split(",")[0].rstrip(")")
    require("/" in table, "Cannot verify the macOS mount table")
    return table


def check_online(store):
    table = mount_table()
    for name, expected in ((".transport", "nfs"), ("Volume", "apfs")):
        path = store / name
        require(not path.is_symlink() and os.path.ismount(path), f"{name} is not a mounted directory")
        require(table.get(str(path)) == expected, f"{name} has no {expected} mount")
    require((store / "Volume").stat().st_dev != store.stat().st_dev, "Mount did not change the device")


def check_offline(directory):
    table = mount_table()
    require(not any(path == str(directory) or path.startswith(str(directory) + "/") for path in table),
            "A mount is still present in the test directory")
    for child in (directory / ".transport", directory / "Volume"):
        require(not child.is_symlink() and not os.path.ismount(child), "Unexpected mountpoint remains")


def remove_verified_scratch(root, identity):
    # Never call recursive deletion on an active mount, even if the helper says it ejected.
    info = root.lstat()
    require(not root.is_symlink() and (info.st_dev, info.st_ino) == identity,
            "The test directory was replaced")
    check_offline(root)
    images = plistlib.loads(subprocess.check_output(["/usr/bin/hdiutil", "info", "-plist"]))
    require(isinstance(images.get("images"), list), "Cannot verify attached disk images")
    require(not any(root.name in str(image) for image in images["images"]), "Test image is still attached")
    for parent, dirs, _ in os.walk(root, followlinks=False):
        for name in dirs:
            path = Path(parent, name)
            require(path.lstat().st_dev == info.st_dev and not path.is_symlink() and not os.path.ismount(path),
                    "Unexpected mount or link under the test directory")
    shutil.rmtree(root)


class Tool:
    def __init__(self, executable, root):
        self.executable = executable
        self.root = root

    def invoke(self, action, store, *args, reject=False):
        require(store.parent == self.root and not store.is_symlink(), "Invalid test store path")
        # A serving child may inherit stdout. Use regular files so its lifetime
        # cannot delay receiving the CLI's result after the parent exits.
        with tempfile.TemporaryFile(dir=self.root) as out, tempfile.TemporaryFile(dir=self.root) as err:
            result = subprocess.run([self.executable, action, store, *args],
                                    stdin=subprocess.DEVNULL, stdout=out, stderr=err)
            require(result.returncode >= 0, f"{action} helper exited on a signal")
            if reject:
                require(result.returncode != 0, f"{action} unexpectedly succeeded on {store.name}")
                return
            err.seek(0)
            require(result.returncode == 0, f"{action} failed. " + err.read(2048).decode(errors="replace"))
            out.seek(0)
            return json.load(out)

    def check(self, action, store, extension, mounted, *args):
        data = self.invoke(action, store, *args)
        require(data["id"] == extension, f"{action} selected the wrong extension")
        require(data["mounted"] is mounted, f"{action} reported the wrong mount state")
        require(Path(data["path"]) == store, f"{action} returned a different store")
        require(Path(data["mountpoint"]) == store / "Volume", f"{action} returned a different mountpoint")
        require(data["capacity_bytes"] == CAPACITY, f"{action} changed the volume capacity")
        require(type(data["physical_bytes"]) is int and data["physical_bytes"] >= 0,
                f"{action} has invalid backing space")
        if data.get("used_bytes") is not None:
            require(type(data["used_bytes"]) is int and 0 <= data["used_bytes"] <= CAPACITY,
                    f"{action} has invalid used space")
        if mounted:
            check_online(store)
        else:
            check_offline(store)
        return data


def reject_invalid_inputs(tool):
    ordinary = tool.root / "ordinary"
    ordinary.mkdir()
    marker = ordinary / "marker"
    marker.write_bytes(b"keep")
    for action in ("status", "mount", "verify", "eject"):
        tool.invoke(action, ordinary, reject=True)
    tool.invoke("create", ordinary, "builds", "2", reject=True)
    require(marker.read_bytes() == b"keep", "Unexpected changes to an unrelated directory")
    for name, category, size in (("invalid-id", "unregistered", "2"), ("invalid-size", "builds", "0")):
        tool.invoke("create", tool.root / name, category, size, reject=True)
    check_offline(tool.root)


def table_fingerprint(directory):
    uri = (directory / "events.sqlite").as_uri() + "?mode=rw"
    digest = hashlib.sha256()
    with closing(sqlite3.connect(uri, uri=True)) as db:
        require(list(db.execute("PRAGMA integrity_check")) == [("ok",)], "SQLite integrity failure")
        for row in db.execute("SELECT * FROM events ORDER BY id"):
            digest.update(json.dumps(row).encode())
    return digest.hexdigest()


def write_files(directory):
    directory.mkdir()
    (directory / "empty.log").touch()
    original = directory / "draft.rs"
    final = directory / "saved.rs"
    data = bytearray(b"pub fn data() -> u64 { 42 }\n" * 80000)
    data.extend(random.Random(773).randbytes(128 * 1024 + 37))
    original.write_bytes(data)
    final.write_bytes(b"old version")
    os.replace(original, final)
    os.link(final, directory / "hard.rs")
    (directory / "relative.rs").symlink_to("saved.rs")
    with final.open("r+b") as handle:
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_WRITE) as pages:
            at = 128 * 1024 - 3
            pages[at:at + 8] = data[at:at + 8] = b"boundary"
            pages.flush()
        os.fsync(handle.fileno())
    script = directory / "executable.sh"
    script.write_bytes(b"#!/bin/sh\necho smartdisk-ok\n")
    script.chmod(0o700)
    make_workload("wal", 1729, quick=True)(directory, {})
    return data, table_fingerprint(directory)


def verify_files(directory, data, fingerprint):
    require((directory / "empty.log").read_bytes() == b"", "Empty file did not survive")
    require(not (directory / "draft.rs").exists(), "Old name reappeared after rename")
    final = directory / "saved.rs"
    duplicate = directory / "hard.rs"
    symbolic = directory / "relative.rs"
    require(os.path.samefile(final, duplicate) and final.stat().st_nlink == 2, "Hard link mismatch")
    require(os.readlink(symbolic) == "saved.rs", "Symbolic link target changed")
    require(final.read_bytes() == data == duplicate.read_bytes() == symbolic.read_bytes(), "Edited data changed")
    require(subprocess.check_output([directory / "executable.sh"]) == b"smartdisk-ok\n", "Execution failed")
    require(table_fingerprint(directory) == fingerprint, "SQLite contents changed")


def exercise(tool, extension):
    store = tool.root / extension
    folder = store / "Volume" / "proof"
    before = tool.check("create", store, extension, False, extension, "2")
    tool.check("status", store, extension, False)
    tool.check("mount", store, extension, True)
    tool.check("status", store, extension, True)
    for action in ("mount", "verify"):
        tool.invoke(action, store, reject=True)
    tool.invoke("create", store, extension, "2", reject=True)
    tool.check("status", store, extension, True)
    data, fingerprint = write_files(folder)
    verify_files(folder, data, fingerprint)
    with (folder / "saved.rs").open("rb") as held:
        tool.invoke("eject", store, reject=True)
        require(held.read(64) == data[:64], "Open descriptor failed after busy eject")
    tool.check("status", store, extension, True)
    tool.check("eject", store, extension, False)
    after = tool.check("verify", store, extension, False)
    tool.check("mount", store, extension, True)
    verify_files(folder, data, fingerprint)
    tool.check("eject", store, extension, False)
    tool.check("status", store, extension, False)
    tool.check("verify", store, extension, False)
    return {"id": extension, "capacity_bytes": CAPACITY, "initial_physical_bytes": before["physical_bytes"],
            "first_eject_physical_bytes": after["physical_bytes"], "verified": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", type=Path, default=Path(".build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume"))
    parser.add_argument("--root", type=Path, default=Path(tempfile.gettempdir()))
    parser.add_argument("--extensions", nargs="+", choices=EXTENSIONS, default=EXTENSIONS)
    args = parser.parse_args()
    if sys.platform != "darwin" or not args.tool.is_file() or not os.access(args.tool, os.X_OK):
        parser.error("Requires macOS and an executable smartdisk-volume helper")
    if not args.root.is_dir() or len(set(args.extensions)) != len(args.extensions):
        parser.error("Provide an existing scratch parent and distinct extensions")
    # No unconditional cleanup. Preserve a failed mount and its backing files for recovery.
    root = Path(tempfile.mkdtemp(dir=args.root.resolve(), prefix="smartdisk-mounted-"))
    info = root.lstat()
    tool = Tool(args.tool.resolve(), root)
    results = []
    print(f"Temporary test root {root}", file=sys.stderr, flush=True)
    try:
        reject_invalid_inputs(tool)
        for extension in args.extensions:
            print(f"Testing {extension}", file=sys.stderr, flush=True)
            results.append(exercise(tool, extension))
        remove_verified_scratch(root, (info.st_dev, info.st_ino))
    except Exception as exc:
        print(json.dumps({"verified": False, "error": f"{type(exc).__name__}: {exc}",
                          "preserved_root": str(root), "extensions": results}, indent=2))
        return 1
    print(json.dumps({"verified": True, "extensions": results}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
