# Mounted volume lifecycle checks

Run this serial suite on macOS 26 or later as your login user. Use Python 3.9 or later with SQLite 3.37 or newer and a built volume helper. Choose an existing local scratch parent outside any SmartDisk volume.

```sh
python3 -B bench/lifecycle/run.py \
  --tool "$PWD/.build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume" \
  --scratch "$TMPDIR"
```

The suite makes a fresh private directory and a sparse 1 GiB builds image. It prints the location and per-group results to stderr. A successful run confirms the owner released both mounts, removes the fixture and emits JSON on stdout. A failed run returns a nonzero exit code and retains the directory for investigation. If an owner remains, the suite attempts a normal eject. Keep the directory intact until both mounts have been released.

## Coverage

- Existing destinations, symlinks and a nonempty mount point are rejected. Exclusive owner locks block competing operations before and during a session.
- The mounted tool refuses a second mount, offline verification and compaction. A busy eject leaves a file readable. Retrying after close succeeds.
- An external Disk Utility eject of the disposable APFS volume leaves cleanup pending. The helper refuses further work until Eject releases the private transport.
- The test starts one foreground `serve` child directly, verifies its startup reply and live status, and sends SIGTERM to that child alone. The service must exit successfully and leave the image verifiable. The test never forces an eject.
- A command issued through `run` sees the caller's working directory and arguments. It receives consistent, separate Cargo directories for two worktrees and one shared Go cache. The caller gets exit code 37. This checks the launch environment without compiling a project.
- The test models an interrupted operation by restoring the actual marker bytes to a detached store. Malformed markers and symlinks remain untouched. A valid marker blocks remount until verification. The original bytes survive verification, compaction and remount.
- Damage is injected into a separate offline copy only. SQLite integrity must still pass while the helper rejects both verification and compaction and retains the recovery marker.
- Two clean, fully checkpointed copies start with only `image.sdb` and an empty `.transport` directory. The suite tries status first on one and verification first on the other. Always preserve the entire backing folder for real backups. A nonempty WAL may contain committed changes.
- An offline SQLite writer commits a page-one change and exits without closing the connection. Status and a blocked mount must leave the main file, nonempty WAL and recovery marker byte-identical until Verify. Another interrupted fixture omits the journal and must show a warning across repeated status calls. A missing journal alone cannot distinguish a clean checkpoint from lost writes.

The controlled shutdown and marker simulation do not establish recovery after a sudden power loss or an unexpected loss of the live transport. The [unmounted recovery probe](../recovery/) covers separate transaction and process-failure cases.
