#!/usr/bin/env python3
"""Compare native APFS builds with a single offline compression pass on a private cache."""
import argparse
from collections import Counter
from contextlib import ExitStack
import ctypes
import json
import os
from pathlib import Path
import platform
import re
import stat
from statistics import median
import subprocess as sp
import sys
import tempfile
import traceback

sys.dont_write_bytecode = True
# run.py also adds bench/builds, which has an unrelated commands.py.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from commands import Command
from apfs_usage import Allocation
from paired import command_schedule
from run import remove_verified_scratch, require, tree

SIDES = ("native", "packed")
COMPRESSED = getattr(stat, "UF_COMPRESSED", 0x20)
NOFOLLOW = getattr(os, "O_NOFOLLOW_ANY", 0x20000000 if sys.platform == "darwin" else os.O_NOFOLLOW)


def artifacts(output, binary):
    """Keep Cargo's identities in memory only. Count duplicates as distinct events."""
    emitted = Counter()
    fresh = 0
    for line in output.splitlines():
        event = json.loads(line)
        if event["reason"] != "compiler-artifact":
            continue
        target = event["target"]
        executable = event.get("executable")
        if target["name"] == "ottod" and "bin" in target["kind"]:
            require(executable == str(binary), "wrong Cargo executable")
        require(type(event["fresh"]) is bool, "invalid Cargo freshness flag")
        key = (event["package_id"], target["name"], tuple(target["kind"]),
               tuple(sorted(event["filenames"])), executable)
        emitted[key] += 1
        fresh += int(event["fresh"])
    require(emitted, "no compiler artifacts")
    return emitted, fresh


class NativeCommand(Command):
    def __init__(self, args, work):
        super().__init__(args, work, "native")
        require(not self.tool and self.cache == work / "image/Volume", "expected a private native build")
        self.previous = None
        self.env["LC_ALL"] = "C"
        # Darwin time reports maximum resident set size in bytes per command.
        # RUSAGE_CHILDREN in this long-lived Python process spans both trials.
        self.prefix = ["/usr/bin/time", "-l"]
        if "DYLD_FALLBACK_LIBRARY_PATH" in self.env:
            self.prefix += ["/usr/bin/env", "DYLD_FALLBACK_LIBRARY_PATH=" + self.env["DYLD_FALLBACK_LIBRARY_PATH"]]

    def invoke(self, action):
        offset = self.log.stat().st_size if self.log.exists() else 0
        proc, clock = super().invoke(action)
        proc.check_returncode()
        with self.log.open("rb") as log:
            log.seek(offset)
            rss = re.findall(rb"(?m)^\s*(\d+)\s+maximum resident set size\s*$", log.read())
        require(len(rss) == 1 and int(rss[0]) > 0, "missing command RSS measurement")
        current, fresh = artifacts(proc.stdout, self.binary)
        clock.update(peak_rss_bytes=int(rss[0]), artifacts=sum(current.values()), fresh_artifacts=fresh,
                     artifacts_matched=current == self.previous)
        self.previous = current
        return proc, clock

    def run_command(self, phase, tag):
        # The shared command runner checks Cargo's JSON, the application tag,
        # effective strip flags and, on arm64, the strict code signature.
        row = super().run_command(phase, tag)
        require(row["seconds"] > 0 and min(row["user_seconds"], row["system_seconds"]) >= 0,
                "invalid command measurement")
        require(row["fresh"] == (row["fresh_artifacts"] == row["artifacts"])
                and (not row["fresh"] or row["artifacts_matched"]), "unexpected Cargo artifact reuse")
        return row


def inventory(cache, intermediate="intermediates"):
    """Count target and intermediates in one APFS clone domain. Exclude the staging sibling."""
    folders = ("target", intermediate)
    require(all((cache / f).is_dir() for f in folders), "missing Cargo cache")
    result = tree(cache, folders=folders)
    require(result["apfs_clone_tracking"] and result["apfs_unique_bytes"] > 0, "missing APFS allocation")
    compressed = Allocation()
    seen = set()
    logical = 0
    for folder in folders:
        for path in (cache / folder).rglob("*"):
            info = path.lstat()
            if (stat.S_ISREG(info.st_mode) and getattr(info, "st_flags", 0) & COMPRESSED
                    and info.st_ino not in seen):
                seen.add(info.st_ino)
                logical += info.st_size
                compressed.visit(path, info)
    return dict(result, compressed_files=len(seen), compressed_logical_bytes=logical,
                compressed_allocated_bytes=compressed.fields()["apfs_unique_bytes"])


