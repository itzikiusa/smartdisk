#!/usr/bin/python3 -I
"""Publish a verified delta of one debug binary in a disposable Cargo workspace."""
from contextlib import ExitStack
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess as sp
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hotlink.wrapper import cargo_output, create_json, directory, option, regular, require

MANAGED = ".smartdisk-deltalink"
PATCH_COUNTS = ("bytes", "old_bytes", "changed_bytes", "write_calls", "block_bytes", "clone_ns",
                "compare_ns", "copy_ns", "sync_ns", "verify_ns")
STAGE_COUNTS = ("stage_ns", "patch_ns", "post_sync_verify_ns", "publish_ns", "native_peak_bytes",
                "native_peak_allocated_bytes", "native_final_bytes")


def patch_path(value):
    path = Path(value)
    require(path.is_absolute() and not path.is_symlink(), "expected absolute patch executable")
    path = path.resolve(strict=True)
    regular(path)
    require(os.access(path, os.X_OK) and not path.stat().st_mode & 0o7022, "unsafe patch executable")
    return path


def counters(row, size, old_size, *, published=False):
    """Allow only numerical measurements into reports, even if the helper adds fields."""
    keys = PATCH_COUNTS + (STAGE_COUNTS if published else ())
    require(row["verified"] is True and row["cloned"] is (old_size > 0)
            and all(type(row[k]) is int and row[k] >= 0 for k in keys)
            and row["bytes"] == size > 0 and row["old_bytes"] == old_size
            and row["changed_bytes"] <= size and row["block_bytes"] > 0
            and (old_size or row["changed_bytes"] == size), "invalid patch measurements")
    if published:
        require(row["native_final_bytes"] == 0 and row["native_peak_bytes"] >= size,
                "inconsistent scratch accounting")
    return dict({k: row[k] for k in keys}, verified=True, cloned=row["cloned"])


def verified_digest(reference, copy, label):
    """Hash the reference while comparing two independent streams, even for hard links."""
    digest = hashlib.sha256()
    with ExitStack() as streams:
        opened = []
        for path in (reference, copy):
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            stream = streams.enter_context(os.fdopen(fd, "rb"))
            st = os.fstat(fd)
            require(stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and st.st_size > 0
                    and os.path.samestat(st, path.lstat()), "invalid verification input")
            opened.append((path, stream, st))
        original, other = (entry[1] for entry in opened)
        while chunk := original.read(1024 * 1024):
            require(other.read(len(chunk)) == chunk, label + " bytes differ")
            digest.update(chunk)
        require(not other.read(1), label + " has trailing bytes")
        for path, stream, before in opened:
            after = os.fstat(stream.fileno())
            require(stream.tell() == before.st_size == after.st_size
                    and before.st_mtime_ns == after.st_mtime_ns and before.st_ctime_ns == after.st_ctime_ns
                    and os.path.samestat(before, path.lstat()), "file changed during verification")
    return digest.hexdigest()


def compile_native(command, stage):
    """Sample direct scratch files while rustc and its linker/strip tools are running."""
    peak = allocated = 0
    start = time.monotonic_ns()
    with sp.Popen(command, close_fds=False) as child:
        while True:
            done = child.poll() is not None
            sizes = []
            for path in stage.iterdir():
                try:
                    st = path.lstat()
                except FileNotFoundError:
                    continue  # Short-lived linker or objcopy temporary.
                if stat.S_ISREG(st.st_mode):
                    sizes.append(st)
            peak = max(peak, sum(st.st_size for st in sizes))
            allocated = max(allocated, sum(st.st_blocks * 512 for st in sizes))
            if done:
                break
            try:
                child.wait(timeout=0.01)
            except sp.TimeoutExpired:
                pass
    return child.returncode, dict(stage_ns=time.monotonic_ns() - start, native_peak_bytes=peak,
                                  native_peak_allocated_bytes=allocated)


