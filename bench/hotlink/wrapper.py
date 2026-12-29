#!/usr/bin/python3 -I
"""Bench-only Cargo workspace wrapper for one disposable debug binary."""
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

MANAGED = ".smartdisk-hotlink"
SUFFIX = r"-[0-9a-f]{16}"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def directory(path, create=False):
    require(path.is_absolute() and path.resolve() == path, "expected a canonical absolute directory")
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
        require(not any(path.iterdir()), "initialization requires empty scratch directories")
    st = path.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid()
            and not (st.st_mode & 0o022), "unsafe scratch directory")
    return st.st_ino


def regular(path, *, allow_links=False):
    st = path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid(), "unexpected file or symlink")
    require(allow_links or st.st_nlink == 1, "unexpected hard link")
    return [st.st_ino, st.st_size, st.st_mtime_ns]


def create_json(path, data):
    with path.open("x") as stream:
        json.dump(data, stream, sort_keys=True)


def cargo_output(build, command, previous):
    """Bind one observed rustc output to its private, session-owned build tree."""
    if command is None:
        require(previous is not None, "Cargo did not publish the selected binary")
        relative = previous.get("out_dir", "debug/deps")
        suffix = previous["suffix"]
    else:
        raw = option(command, "--out-dir")[1]
        require(raw and raw.startswith(str(build) + "/"), "unexpected Cargo output directory")
        relative = raw[len(str(build)) + 1:]
        tags = [a.split("=", 1)[1] for i, a in enumerate(command)
                if a.startswith("-Cextra-filename=") or (a.startswith("extra-filename=")
                                                          and i and command[i-1] == "-C")]
        require(len(tags) == (1 if relative == "debug/deps" else 0), "unexpected Cargo filename hash")
        suffix = tags[0] if tags else ""
    if relative == "debug/deps":
        require(re.fullmatch(SUFFIX, suffix), "invalid Cargo filename hash")
    else:
        # Cargo 1.100 places the unit hash in the directory instead of the filename.
        match = re.fullmatch(r"debug/build/([A-Za-z0-9_-]+)/[0-9a-f]{16}/out", relative)
        require(match and not suffix and (command is None or match[1] == os.environ.get("CARGO_PKG_NAME")),
                "unexpected Cargo unit output directory")
    path = build / relative
    inode = directory(path)
    require(path.stat().st_dev == build.stat().st_dev, "foreign Cargo output device")
    if previous:
        require(previous.get("out_dir", "debug/deps") == relative
                and previous.get("deps_inode", inode) == inode, "changed Cargo output directory")
        require(previous["suffix"] == suffix, "Cargo filename hash changed within trial")
    return path, suffix, inode