def verify_copy(source, replacement):
    """Compare every path and byte independently of the packer's own verification."""
    device = source.stat().st_dev
    names = sorted(p.relative_to(source) for p in source.rglob("*"))
    require(names and names == sorted(p.relative_to(replacement) for p in replacement.rglob("*")),
            "different cache entries")
    left_links, right_links = {}, {}
    expected = {}
    for name in names:
        a, b = source / name, replacement / name
        x, y = a.lstat(), b.lstat()
        require(x.st_dev == y.st_dev == device and x.st_mode == y.st_mode and x.st_uid == y.st_uid == os.geteuid()
                and x.st_mtime_ns == y.st_mtime_ns,
                "different cache entry attributes")
        if stat.S_ISDIR(x.st_mode):
            continue
        require(stat.S_ISREG(x.st_mode) and x.st_size == y.st_size and x.st_nlink == y.st_nlink
                and x.st_ino != y.st_ino, "invalid packed file")
        if x.st_nlink > 1:
            expected[name] = x.st_nlink
            left_links.setdefault(x.st_ino, []).append(name)
            right_links.setdefault(y.st_ino, []).append(name)
        with open(a, "rb", opener=no_follow) as left, open(b, "rb", opener=no_follow) as right:
            require(os.path.samestat(x, os.fstat(left.fileno())) and os.path.samestat(y, os.fstat(right.fileno())),
                    "cache file was replaced")
            while chunk := left.read(1024**2):
                require(right.read(len(chunk)) == chunk, "packed bytes differ")
            require(not right.read(1), "trailing packed bytes")
    require(sorted(left_links.values()) == sorted(right_links.values()) and
            all(len(group) == expected[name] for group in left_links.values() for name in group),
            "incomplete or changed hard link group")


def no_follow(path, flags):
    return os.open(path, flags | NOFOLLOW | os.O_NONBLOCK)


def swap(parent, left, right):
    """Darwin renameatx_np with RENAME_SWAP exchanges existing directory names atomically."""
    require(left == "intermediates" and re.fullmatch(r"\.native-apfs-[0-9a-f]{24}", right), "unsafe exchange")
    exchange = ctypes.CDLL(None, use_errno=True).renameatx_np
    exchange.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    exchange.restype = ctypes.c_int
    if exchange(parent, os.fsencode(left), parent, os.fsencode(right), 0x00000002):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def pin(path, device, stack):
    handle = os.open(path, os.O_RDONLY | os.O_DIRECTORY | NOFOLLOW)
    stack.callback(os.close, handle)
    info = os.fstat(handle)
    require(info.st_uid == os.geteuid() and info.st_dev == device and not info.st_mode & 0o022
            and path.resolve(strict=True) == path and os.path.samestat(info, path.lstat()), "unsafe cache directory")
    return handle


def check_pins(pins):
    for path, handle in pins.items():
        info = os.fstat(handle)
        require(os.path.samestat(info, path.lstat()) and info.st_uid == os.geteuid()
                and not info.st_mode & 0o022, "replaced cache directory")


def publish(root, candidate, pack):
    """Only exchange siblings under the second, freshly allocated benchmark cache."""
    cache = candidate.cache
    require(candidate.work == root / "case-1" and cache == candidate.work / "image/Volume",
            "refusing a non-benchmark cache")
    source = cache / "intermediates"
    staged = cache / (".native-apfs-" + os.urandom(12).hex())
    device = root.lstat().st_dev
    with ExitStack() as stack:
        pins = {p: pin(p, device, stack) for p in
                (root, candidate.work, cache.parent, cache, cache / "target", source)}
        require(set(os.listdir(pins[cache])) == {"target", "intermediates"} and not os.path.lexists(staged),
                "unexpected cache layout")
        metrics = pack(source, staged)
        require(metrics["verified"] is True and metrics["compressed_files"] > 0
                and metrics["compressed_logical_bytes"] > 0, "no verified native compression")
        check_pins(pins)
        pins[staged] = pin(staged, device, stack)
        verify_copy(source, staged)
        ready = inventory(cache, staged.name)
        require(ready["compressed_files"] > 0 and ready["compressed_logical_bytes"] > 0,
                "no compressed data in replacement")
        original = os.fstat(pins[source])
        check_pins(pins)
        require(set(os.listdir(pins[cache])) == {"target", "intermediates", staged.name},
                "unexpected staging layout")
        swap(pins[cache], source.name, staged.name)
        pins[source], pins[staged] = pins[staged], pins[source]
        check_pins(pins)
    return metrics, ready, (staged, (original.st_dev, original.st_ino))


def summarize(samples):
    edits = [s for s in samples if s["phase"] == "edit"]
    return dict(cold_s=samples[0]["seconds"],
                first_unchanged_s=next(s["seconds"] for s in samples if s["phase"] == "unchanged"),
                edit_s=median(s["seconds"] for s in edits),
                warm_s=median(s["seconds"] for s in samples if s["phase"] == "warm"),
                cpu_s=median(s["user_seconds"] + s["system_seconds"] for s in edits),
                peak_rss_bytes=max(s["peak_rss_bytes"] for s in edits))


