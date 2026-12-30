"""Profile a disposable Cargo edit through a tracing-only SmartDisk helper on macOS."""
from contextlib import contextmanager, ExitStack
from pathlib import Path
import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess as sp
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "real"))
from commands import Command, check_online
from feedback import validate
from paired import varied_revision, check_log
from run import GIB, require, check_offline, Tool
import native_pack


def stamp():
    # Python 3.9's monotonic clock uses a process-relative origin on Darwin.
    # Both probes use absolute, awake-only CLOCK_UPTIME_RAW nanoseconds.
    return time.clock_gettime_ns(time.CLOCK_UPTIME_RAW)


def init(args):
    w = args.work
    require(w.resolve() == w and all(source != w and source not in w.parents
                                     for source in (args.repo, args.registry)), "choose external scratch space")
    w.mkdir(mode=0o700)
    a = argparse.Namespace(**vars(args))
    a.incremental = True
    a.jobs = 4
    a.dedup = "on"
    a.options = ["--codec", a.codec, "--block-kib", str(a.block_kib), "--dedup", "on"]
    a.keep_debug_info = False
    a.varied_edits = True
    b = Command(a, w, "volume")
    b.prepare()
    with ExitStack() as stack:
        b.start(stack)
        b.run_command("cold", None)
        b.run_command("unchanged", None)
        b.storage("built")
        (w / "base-source").write_text(b.original)
        state = dict(root=str(w), identity=[w.stat().st_dev, w.stat().st_ino], config=b.config,
                     cache=str(b.cache), binary=str(b.binary), cargo=str(a.cargo), revision=a.revision)
        (w / "local-profile.json").write_text(json.dumps(state))
    b.volume("verify")
    (w / "seed.json").write_text(json.dumps(b.samples))


def restore_args(args):
    # Never execute a command line or import an environment from a prior capture.
    w = args.work
    info = w.lstat()
    require(w.resolve(strict=True) == w and stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.geteuid() and not info.st_mode & 0o077, "expected private scratch")
    cfg = json.loads((w / "local-profile.json").read_text())
    require(cfg["root"] == str(w) and cfg["identity"] == [info.st_dev, info.st_ino]
            and cfg["cargo"] == str(args.cargo), "wrong scratch identity or toolchain")
    for name in ("cache", "home", "tmp", "image", "src", "base-source", "local-profile.json", "seed.json"):
        path = w / name
        require(path.resolve(strict=True) == path and path.lstat().st_uid == info.st_uid, "unexpected scratch path")
    original = (w / "base-source").read_text()
    main = w / "src/crates/ottod/src/main.rs"
    require(main.resolve(strict=True) == main and main.stat().st_nlink == 1
            and original == main.read_text(), "source changed since preparation")
    key = hashlib.sha256(os.fsencode(w / "src")).hexdigest()[:32]
    cache = w / "image/Volume/cargo" / key
    target = cache / "target/debug/ottod"
    require(str(cache) == cfg["cache"] and str(target) == cfg["binary"], "unexpected cache placement")
    env = {k:os.environ[k] for k in ("PATH", "DEVELOPER_DIR", "SDKROOT", "MACOSX_DEPLOYMENT_TARGET") if k in os.environ}
    env.update(HOME=str(w / "home"), TMPDIR=str(w / "tmp"), XDG_CACHE_HOME=str(w / "home/cache"),
               XDG_CONFIG_HOME=str(w / "home/config"), GOTOOLCHAIN="local", GOENV="off",
               GOPROXY="off", GOSUMDB="off", GOWORK="off", GOMAXPROCS="4", CGO_ENABLED="0",
               CARGO_NET_OFFLINE="true", CARGO_BUILD_JOBS="4", CARGO_INCREMENTAL="1", RUST_TEST_THREADS="2",
               CMAKE_BUILD_PARALLEL_LEVEL="4", CARGO_HOME=str(w / "cache"), RUSTC=str(args.cargo.with_name("rustc")),
               RUSTDOC=str(args.cargo.with_name("rustdoc")))
    return cfg, main, original, cache, target, env