class Session:
    """Both directories must be fresh and isolated from genuine Cargo outputs."""

    def __init__(self, target, build, binary, create=False, command=None):
        require(re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]*", binary), "invalid binary name")
        require(target != build and target not in build.parents and build not in target.parents,
                "target and build directories must be separate")
        require("," not in str(target), "a comma would introduce another --emit argument")
        self.name = binary
        self.build = build
        self.public = target / "debug" / binary
        self.home = target / MANAGED
        self.state = self.home / "generation.json"
        owner = self.home / "owner.json"
        token = build / (MANAGED + "-id")
        identity = [str(target), directory(target, create), str(build), directory(build, create), binary]
        if create:
            self.home.mkdir(mode=0o700)
            identity.append(os.urandom(24).hex())
            create_json(token, identity[-1])
            create_json(owner, identity)
            return

        directory(self.home)
        regular(owner)
        # Cargo normally serializes builds already. Refuse an independent
        # second writer using these same managed files.
        self.lock = owner.open()
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        regular(token)
        identity.append(json.loads(token.read_text()))
        require(json.load(self.lock) == identity, "unrecognized scratch session")
        self.previous = None
        if os.path.lexists(self.state):
            regular(self.state)
            self.previous = json.loads(self.state.read_text())
        self.deps, self.suffix, self.deps_inode = cargo_output(build, command, self.previous)

    def outputs(self, suffix, *, restoring=False):
        require(suffix == self.suffix and directory(self.deps) == self.deps_inode,
                "changed compiler output location")
        stem = self.name.replace("-", "_") + suffix
        native, expected = self.home / stem, self.deps / stem
        if os.path.lexists(self.public.parent):
            directory(self.public.parent)
        if self.previous is None:
            require(not any(os.path.lexists(p) for p in (native, expected, self.public)),
                    "refusing to replace an unmanaged output")
        else:
            require(self.previous["suffix"] == suffix, "Cargo filename hash changed within trial")
            require(regular(native, allow_links=True) == self.previous["identity"],
                    "managed executable changed")
            if restoring and not os.path.lexists(expected):
                # Some Cargo versions unlink the previous output before rustc.
                # Reconnect only a known, complete previous generation.
                os.symlink(native, expected)
            require(expected.is_symlink() and os.readlink(expected) == str(native),
                    "missing, foreign or dangling Cargo output link")
            if self.public.is_symlink():
                require(self.public.resolve(strict=True) == native, "unrecognized public symlink")
            elif os.path.lexists(self.public):
                regular(self.public, allow_links=self.public.samefile(native))
        return native, expected

    def compile(self, command, emit_index, suffix):
        native, expected = self.outputs(suffix, restoring=True)
        dep_info = expected.with_name(expected.name + ".d")
        if os.path.lexists(dep_info):
            regular(dep_info)
        with tempfile.TemporaryDirectory(prefix="link-", dir=self.home) as stage:
            staged = Path(stage) / native.name
            # Keep dep-info and all intermediate outputs on the original volume.
            # rustc always links to a fresh name, never via the Cargo symlink.
            command[emit_index] += "=" + str(staged)
            result = subprocess.run(command, close_fds=False)
            if result.returncode:
                return result.returncode if result.returncode > 0 else 128 - result.returncode
            identity = regular(staged)
            require(identity[1] > 0 and os.access(staged, os.X_OK), "no linked executable")
            require(list(Path(stage).iterdir()) == [staged], "unsupported extra link products")
            regular(dep_info)
            prior = self.previous["generation"] if self.previous else 0
            metadata = dict(generation=prior + 1, suffix=suffix, identity=identity, deps_inode=self.deps_inode,
                            out_dir=str(self.deps.relative_to(self.build)))
            create_json(Path(stage) / "new.json", metadata)
            self.outputs(suffix)
            os.replace(staged, native)
            if self.previous is None:
                os.symlink(native, expected)
            os.replace(Path(stage) / "new.json", self.state)
        return 0

    def verify(self):
        import hashlib

        def digest(path):
            h = hashlib.sha256()
            with path.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    h.update(chunk)
            return h.hexdigest()

        require(self.previous is not None, "Cargo did not invoke the selected wrapper")
        native, expected = self.outputs(self.previous["suffix"])
        require(expected.samefile(native), "hashed output does not reach native binary")
        same = self.public.samefile(native)
        sha = digest(native)
        require(same or sha == digest(self.public), "Cargo published a stale executable")
        require(os.access(self.public, os.X_OK), "Cargo output is not executable")
        return dict(generation=self.previous["generation"], suffix=self.previous["suffix"],
                    binary_bytes=native.stat().st_size, sha256=sha, same_inode=same, verified=True)


def option(args, name):
    found = [(i, text[len(name) + 1:]) for i, text in enumerate(args) if text.startswith(name + "=")]
    found.extend((i + 1, args[i + 1]) for i, text in enumerate(args[:-1]) if text == name)
    require(len(found) <= 1, "multiple " + name + " options")
    return found[0] if found else (None, None)


def invoke(command):
    if "SMARTDISK_TOOL_LIB" in os.environ:
        os.environ["DYLD_FALLBACK_LIBRARY_PATH"] = os.environ["SMARTDISK_TOOL_LIB"]
    binary = os.environ.get("SMARTDISK_HOTLINK_BIN")
    if not binary or os.environ.get("CARGO_BIN_NAME") != binary or "--test" in command:
        os.execvp(command[0], command)
    if option(command, "--crate-type")[1] != "bin":
        os.execvp(command[0], command)
    index, emit = option(command, "--emit")
    if emit and "link" not in emit:
        os.execvp(command[0], command)
    require(emit == "dep-info,link" and "-o" not in command, "unsupported binary outputs")
    require(option(command, "--crate-name")[1] == binary.replace("-", "_"), "unexpected crate name")
    build = Path(os.environ["CARGO_BUILD_BUILD_DIR"])
    target = Path(os.environ["CARGO_TARGET_DIR"])
    session = Session(target, build, binary, command=command)
    with session.lock:
        return session.compile(command, index, session.suffix)


def main(args):
    if args and args[0] in ("--init", "--verify"):
        require(len(args) == 4, "usage: wrapper.py (--init|--verify) TARGET INTERMEDIATES BINARY")
        session = Session(Path(args[1]), Path(args[2]), args[3], create=args[0] == "--init")
        if args[0] == "--verify":
            print(json.dumps(session.verify(), sort_keys=True))
        return 0
    require(args, "missing rustc command")
    return invoke(args)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
        print("hotlink:", error, file=sys.stderr)
        sys.exit(2)
