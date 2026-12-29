"""Serial macOS end-to-end checks. Only operate on a newly created SmartDisk store."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import select
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing


def check(condition, detail):
    if not condition:
        raise AssertionError(detail)


def command(args, cwd, *, code=0, error=None):
    # communicate(timeout=...) leaves the child alone on timeout. A hung mount
    # needs investigation. Never forcibly stop a process that could own it.
    proc = subprocess.Popen(args, cwd=cwd, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out, err = proc.communicate(timeout=200)
    expected = proc.returncode == code if error is None else proc.returncode == 1 and error in err
    check(expected, f"{args!r} exited {proc.returncode}, stdout={out!r}, stderr={err!r}")
    if error is not None:
        check(not out, f"failure included unexpected success output {out!r}")
    return out


class Lifecycle:
    def __init__(self, tool, work):
        self.tool = tool
        self.work = work
        self.root = work / "builds store"
        self.mount = self.root / "Volume"
        self.marker = self.root / ".needs-verification"
        self.socket = self.root / ".service"
        self.lock = self.root / ".lock"
        self.payload = os.urandom(65539)
        self.sample = self.mount / "lifecycle.bin"
        self.passed = []

    def passed_check(self, name):
        self.passed.append(name)
        print("PASS", name, file=sys.stderr, flush=True)

    def invoke(self, action, *args, root=None, error=None, code=0, cwd=None):
        return command([self.tool, action, root or self.root, *args], cwd or self.work,
                       code=code, error=error)

    def state(self, action="status", *args, mounted=False, pending=False, verify=False, root=None):
        store = root or self.root
        data = json.loads(self.invoke(action, *args, root=store))
        check(data["path"] == str(store) and data["mountpoint"] == str(store / "Volume"), data)
        check(data["mounted"] is mounted and data["cleanup_pending"] is pending and
              data["verification_required"] is verify, data)
        check(data["id"] == "builds" and data["capacity_bytes"] == 1 << 30, data)
        check(data["physical_bytes"] > 0, data)
        if mounted:
            check(os.path.ismount(self.mount) and not self.mount.is_symlink(), data)
            check(self.socket.is_socket() and self.marker.is_file(), data)
            m = data["metrics"]
            check(m["heap_blocks_in_use"] > 0 and m["heap_bytes_in_use"] > 0 and
                  m["heap_bytes_allocated"] > 0, "missing heap sample")
        return data

    def offline(self):
        self.state()
        check(not os.path.lexists(self.socket) and not os.path.lexists(self.marker), "owner remnants")
        for path in (self.mount, self.root / ".transport"):
            check(not os.path.ismount(path), f"still attached at {path}")
        with self.lock.open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def guard_paths(self):
        alias = self.work / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        self.invoke("status", root=alias, error="private SmartDisk folder")
        target = self.work / "target"
        target.mkdir()
        (target / "image.sdb").symlink_to(self.root / "image.sdb")
        self.invoke("status", root=target, error="private SmartDisk file")
        self.mount.mkdir(exist_ok=True)
        local = self.mount / "keep.bin"
        local.write_bytes(self.payload)
        self.invoke("mount", error="contains local files")
        check(local.read_bytes() == self.payload, "local file changed")
        local.unlink()
        self.mount.rmdir()
        self.mount.symlink_to(target, target_is_directory=True)
        self.invoke("mount", error="private SmartDisk folder")
        self.mount.unlink()
        self.offline()
        self.passed_check("symlinks and occupied mount point refused")

    def guard_owner(self):
        with self.lock.open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.invoke("mount", error="Locking this volume")
            for action in ("verify", "compact"):
                self.invoke(action, error="Opening the volume exclusively")
            check(not os.path.lexists(self.socket), "competing mount opened a socket")
        self.offline()
        self.passed_check("offline owner lock serializes mount, verify and compact")

    def active_owner(self, pending=False):
        check(self.socket.is_socket(), "missing service socket")
        with self.lock.open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("helper lost its owner lock")
        before = self.socket.stat().st_ino
        self.invoke("mount", error="still attached")
        for action in ("verify", "compact"):
            self.invoke(action, error="Opening the volume exclusively")
        self.state(mounted=not pending, pending=pending)
        check(self.socket.stat().st_ino == before, "competing request replaced the socket")

    def build_environment(self):
        probe = """import json, os, sys