def mount_action(helper, action, image, cfg):
    data = helper.invoke(action, image)
    require(not data.get("storage_error") and not data.get("verification_required")
            and not data.get("cleanup_pending") and data.get("metrics", {}).get("errors", 0) == 0
            and data["mounted"] == (action in ("mount", "checkpoint"))
            and data["path"] == str(image) and all(data[k] == v for k,v in cfg["config"].items()),
            "invalid store state or profile")
    (check_online if data["mounted"] else check_offline)(image)
    return data


def file_digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            result.update(chunk)
    return result.hexdigest()


@contextmanager
def frozen_image(args, main, original):
    """Keep the same closed APFS image, output paths and source mtime across trials."""
    w = args.work
    image = w / "image"
    other = args.output / "post-image"
    source = main.stat()
    seed = image.lstat()
    require(args.output.stat().st_dev == seed.st_dev, "use the same APFS scratch device")
    allowed = {".lock", ".transport", "image.sdb", "image.sdb-shm", "image.sdb-wal"}
    for entry in image.iterdir():
        info = entry.lstat()
        require(entry.name in allowed and info.st_uid == seed.st_uid and
                (stat.S_ISDIR(info.st_mode) and entry.name == ".transport" and not list(entry.iterdir())
                 or stat.S_ISREG(info.st_mode) and info.st_nlink == 1), "unexpected seed content")
        if entry.name.endswith("-wal"):
            require(info.st_size == 0, "checkpoint and eject the source image first")
    base = image / "image.sdb"
    require(base.is_file(), "missing seed database")
    identity = file_digest(base)
    sp.run(["/bin/cp", "-cR", image, other], check=True)
    clone = other.lstat()
    with native_pack.opened(w, directory=True) as parent, native_pack.opened(args.output, directory=True) as dest:
        def swap(left, right):
            check_offline(image)
            check_offline(other)
            require(os.path.samestat(image.lstat(), left) and os.path.samestat(other.lstat(), right)
                    and os.path.samestat(w.lstat(), os.fstat(parent))
                    and os.path.samestat(args.output.lstat(), os.fstat(dest)), "profile folders changed")
            native_pack.checked(native_pack._rename(parent, b"image", dest, b"post-image", 2))  # RENAME_SWAP
        swap(seed, clone)
        try:
            yield identity
        finally:
            # Never move either directory out from under a live mount. On an
            # eject failure leave both trees in place for manual inspection.
            swap(clone, seed)
            require(os.path.samestat(main.lstat(), source) and main.read_text() == original,
                    "private source changed")
            os.utime(main, ns=(source.st_atime_ns, source.st_mtime_ns), follow_symlinks=False)
            require(file_digest(base) == identity, "seed content changed across a frozen capture")


def capture(args):
    w = args.work
    cfg, main, original, cache, target, env = restore_args(args)
    image = w / "image"
    check_offline(image)
    require(shutil.disk_usage(w).free >= 32 * GIB, "scratch space low")
    out = args.output
    require(out.resolve() == out and w not in out.parents, "keep trace output outside build")
    out.mkdir(mode=0o700)
    with ExitStack() as stack:
        seed = stack.enter_context(frozen_image(args, main, original)) if args.frozen else None
        report = measure(args, cfg, main, original, cache, target, env)
        report["seed_digest"] = seed
    (out / "phases.json").write_text(json.dumps(report, allow_nan=False, indent=2))
    print("Verified profile and executable across remount", flush=True)


