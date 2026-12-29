#!/usr/bin/env python3
"""Standalone Mach-O allocator census. Timing uses the separate uninstrumented harness."""
import argparse
from hashlib import sha256
import json
import platform
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent


def compile_probe(folder, engine):
    output = folder / engine
    archive = ROOT / ".build" / engine / "libsmartblocks.a"
    subprocess.run(["xcrun", "clang", "-std=c11", "-D_DARWIN_C_SOURCE", "-O2", "-fno-builtin",
                    "-Wall", "-Wextra", "-Werror", "-I", ROOT / "Sources/ImageStore",
                    HERE / "probe.c", HERE / "hooks.c", archive, "-lcompression", "-o", output], check=True)
    return output


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--operations", type=int, default=2048)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    if sys.platform != "darwin" or not 1 <= args.operations <= 100000:
        parser.error("macOS and 1 to 100000 operations are required")
    count = 32 if args.smoke else args.operations
    codecs = ("raw", "lz4", "lzfse", "lzbitmap")
    if int(platform.mac_ver()[0].split(".")[0]) >= 27:
        codecs += ("lzmesh", "lzraven")
    cases = [(1, 32768)] if args.smoke else [(policy, size) for policy in range(len(codecs))
                                           for size in (4096, 8192, 16384, 32768, 65536, 131072)]
    rows = []
    with tempfile.TemporaryDirectory(prefix="smartdisk-count-") as temp:
        probes = {engine: compile_probe(Path(temp), engine) for engine in ("blood", "rust")}
        hashes = {engine: sha256((ROOT / ".build" / engine / "libsmartblocks.a").read_bytes()).hexdigest()
                  for engine in probes}
        for policy, size in cases:
            for mode, label in enumerate(("read", "write", "partial_write", "compressed_read")):
                if not policy and mode == 3:
                    continue
                for reuse in (0, 1):
                    for engine, path in probes.items():
                        result = subprocess.check_output([path, *map(str, (reuse, mode, size, policy, count))],
                                                         text=True, cwd=temp)
                        stats = {}
                        for line in result.splitlines():
                            entry = json.loads(line)
                            stats[entry.pop("phase")] = entry
                        if set(stats) != {"first", "warm", "setup"}:
                            raise ValueError("Incomplete allocation profile")
                        rows.append(dict(engine=engine, mode=label, block_bytes=size,
                                         codec=codecs[policy],
                                         buffers="reuse" if reuse else "request", **stats))
    print(json.dumps(dict(verified=True, engine_builds=hashes, cases=len(rows), rows=rows), indent=2))


if __name__ == "__main__":
    main()