keys = ('SMARTDISK_VOLUME', 'CARGO_TARGET_DIR', 'CARGO_BUILD_BUILD_DIR', 'GOCACHE')
print(json.dumps([os.getcwd(), sys.argv[1], *[os.environ[key] for key in keys]]))
sys.exit(37)
"""
        results = []
        for checkout in ("checkout a", "checkout b", "checkout a"):
            cwd = self.work / checkout
            cwd.mkdir(exist_ok=True)
            output = self.invoke("run", "--", sys.executable, "-IB", "-c", probe,
                                 "one argument", cwd=cwd, code=37)
            path, arg, mount, target, build, cache = json.loads(output)
            check(path == str(cwd) and arg == "one argument" and mount == str(self.mount), output)
            target, build = Path(target), Path(build)
            check(target.parent.parent == self.mount / "cargo" and target.name == "target", output)
            check(build == target.parent / "intermediates" and Path(cache) == self.mount / "go-build",
                  output)
            results.append(target)
        check(results[0] == results[2] and results[0] != results[1], results)
        self.passed_check("run preserves cwd, arguments, exit 37, per-checkout Cargo and shared Go cache")
        arguments = [b"", b"--", b"\xff\x80", b"a\nb", b"'\t $()"]
        encoded = self.invoke("run", "--", sys.executable, "-IB", "-c",
                              "import os,sys; print(','.join(os.fsencode(x).hex() for x in sys.argv[1:]))",
                              *arguments)
        check(encoded.strip() == ",".join(x.hex() for x in arguments), "command argument bytes changed")
        self.invoke("run", "--", "", error="Usage:")
        self.invoke("run", "--", self.work / "does-not-exist", error="Could not run")
        self.passed_check("empty, non-UTF-8 and literal arguments reach the child unmodified")

    def pinned_command(self):
        # The child has no file on the volume except the descriptor inherited
        # from run. Its own working directory is on the native filesystem.
        probe = "import sys; print('ready', flush=True); sys.stdin.read(1)"
        child = subprocess.Popen([self.tool, "run", self.root, "--", sys.executable, "-IB", "-c", probe],
                                 cwd=self.work, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            check(select.select([child.stdout], [], [], 60)[0] and child.stdout.readline() == "ready\n",
                  "the pinned command did not start")
            self.invoke("eject", error="Disk Utility failed")
            self.state(mounted=True)
        finally:
            child.stdin.close()
            child.stdout.close()
            check(child.wait(timeout=60) == 0, "the pinned command failed")
        self.passed_check("ordinary eject refuses a volume pinned by a child command")

    def busy_eject(self):
        self.state("mount", mounted=True)
        self.active_owner()
        self.passed_check("live owner refuses another mount, verify and compact")
        self.build_environment()
        self.pinned_command()
        with self.sample.open("xb") as pin:
            pin.write(self.payload)
            pin.flush()
            os.fsync(pin.fileno())
            self.state("checkpoint", mounted=True)
            self.invoke("eject", error="Disk Utility failed")
            self.state(mounted=True)
            check(self.sample.read_bytes() == self.payload, "busy eject changed data")
        self.state("eject")
        self.offline()
        self.passed_check("busy eject leaves data accessible and succeeds after close")

    def external_eject(self):
        self.state("mount", mounted=True)
        check(self.sample.read_bytes() == self.payload, "remount lost data")
        self.state("checkpoint", mounted=True)
        # Only the APFS mount just returned by this private store is eligible.
        command(["/usr/sbin/diskutil", "eject", self.mount], self.work)
        self.state(pending=True)
        self.active_owner(pending=True)
        self.invoke("checkpoint", error="detached externally")
        self.invoke("run", "--", "/usr/bin/true", error="Mount this volume")
        self.state("eject")
        self.offline()
        self.passed_check("external APFS eject exposes pending cleanup and retry releases transport")

    def graceful_shutdown(self):
        # The owner is our own unreaped child. Never select by process name,
        # process group, command-line search or a PID read from the store.
        child = subprocess.Popen([self.tool, "serve", self.root], cwd=self.work,
                                 start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        with child.stdout as ready:
            check(select.select([ready], [], [], 90)[0], "service did not respond")
            reply = json.loads(ready.read(65536))
        check(reply["path"] == str(self.root) and reply["mounted"] is True, reply)
        self.state(mounted=True)
        marker = self.marker.read_bytes()
        check(marker and child.poll() is None, "child unexpectedly exited")
        child.send_signal(signal.SIGTERM)
        check(child.wait(timeout=90) == 0, "graceful termination failed")
        self.offline()
        self.state("verify")
        self.passed_check("SIGTERM to the disposable owner performs a normal eject")
        return marker

    def marker_recovery(self, valid):
        self.offline()
        with self.marker.open("xb") as f:
            f.write(valid + b"extra")
        for action in ("status", "mount", "verify", "compact"):
            self.invoke(action, error="verification marker is invalid")
        check(self.marker.read_bytes() == valid + b"extra", "invalid marker was altered")
        self.marker.unlink()
        other = self.work / "private file"
        other.write_bytes(valid)
        self.marker.symlink_to(other)
        self.invoke("verify", error="verification marker is invalid")
        check(self.marker.is_symlink() and other.read_bytes() == valid, "marker symlink followed")
        self.marker.unlink()
        self.passed_check("invalid and symlink verification markers remain untouched")
        # Model an interrupted operation offline with the exact bytes emitted
        # by this helper. No process or mount is interrupted to create it.
        with self.marker.open("xb") as f:
            f.write(valid)
        self.state(verify=True)
        self.invoke("mount", error="Verify this volume")
        self.state(verify=True)
        self.state("verify")
        self.offline()
        self.state("compact")
        self.offline()
        self.state("mount", mounted=True)
        check(self.sample.read_bytes() == self.payload, "recovery changed user bytes")
        self.state("eject")
        self.offline()
        self.passed_check("pending verification blocks mount until offline verification and data survives")

    def copy_offline(self, name, *, with_wal=False):
        self.offline()
        copy = self.work / name
        copy.mkdir()
        (copy / ".transport").mkdir()
        image = copy / "image.sdb"
        with self.lock.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            wal = self.root / "image.sdb-wal"
            check(not wal.exists() or wal.stat().st_size == 0, "uncheckpointed source")
            shutil.copyfile(self.root / "image.sdb", image)
            if with_wal and wal.exists():
                shutil.copyfile(wal, copy / wal.name)
        check(not image.samefile(self.root / "image.sdb"), "source and copy must be independent")
        return copy

    def restore_checkpoint(self):
        # Exercise both entry points first. A successful status can recreate
        # SQLite sidecars and otherwise mask a broken direct verification.
        for first in ("status", "verify"):
            copy = self.copy_offline("restore " + first)
            check(set(p.name for p in copy.iterdir()) == {"image.sdb", ".transport"}, copy)
            self.state(first, root=copy)
            self.state("verify" if first == "status" else "status", root=copy)
        self.passed_check("status and verify accept a clean checkpoint without SQLite sidecars")

    def interrupted_wal(self, valid):
        # Commit a harmless page-one change on a disposable offline copy, then
        # exit without closing SQLite. No mounted owner is stopped.
        copy = self.copy_offline("interrupted journal")
        database = copy / "image.sdb"
        wal = copy / "image.sdb-wal"
        marker = copy / ".needs-verification"
        marker.write_bytes(valid)
        command([sys.executable, "-c", """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