def measure(args, cfg, main, original, cache, target, env):
    w, out = args.work, args.output
    image = w / "image"
    tool_digest = hashlib.sha256(args.tool.read_bytes()).hexdigest()
    version = sp.check_output([args.cargo, "--version"], text=True).split()
    require(version[0] == "cargo" and re.fullmatch(r"\d+\.\d+\.\d+", version[1]), "unexpected Cargo version")
    helper = Tool(args.tool, w)
    trace = image / ".smartdisk-profile"
    trace.mkdir(mode=0o700)
    ledger = []
    command = [args.tool, "run", image, "--rust-caches", "build", "--"]
    lib = args.cargo.parent.parent / "lib"
    if (lib / "libLLVM.dylib").is_file():
        command.extend(["/usr/bin/env", "DYLD_FALLBACK_LIBRARY_PATH=" + str(lib)])
    command.extend([args.cargo, "build", "--offline", "--locked", "--package", "ottod", "--bin", "ottod",
                    "--jobs", "4", "--message-format=json"])

    def action(which):
        return mount_action(helper, which, image, cfg)

    def snapshot(name):
        with (out / (name + ".tsv")).open("x") as f:
            result = sp.run([args.tools / "extents", cache], stdout=f, stderr=sp.PIPE,
                            check=True, text=True)
        stats = {k: int(v) for k, v in (term.split("=") for term in result.stderr.split())}
        require(stats["files"] > 0 and stats["extents"] > 0 and stats["bytes"] > 0
                and all(stats[k] == 0 for k in ("skipped", "hole_bytes", "unmapped_extents",
                                                "unmapped_bytes", "last_errno")), "incomplete extent map")
        print(result.stderr.strip(), flush=True)
        (out / (name + "-map.json")).write_text(json.dumps(stats))

    def execute(name, tag, fresh):
        checkpoint_start = stamp()
        before = action("checkpoint")
        print(name, "running", flush=True)
        with (out / (name + ".log")).open("xb") as log, (out / (name + ".csv")).open("x") as sensors:
            advice = None
            start = total_start = stamp()
            if name == "edit-0" and args.advice:
                # Charge validation, launch and all hints to the first edit. The
                # process sampler begins with Cargo, after the advisor exits.
                with args.advice.open("rb") as hints:
                    advice = json.loads(sp.check_output(
                        [args.tools / "advise", cache, str(args.advice_mib)], stdin=hints, stderr=log))
                require(advice["errors"] == 0 and 0 < advice["advised_bytes"] <= advice["issued_bytes"]
                        <= args.advice_mib * 2**20, "invalid read hints")
                start = stamp()
            with ExitStack() as files, sp.Popen(command, cwd=w/"src", env=env, stderr=log, stdout=sp.PIPE) as proc:
                probe = [args.tools/"procs", str(proc.pid), "10"]
                journal = None
                if args.journal_samples:
                    probe.append(image / "image.sdb-wal")
                    journal = files.enter_context((out / (name + "-journal.csv")).open("x"))
                with sp.Popen(probe, stdout=sensors, stderr=journal) as sampler:
                    output, _ = proc.communicate()
                    end = stamp()
                    require(proc.returncode == 0, "Cargo failed")
                    require(sampler.wait(timeout=5) == 0, "process sampler failed")
        with (out / (name + ".csv")).open() as stream:
            next(stream)
            first = int(next(stream).split(",", 1)[0])
            require(start <= first < end, "sampler and command clocks do not match")
        after = action("checkpoint")
        checkpoint_end = stamp()
        validate(output, proc.returncode, fresh)
        strip = check_log((out / (name + ".log")).read_bytes(), "warm" if fresh else "edit", False)
        require(target.resolve(strict=True) == target and target.is_file()
                and target.stat().st_dev == cache.stat().st_dev, "missing primary binary")
        sp.run(["/usr/bin/codesign", "--verify", "--strict", target], check=True, stderr=sp.PIPE)
        op = "smartdisk-benchmark" if tag else "prewarm-exec"
        require(sp.check_output([target, op], cwd=w/"src", env=env) == ((tag+"\n").encode() if tag else b""),
                "executable probe mismatched")
        metrics = {k: after["metrics"][k] - before["metrics"][k] for k in
                   ("reads", "writes", "read_bytes", "written_bytes", "read_ns", "write_ns",
                    "fetch_ns", "save_ns", "commit_ns", "encode_ns", "write_fetch_ns", "syncs", "commits",
                    "user_cpu_us", "system_cpu_us", "errors")}
        row = dict(phase=name, start=start, end=end, seconds=(end-start)/1e9, metrics=metrics, strip=strip,
                   first_commit=before["metrics"]["commits"], checkpoint_start=checkpoint_start,
                   checkpoint_end=checkpoint_end,
                   total_start=total_start, total_seconds=(end-total_start)/1e9, advice=advice,
                   helper_peak=after["metrics"]["peak_rss_bytes"], host_bytes=after["physical_bytes"], verified=True)
        ledger.append(row)
        print(name, round(row["total_seconds"], 3), metrics["read_bytes"], metrics["written_bytes"], flush=True)

    with ExitStack() as stack:
        stack.callback(action, "eject")
        action("mount")
        require((trace / "requests.csv").is_file(), "no trace from helper")
        require(cache.resolve(strict=True) == cache and cache.stat().st_dev != w.stat().st_dev,
                "invalid cache")
        snapshot("before")
        execute("reopened", None, True)
        updated = None
        try:
            for i in range(args.edits):
                tag = f"edit-{i}"
                updated = varied_revision(original, tag)
                require(main.resolve(strict=True) == main and main.stat().st_nlink == 1
                        and main.read_text() == (previous if i else original), "private source changed")
                main.write_text(updated)
                previous = updated
                execute(tag, tag, False)
                snapshot(tag)
                execute(f"warm-{i}", tag, True)
        finally:
            if main.resolve(strict=True) == main and main.stat().st_nlink == 1 and main.read_text() == updated:
                main.write_text(original)
        execute("restore", None, False)
        snapshot("after")
        execute("restored", None, True)
        action("checkpoint")
        expected = file_digest(target)
    action("verify")
    os.rename(trace, out/"raw")
    with ExitStack() as stack:
        stack.callback(action, "eject")
        action("mount")
        require(expected == file_digest(target), "binary changed across remount")
        sp.run(["/usr/bin/codesign", "--verify", "--strict", target], check=True, stderr=sp.PIPE)
        require(sp.check_output([target, "prewarm-exec"], cwd=w/"src", env=env) == b"", "reopened output failed")
    action("verify")
    require(main.read_text() == original, "private source not restored")
    require(hashlib.sha256(args.tool.read_bytes()).hexdigest() == tool_digest, "helper changed during capture")
    return dict(verified=True, config=cfg["config"], phases=ledger, cargo=version[1],
                helper=tool_digest, frozen=args.frozen)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["init", "capture"])
    for key in ("cargo","tool","registry","repo","tools"):
        parser.add_argument("--"+key, type=lambda p:Path(p).resolve(strict=True), required=key in ("cargo","tool"))
    parser.add_argument("--work", type=lambda p:Path(p).absolute(), required=True)
    parser.add_argument("--output", type=lambda p:Path(p).absolute())
    parser.add_argument("--frozen", action="store_true", help="use a private APFS clone and preserve the seed")
    parser.add_argument("--journal-samples", action="store_true", help="sample WAL size with process metrics")
    parser.add_argument("--revision")
    parser.add_argument("--edits", type=int, choices=range(1,7), default=2)
    parser.add_argument("--advice", type=lambda p: Path(p).resolve(strict=True), help="private first-edit ranges TSV")
    parser.add_argument("--advice-mib", type=int, default=256)
    parser.add_argument("--codec", default="lzbitmap", choices=["lzmesh","lzbitmap","lz4","lzfse"])
    parser.add_argument("--block-kib", type=int, default=64, choices=[16,32,64,128])
    args = parser.parse_args()
    os.umask(0o077)
    if platform.system() != "Darwin":
        parser.error("requires macOS")
    if not 1 <= args.advice_mib <= 1024 or args.advice and (args.action != "capture" or not args.advice.is_file()):
        parser.error("give a regular plan file for capture and choose an advice budget between 1 and 1024 MiB")
    if args.action == "init":
        if args.frozen or args.journal_samples:
            parser.error("--frozen and --journal-samples are only available with capture")
        if not (args.registry and args.repo and re.fullmatch("[0-9a-f]{40}", args.revision or "")):
            parser.error("init requires --repo, --revision, --registry")
        init(args)
    else:
        if not (args.tools and args.output):
            parser.error("capture requires --tools and --output")
        capture(args)


if __name__ == "__main__":
    main()