class Session:
    """One Cargo writer and one immutable private link to the last complete generation."""

    def __init__(self, target, build, binary, *, create=False, command=None):
        self.target, self.build = target, build
        self.native = Path(os.environ["SMARTDISK_DELTA_SCRATCH"])
        self.patch = patch_path(os.environ["SMARTDISK_DELTA_PATCH"])
        self.binary = binary
        self.home = build / MANAGED
        self.owner = self.home / "owner.json"
        self.token = target / (MANAGED + "-id")
        self.state = self.home / "generation.json"
        self.rejected = self.home / "failed-stage"
        self.public = target / "debug" / binary
        require(re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]*", binary), "invalid binary name")
        require(target.parent == build.parent and target != build
                and self.native not in target.parents and target.parent not in self.native.parents
                and "," not in str(self.native), "unsafe target, intermediate or scratch layout")
        if create:
            for root in (target, build, self.native):
                require(root.is_absolute() and root.resolve() == root and not os.path.lexists(root),
                        "new isolated roots required")
            for root in (target, build, self.native, self.home):
                root.mkdir(mode=0o700)
            create_json(self.token, os.urandom(24).hex())
            create_json(self.owner, self.identity())
            return

        directory(self.home)
        require(not os.path.lexists(self.rejected), "failed stage retained for inspection, use a fresh trial")
        regular(self.owner)
        self.lock = self.owner.open()
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.pinned = json.load(self.lock)
            self.previous = self.read_state()
            self.state_identity = regular(self.state) if self.previous else None
            self.deps, self.suffix, self.deps_inode = cargo_output(build, command, self.previous)
            self.check_owner()
            require(not any(self.native.iterdir()), "native scratch is not empty")
        except BaseException:
            self.lock.close()
            raise

    def identity(self):
        # The APFS device number can change on remount. Pin its directories by
        # inode + session token and compare their current device to each other.
        regular(self.token)
        device = self.build.parent.stat().st_dev
        require(all(p.stat().st_dev == device for p in (self.build, self.target, self.home)),
                "the published outputs must share a filesystem")
        require(all(stat.S_IMODE(p.stat().st_mode) == 0o700 for p in
                    (self.build, self.target, self.home, self.native)), "scratch directories must be private")
        return [str(self.target), directory(self.target), str(self.build), directory(self.build),
                directory(self.home), str(self.native), self.native.stat().st_dev, directory(self.native),
                self.binary, str(patch_path(self.patch)), regular(self.patch), json.loads(self.token.read_text())]

    def read_state(self):
        if os.path.lexists(self.state):
            regular(self.state)
            data = json.loads(self.state.read_text())
            require(type(data["generation"]) is int and data["generation"] > 0, "bad generation")
            digest = data.get("native_sha256")
            require(isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest),
                    "missing or invalid native digest, use a fresh trial")
            return data

    def check_owner(self):
        regular(self.owner)
        require(os.path.samestat(self.owner.stat(), os.fstat(self.lock.fileno()))
                and self.identity() == self.pinned and self.read_state() == self.previous,
                "changed workspace or generation")
        if self.previous:
            require(regular(self.state) == self.state_identity and self.previous["deps_inode"] == self.deps_inode,
                    "replaced generation or dependency directory")
        require(directory(self.deps) == self.deps_inode, "changed dependency directory")
        require(self.deps.stat().st_dev == self.build.stat().st_dev, "foreign dependency directory")
        if os.path.lexists(self.public.parent):
            directory(self.public.parent)
            require(self.public.parent.stat().st_dev == self.target.stat().st_dev, "foreign target directory")

    def public_identity(self, anchor):
        """Cargo owns this path. Observe and pin its output, never write it."""
        regular(self.public, allow_links=True)
        st = self.public.lstat()
        same = os.path.samestat(st, anchor.stat())
        require(st.st_dev == anchor.stat().st_dev and st.st_size == anchor.stat().st_size
                and (same or st.st_nlink == 1) and not st.st_mode & 0o7000 and os.access(self.public, os.X_OK),
                "invalid public executable")
        # Restoring a missing hashed link changes ctime on the shared inode.
        # A separate public copy is never touched by this wrapper.
        return dict(same_inode=same, inode=st.st_ino, size=st.st_size, mode=st.st_mode,
                    uid=st.st_uid, gid=st.st_gid, mtime=st.st_mtime_ns,
                    ctime=None if same else st.st_ctime_ns)

    def outputs(self, suffix, *, restore=False, verifying=False, after_cargo=False):
        require(suffix == self.suffix, "changed compiler output location")
        expected = self.deps / (self.binary.replace("-", "_") + suffix)
        if self.previous is None:
            require(not any(os.path.lexists(p) for p in (expected, self.public)),
                    "refusing unmanaged output")
            return expected, None, None
        require(suffix == self.previous["suffix"], "Cargo filename hash changed")
        old = self.home / str(self.previous["generation"])
        require(regular(old, allow_links=True) == self.previous["identity"], "old generation changed")
        recorded = self.previous.get("public")
        require(verifying or recorded is not None, "previous generation has not been verified")
        public = self.public_identity(old) if os.path.lexists(self.public) else None
        require(not verifying or public is not None, "missing public executable")
        if recorded is not None and public is not None and public != recorded:
            # Cargo can publish another APFS copy even for a fresh artifact.
            # Only a completed Cargo invocation can explain this change. All
            # other metadata and all bytes must still match this generation.
            replacement = (after_cargo and verifying and not public["same_inode"]
                           and public["inode"] != recorded["inode"]
                           and all(public[k] == v for k, v in recorded.items() if k not in ("inode", "ctime")))
            require(replacement, "foreign or changed public output")
        if restore and not os.path.lexists(expected):
            # Only reconnect the internal hashed name. Cargo handles its public copy.
            os.link(old, expected)
        regular(expected, allow_links=True)
        require(expected.samefile(old), "missing or foreign hashed output")
        links = 3 if public and public["same_inode"] else 2
        require(old.stat().st_nlink == links, "unexpected executable links")
        return expected, old, public

    def retain_failed_stage(self, staged, prepared):
        """Keep only an owned, private candidate. Never replace an existing failure."""
        self.check_owner()
        directory(staged.parent)
        require(staged.parent.parent == self.home and stat.S_IMODE(staged.parent.lstat().st_mode) == 0o700
                and regular(staged) == prepared
                and staged.stat().st_dev == self.home.stat().st_dev, "unsafe failed stage")
        self.rejected.mkdir(mode=0o700)
        os.link(staged, self.rejected / "candidate", follow_symlinks=False)

    def compile(self, command, emit_index, suffix):
        expected, old, _ = self.outputs(suffix, restore=True)
        dep_info = expected.with_name(expected.name + ".d")
        if os.path.lexists(dep_info):
            require(old is not None and regular(dep_info)[0] == self.previous["dep_inode"],
                    "unmanaged dependency output")
        with tempfile.TemporaryDirectory(prefix="publish-", dir=self.home) as folder:
            staged = Path(folder) / "new"
            with tempfile.TemporaryDirectory(prefix="link-", dir=self.native) as scratch:
                new = Path(scratch) / expected.name
                command[emit_index] += "=" + str(new)
                status, stats = compile_native(command, new.parent)
                if status:
                    return status if status > 0 else 128 - status
                self.check_owner()
                self.outputs(suffix)
                dep_inode = regular(dep_info)[0]
                identity = regular(new)
                native_ctime = new.stat().st_ctime_ns
                require(list(new.parent.iterdir()) == [new] and os.access(new, os.X_OK),
                        "unsupported link products")
                start = time.monotonic_ns()
                raw = sp.check_output([self.patch, new, old or "-", staged])
                stats["patch_ns"] = time.monotonic_ns() - start
                stats.update(counters(json.loads(raw), identity[1], old.stat().st_size if old else 0))
                prepared = regular(staged)
                require(regular(new) == identity and new.stat().st_mode == staged.stat().st_mode
                        and list(staged.parent.iterdir()) == [staged], "bad staged executable")
                # The helper's byte comparison precedes fsync. Read both files
                # again after sync and bind this generation to the native bytes.
                start = time.monotonic_ns()
                try:
                    native_digest = verified_digest(new, staged, "post-sync staged executable")
                    require(regular(new) == identity and new.stat().st_ctime_ns == native_ctime,
                            "native candidate changed during patching")
                except (OSError, ValueError) as error:
                    try:
                        self.retain_failed_stage(staged, prepared)
                    except (OSError, ValueError, KeyError, TypeError):
                        raise ValueError("post-sync verification failed, could not safely retain the stage") from error
                    raise ValueError("post-sync verification failed, private stage retained for inspection") from error
                stats["post_sync_verify_ns"] = time.monotonic_ns() - start
            require(not any(self.native.iterdir()), "native link survived staging")
            stats["native_final_bytes"] = 0
            self.check_owner()
            self.outputs(suffix)
            require(regular(staged) == prepared and regular(dep_info)[0] == dep_inode,
                    "staged files changed before publication")
            self.publish(staged, expected, old, suffix, dep_inode, native_digest, stats)
        return 0

    def publish(self, staged, expected, old, suffix, dep_inode, native_digest, stats):
        start = time.monotonic_ns()
        generation = (self.previous["generation"] if old else 0) + 1
        anchor = self.home / str(generation)
        manifest = staged.parent / "generation.json"
        identity = regular(staged)
        # Cold output creation is exclusive. Replace only a prior managed inode.
        os.link(staged, anchor)
        try:
            if old:
                os.replace(staged, expected)
            else:
                os.link(staged, expected)
            try:
                stats["publish_ns"] = time.monotonic_ns() - start
                create_json(manifest, dict(generation=generation, identity=identity, dep_inode=dep_inode,
                                           deps_inode=self.deps_inode, out_dir=str(self.deps.relative_to(self.build)),
                                           suffix=suffix, native_sha256=native_digest, delta=stats))
                if old:
                    os.replace(manifest, self.state)
                else:
                    os.link(manifest, self.state)
            except BaseException:
                # Roll back ordinary metadata failures without removing an
                # unrelated output. An interrupted trial must never be reused.
                require(regular(expected, allow_links=True) == identity, "changed during publication")
                if old:
                    rollback = staged.parent / "restore"
                    os.link(old, rollback)
                    os.replace(rollback, expected)
                else:
                    expected.unlink()
                raise
        except BaseException:
            require(regular(anchor, allow_links=True) == identity, "changed private link")
            anchor.unlink()
            raise
        if old:
            old.unlink()  # Cargo still owns the public file until it refreshes it.

    def verify(self, *, after_cargo=False):
        require(self.previous is not None, "Cargo did not invoke the delta wrapper")
        expected, anchor, public = self.outputs(self.previous["suffix"], verifying=True, after_cargo=after_cargo)
        same = public["same_inode"]
        digest = verified_digest(expected, self.public, "public executable")
        require(digest == self.previous["native_sha256"],
                "stored executable differs from the native candidate, retain this trial for inspection")
        self.check_owner()
        require(self.outputs(self.previous["suffix"], verifying=True, after_cargo=after_cargo)[2] == public,
                "public output changed during verification")
        if self.previous.get("public") != public:
            # After Cargo returns, bind this generation to its verified public
            # inode before allowing another link.
            with tempfile.TemporaryDirectory(prefix="verify-", dir=self.home) as folder:
                manifest = Path(folder) / "generation.json"
                create_json(manifest, dict(self.previous, public=public))
                self.check_owner()
                os.replace(manifest, self.state)
        size = anchor.stat().st_size
        delta = self.previous["delta"]
        return dict(verified=True, generation=self.previous["generation"], same_inode=same,
                    public_bytes=0 if same else size,
                    public_allocated_bytes=0 if same else self.public.stat().st_blocks * 512,
                    binary_bytes=size, sha256=digest,
                    delta=counters(delta, size, delta["old_bytes"], published=True))