db.execute("PRAGMA wal_autocheckpoint=0")
db.execute("PRAGMA user_version=91283")
db.commit()
os._exit(85)
""", database], self.work, code=85)
        original = {p: p.read_bytes() for p in (database, wal, marker)}
        check(len(original[wal]) > 32, "fixture lacks a committed WAL frame")
        for action in ("status", "mount", "status"):
            if action == "mount":
                self.invoke(action, root=copy, error="Verify this volume")
            else:
                state = self.state(root=copy, verify=True)
            check(all(p.exists() and p.read_bytes() == content for p, content in original.items()),
                  f"{action} altered the offline main file, journal or recovery marker")
            if action == "status":
                check("Preserve" in state["recovery_notice"], "missing recovery guidance")
        checked = self.state("verify", root=copy)
        check("recent" in checked["recovery_notice"], "missing recency caveat after interrupted verification")
        with closing(sqlite3.connect(database)) as db:
            check(db.execute("PRAGMA user_version").fetchone()[0] == 91283, "lost committed journal frame")
        self.passed_check("status and refused mount preserve main, WAL and marker before recovery")

        copy = self.copy_offline("interrupted without journal")
        (copy / ".needs-verification").write_bytes(valid)
        for _ in range(2):
            state = self.state(root=copy, verify=True)
            check("no recorded journal data" in state["recovery_notice"], "missing journal caveat")
        self.state("verify", root=copy)
        check("recovery_notice" not in self.state(root=copy), "notice persisted on a clean status")
        self.passed_check("interrupted volume without a journal warns before verification")

    def damaged_copy(self):
        copy = self.copy_offline("damaged offline copy", with_wal=True)
        image = copy / "image.sdb"
        copy_wal = copy / "image.sdb-wal"
        self.state("verify", root=copy)
        with closing(sqlite3.connect(image)) as db:
            row, data = db.execute("SELECT rowid,payload FROM objects LIMIT 1").fetchone()
            db.execute("UPDATE objects SET payload=? WHERE rowid=?", (bytes([data[0] ^ 1]) + data[1:], row))
            db.commit()
            check(db.execute("PRAGMA integrity_check").fetchone() == ("ok",), "invalid SQLite fixture")
            check(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0, "checkpoint failed")
        # Python's SQLite may remove the empty WAL at close. macOS read-only
        # SQLite needs it present before it can even inspect this copied image.
        if not copy_wal.exists():
            copy_wal.touch(exist_ok=False)
        for action in ("verify", "compact"):
            self.invoke(action, root=copy, error="Verifying the stored blocks")
            self.state(root=copy, verify=True)
        self.state("verify")
        self.offline()
        self.passed_check("damaged offline copy stays marked after failed verify and compact")

    def run(self):
        self.state("create", "builds", "1")
        self.invoke("create", "builds", "1", error="already exists")
        self.invoke("run", "--", "/usr/bin/true", error="Mount this volume")
        self.guard_paths()
        self.guard_owner()
        self.busy_eject()
        self.external_eject()
        marker = self.graceful_shutdown()
        self.marker_recovery(marker)
        self.interrupted_wal(marker)
        self.damaged_copy()
        self.restore_checkpoint()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", type=Path, required=True, help="absolute path to smartdisk-volume")
    parser.add_argument("--scratch", type=Path, required=True, help="existing local scratch parent")
    args = parser.parse_args()
    if sys.platform != "darwin" or os.geteuid() == 0:
        parser.error("run as an ordinary user on macOS")
    if not args.tool.is_absolute() or not args.tool.is_file() or not os.access(args.tool, os.X_OK):
        parser.error("--tool must name an executable by absolute path")
    if not args.scratch.is_dir():
        parser.error("--scratch must be an existing directory")
    os.umask(0o077)
    work = Path(tempfile.mkdtemp(dir=args.scratch.resolve(), prefix="smartdisk-lifecycle-"))
    print(f"Private fixture at {work}", file=sys.stderr, flush=True)
    suite = Lifecycle(args.tool.resolve(), work)
    try:
        suite.run()
    except BaseException:
        # Keep all evidence on failure and retry only a normal clean eject.
        if suite.socket.is_socket():
            try:
                suite.state("eject")
            except Exception as exc:
                print(f"Cleanup pending. Keep {work} intact. {exc}", file=sys.stderr)
        raise
    # No recursive cleanup until the helper and both mounts have gone away.
    suite.offline()
    shutil.rmtree(work)
    print(json.dumps({"passed": suite.passed, "count": len(suite.passed)}))


if __name__ == "__main__":
    main()
