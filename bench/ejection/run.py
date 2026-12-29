#!/usr/bin/env python3
"""Drive the real Swift eject state machine without creating a disk or mount."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


HERE = Path(__file__).resolve().parent
SOURCE = HERE.parents[1] / "Sources"


def require(condition, context):
    if not condition:
        raise AssertionError(context)


def build(folder):
    shutil.copyfile(HERE / "TestPackage.swift", folder / "Package.swift")
    modules = folder / "Sources"
    for name in ("SmartDiskKit", "Development", "Builds", "Databases", "GoCaches", "RustCaches", "SmartDiskEngine"):
        dst = modules / name
        dst.mkdir(parents=True)
        for file in (SOURCE / name).glob("Registry.swift" if name == "SmartDiskEngine" else "*.swift"):
            shutil.copyfile(file, dst / file.name)
    for name in ("VolumeSupport", "ImageStore", "LocalTransport"):
        dst = modules / name
        shutil.copytree(SOURCE / name / "include", dst / "include")
        if name != "VolumeSupport":
            # Import the production ABI without linking the implementations.
            (dst / "header.c").write_text(f'#include "{name}.h"\n')

    control = modules / "VolumeSupport"
    with (control / "include" / "VolumeSupport.h").open("a") as header:
        header.write("\nint test_disk(int mounting);\n")
    replace = ("sd_accept_command", "sd_mount_kind", "sd_flush_volume", "sd_mark_clean")
    preamble = "".join(f"#define {fn} original_{fn}\n" for fn in replace)
    (control / "Service.c").write_text(preamble + (SOURCE / "VolumeSupport" / "Service.c").read_text())
    shutil.copyfile(HERE / "Boundary.c", control / "Boundary.c")

    probe = modules / "EjectProbe"
    probe.mkdir()
    for file in ("Service.swift", "Workspace.swift"):
        shutil.copyfile(SOURCE / "VolumeCLI" / file, probe / file)
    # Keep Problem, check and checkedDescriptor. Exclude the real disk tool.
    prefix, token, _ = (SOURCE / "VolumeCLI" / "Commands.swift").read_text().partition("enum DiskTool {")
    require(token and "diskutil" not in prefix, "DiskTool boundary changed")
    (probe / "Commands.swift").write_text(prefix)
    shutil.copyfile(HERE / "main.swift", probe / "main.swift")
    subprocess.run(["swift", "build", "--product", "EjectProbe", "-j", "2"],
                   check=True, cwd=folder, stdout=sys.stderr)
    return folder / ".build" / "debug" / "EjectProbe"


def status(raw, expected):
    obj = json.loads(raw)
    mounted, pending, warning = {
        "live": (True, False, False),
        "damaged": (True, True, True),
        "closing": (False, True, False),
        "unknown": (False, True, True),
        "clean": (False, False, False),
    }[expected]
    require(obj["mounted"] is mounted and obj["cleanup_pending"] is pending and
            bool(obj.get("storage_error")) is warning and obj["verification_required"] is False,
            (expected, obj))
    return obj


def check_reply(raw, expected):
    if expected.startswith("!"):
        require(raw.startswith("!") and expected[1:] in raw, (expected, raw))
    else:
        value = status(raw, expected)
        if expected == "damaged" and value["metrics"]["errors"]:
            require("Stop writing" in value["storage_error"], value)


def test(probe, root, name, sequence, replies, events, *, clean=False, exit_code=0):
    work = root / name
    work.mkdir()
    (work / ".transport").mkdir()
    (work / "Volume").mkdir()
    image = work / "image.sdb"
    image.write_bytes(b"test fixture only")
    env = dict(os.environ, SMARTDISK_TEST_CASE=name, SMARTDISK_TEST_STEPS=sequence,
               SMARTDISK_TEST_FIXTURE=str(work))
    proc = subprocess.run([probe], cwd=work, env=env, capture_output=True, text=True)
    observed = (work / "events").read_text().split() if (work / "events").exists() else []
    require(proc.returncode == exit_code and observed == events.split(),
            (name, proc.returncode, proc.stderr, proc.stdout, observed, events))
    check_reply(proc.stdout, "!Cleanup is pending" if name == "partial-attach" else "live")
    require(len(sequence) == len(replies), name)
    for index, (action, expected) in enumerate(zip(sequence, replies)):
        path = work / f"reply-{index}"
        if action == "!":
            require(not path.exists() and expected is None, name)
        else:
            check_reply(path.read_text(), expected)

    marker = work / ".needs-verification"
    if clean:
        require(not os.path.lexists(marker), name)
    else:
        require(marker.is_file() and b"pending verification" in marker.read_bytes(), name)
    require(not os.path.lexists(work / ".service"), name)
    with (work / ".lock").open("rb") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
    require(image.read_bytes() == b"test fixture only", name)
    print("PASS", name, file=sys.stderr)
    return name


def run(probe, root):
    passed = []

    def case(name, actions, replies, events, **options):
        passed.append(test(probe, root, name, actions, replies, "attach " + events, **options))

    failure = "!Final storage flush failed"
    release = "unmount stop final close"
    eject = "eject " + release
    normal = "flush checkpoint " + eject
    success = normal + " clean"

    case("baseline", "e", ["clean"], success, clean=True)
    case("latched", "se", ["damaged", failure], eject)
    case("latched-busy", "se", ["damaged", failure], eject)
    case("fatal-flush", "e", [failure], "flush " + eject)
    case("fatal-checkpoint", "e", [failure], normal)
    case("busy-disk", "ese", ["!Simulated eject", "damaged", failure], "eject " + eject)
    detail = "Storage write failed at byte 9893314560 for 1048576 bytes during host disk"
    case("write-error", "sce", ["damaged", "!" + detail, "!Ejected after a storage error. " + detail],
         "flush checkpoint " + normal)
    case("final-error", "e", [failure], normal)
    case("close-error", "e", [failure], normal)
    case("marker-error", "e", ["!Recording a clean eject"], success)
    case("retry-flush", "ese", ["!Flushing APFS", "live", "clean"], "flush " + success, clean=True)
    case("busy-checkpoint", "ese", ["!Flushing the backing image", "live", "clean"],
         "flush checkpoint " + success, clean=True)
    case("busy-transport", "ese", ["!Unmounting the local transport", "closing", "clean"],
         "flush checkpoint eject unmount " + release + " clean", clean=True)
    case("busy-final", "ese", ["!backing store is busy", "closing", "clean"],
         "flush checkpoint eject unmount stop final final close clean", clean=True)
    case("partial-attach", "sex", ["unknown", "!mounted device changed", "clean"],
         "external " + release + " clean", clean=True)
    case("signal-clean", "!", [None], success, clean=True)
    case("signal-error", "!", [None], normal, exit_code=1)
    return {"verified": True, "mounted": False, "cases": passed}


if __name__ == "__main__":
    require(sys.platform == "darwin", "Requires macOS with APFS-backed /private/tmp")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="smartdisk-ejection-", dir="/private/tmp") as folder:
        work = Path(folder)
        print(json.dumps(run(build(work), work)))