def invoke(command):
    if "SMARTDISK_TOOL_LIB" in os.environ:
        os.environ["DYLD_FALLBACK_LIBRARY_PATH"] = os.environ["SMARTDISK_TOOL_LIB"]
    name = os.environ.get("SMARTDISK_DELTA_BIN")
    if not name or os.environ.get("CARGO_BIN_NAME") != name or "--test" in command:
        os.execvp(command[0], command)
    index, emit = option(command, "--emit")
    if option(command, "--crate-type")[1] != "bin" or (emit and "link" not in emit):
        os.execvp(command[0], command)
    require(emit == "dep-info,link" and "-o" not in command, "unsupported binary outputs")
    require(option(command, "--crate-name")[1] == name.replace("-", "_"), "unexpected crate name")
    session = Session(Path(os.environ["CARGO_TARGET_DIR"]), Path(os.environ["CARGO_BUILD_BUILD_DIR"]),
                      name, command=command)
    with session.lock:
        return session.compile(command, index, session.suffix)


def main(args):
    if args and args[0] in ("--init", "--verify", "--verify-cargo"):
        require(len(args) == 4, "expected TARGET INTERMEDIATES BINARY")
        session = Session(Path(args[1]), Path(args[2]), args[3], create=args[0] == "--init")
        if args[0] != "--init":
            with session.lock:
                print(json.dumps(session.verify(after_cargo=args[0] == "--verify-cargo"), sort_keys=True))
        return 0
    require(args, "missing compiler command")
    return invoke(args)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, sp.SubprocessError) as error:
        print("deltalink:", error, file=sys.stderr)
        sys.exit(2)