def comparison(trials):
    native, packed = (trials[k] for k in SIDES)
    edits = [[s for s in t["samples"] if s["phase"] == "edit"] for t in (native, packed)]
    require(len(edits[0]) == len(edits[1]) > 0, "unpaired edits")
    times = []
    for i, (a, b) in enumerate(zip(*edits)):
        require(a["tag"] == b["tag"] == f"edit-{i}" and a["strip"] == b["strip"], "unmatched edits")
        times.append((a["seconds"], b["seconds"]))
    return dict(delta_s=median(b - a for a, b in times), delta_pct=median(100 * (b / a - 1) for a, b in times),
                within_5pct=sum(b <= a * 1.05 for a, b in times),
                ratio=native["storage"]["restored"]["apfs_unique_bytes"] /
                      packed["storage"]["restored"]["apfs_unique_bytes"])


def experiment(args, root):
    from native_pack import pack

    builders, storage, rounds = {}, {}, []
    with ExitStack() as stack:
        device = root.lstat().st_dev
        pins = {root: pin(root, device, stack)}
        for i, name in enumerate(SIDES):
            work = root / f"case-{i}"
            work.mkdir(mode=0o700)
            item = NativeCommand(args, work)
            item.prepare()
            item.start(stack)
            for path in (work, item.store, item.cache):
                pins[path] = pin(path, device, stack)
            builders[name] = item
            storage[name] = {}
        require(builders["native"].original == builders["packed"].original, "different sources")
        backup = None
        for phase, tag, names in command_schedule(list(SIDES), args.edits, args.edit_order):
            rounds.append(dict(phase=phase, tag=tag, order=names))
            if phase == "restore":
                for name, item in builders.items():
                    storage[name]["edited"] = inventory(item.cache)
            for name in names:
                print(name, phase, tag or "", file=sys.stderr, flush=True)
                builders[name].run_command(phase, tag)
                check_pins(pins)
            if phase == "cold":
                for name, item in builders.items():
                    storage[name]["cold"] = inventory(item.cache)
                storage["native"]["ready"] = storage["native"]["cold"].copy()
                print("Verifying and exchanging private intermediates", file=sys.stderr, flush=True)
                metrics, ready, backup = publish(root, builders["packed"], pack)
                require(all(ready[k] == storage["packed"]["cold"][k] for k in ("files", "logical_bytes")),
                        "different output after packing")
                storage["packed"]["ready"] = ready
            elif phase == "unchanged" and backup:
                # Both first hits passed freshness, identity, execution and signature checks.
                remove_verified_scratch(*backup)
                backup = None
        require(backup is None and len({s["strip"] for b in builders.values() for s in b.samples
                                       if s["strip"] is not None}) == 1, "inconsistent builds")
        trials = {}
        for name, item in builders.items():
            require(item.entry.read_text() == item.original, "source restoration failed")
            storage[name]["restored"] = inventory(item.cache)
            trials[name] = dict(verified=True, storage=storage[name], samples=item.samples,
                                summary=summarize(item.samples))
    return dict(schema=1, verified=True, revision=args.revision, jobs=args.jobs, edits=args.edits,
                incremental=args.incremental, edit_order=args.edit_order, edit_mode="varied" if args.varied_edits else "tag",
                keep_debug_info=args.keep_debug_info, machine=platform.machine(), system=platform.mac_ver()[0],
                rustc=sp.check_output([args.cargo.with_name("rustc"), "--version"], text=True).strip(),
                signatures_checked=platform.machine() == "arm64", exchange_verified=True,
                schedule=rounds, trials=trials, comparison=comparison(trials), pack=metrics)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("scratch", "cargo", "repo", "registry"):
        parser.add_argument("--" + name, type=lambda p: Path(p).resolve(strict=True), required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=4)
    parser.add_argument("--edits", type=int, choices=range(1, 21), default=8)
    parser.add_argument("--incremental", action="store_true")
    parser.add_argument("--varied-edits", action="store_true")
    parser.add_argument("--keep-debug-info", action="store_true")
    parser.add_argument("--edit-order", choices=("interleaved", "consecutive"), default="interleaved")
    args = parser.parse_args(argv)
    if sys.platform != "darwin" or not re.fullmatch("[0-9a-f]{40}", args.revision):
        parser.error("requires macOS and a pinned commit")
    if not all(p.is_dir() for p in (args.scratch, args.repo, args.registry)) or any(
            args.scratch == p or p in args.scratch.parents for p in (args.repo, args.registry)):
        parser.error("use a separate scratch directory outside the project and registry")
    for exe in (args.cargo, args.cargo.with_name("rustc"), args.cargo.with_name("rustdoc")):
        if not exe.is_file() or not os.access(exe, os.X_OK):
            parser.error("requires installed Cargo, rustc and rustdoc")
    args.tool = None
    return args


def main():
    args = parse_args()
    os.umask(0o077)
    root = Path(tempfile.mkdtemp(prefix="smartdisk-native-apfs-", dir=args.scratch))
    st = root.lstat()
    try:
        report = json.dumps(experiment(args, root), allow_nan=False, sort_keys=True)
        remove_verified_scratch(root, (st.st_dev, st.st_ino))
    except BaseException:
        print("Retained failed trial under --scratch in", root.name, file=sys.stderr)
        if root.exists() and os.path.samestat(st, root.lstat()):
            with (root / "failure.txt").open("x") as details:
                traceback.print_exc(file=details)
        return 1
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
