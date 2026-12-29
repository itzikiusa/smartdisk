#!/usr/bin/env python3
"""Generate the Markdown tables from the same evidence as the offline charts."""
import argparse
from pathlib import Path

from collect import ENGINES, ROOT, SIDES
from density import markdown as density_markdown
from experiments import markdown as experiments_markdown
from typesweep import markdown as types_markdown
from mix import markdown as mix_markdown
from sharing import markdown as sharing_markdown
from render import load


WORKLOADS = {
    "otto": "Otto", "rust": "Rust worktrees", "go": "Go cache", "development": "Source files",
    "logs": "Logs", "wal": "SQLite WAL", "delete": "SQLite DELETE",
}
PHASES = {
    "cold": "Clean build", "edit": "Rebuild after edit", "unchanged": "Unchanged", "restore": "Restore",
    "warm": "Unchanged after edit", "core-tests": "Core tests", "switch_new": "Second checkout",
    "switch_back": "Return to first", "total": "Total", "random_read": "Random reads",
    "atomic_save": "Atomic saves", "append_fsync": "Append and sync", "insert_commit": "Insert and commit",
    "update_commit": "Update and commit",
}


def size(n):
    return f"{n / 1e9:.2f} GB" if n >= 1e9 else f"{n / 1e6:.2f} MB"


def elapsed(ms):
    if ms < 1:
        return f"{ms * 1000:.1f} µs"
    return f"{ms:.2f} ms" if ms < 1000 else f"{ms / 1000:.3f} s"


def table(columns, rows):
    yield "| " + " | ".join(columns) + " |"
    yield "| --- |" + " ---: |" * (len(columns) - 1)
    for row in rows:
        if len(row) != len(columns):
            raise ValueError("wrong table shape")
        yield "| " + " | ".join(map(str, row)) + " |"
    yield ""


def storage(label, native, blood, rust):
    return [label, size(native), size(blood), size(rust), f"{native / blood:.2f}×", f"{native / rust:.2f}×"]


def markdown(data):
    m = data["metadata"]
    host = data["host"]
    tools = data["tools"]
    real = data["workloads"]["otto"]
    plan = data["project"]
    fixtures = data["fixtures"]
    yield "# What compression costs on this Mac\n"
    yield (f'Measured on {host["chip"]} with {host["memory_bytes"] // (1024 ** 3)} GiB of RAM, '
           f'macOS {m["macos"]}. Both versions use the same Swift interface, C storage and transport, '
           'SQLite settings and Apple codecs. The block engine changes between Blood and Rust. '
           'The volume stays compressed while mounted.\n')
    yield ("[Downloadable data and reproduction steps](../bench/results/) · "
           "[Build a local interactive report](../bench/report/) · [Limits and recovery](../README.md#limits-and-recovery)\n")
    if "performance" in data:
        yield "See [build performance](PERFORMANCE.md) for paired edits, multiple checkouts and timing breakdowns.\n"
    yield "## Space on the host\n"
    rows = []
    for key, title in WORKLOADS.items():
        w = data["workloads"][key]
        if key == "otto":
            for stage, phase in (("built", "fresh"), ("edited", "after edits"), ("tested", "after tests")):
                states = [w[s]["stages"][stage] for s in SIDES]
                rows.append(storage(title + ", " + phase, states[0].get("apfs_unique_bytes", states[0]["stat_allocated_bytes"]),
                                    *[s["physical_bytes"] for s in states[1:]]))
        else:
            rows.append(storage(title, w["native"]["allocated_bytes"], *[w[e]["physical_bytes"] for e in ENGINES]))
    yield from table(["Workload", "Native APFS", "Blood", "Rust", "Blood ratio", "Rust ratio"], rows)
    yield ("Native file allocation sums `st_blocks × 512`, counting each inode once. Build inventories also "
           "count each fully shared APFS data fork once. Diverged clones can still share extents. "
           "The compressed column uses the entire "
           "database and its side files after a checkpoint. These ratios compare file allocation to "
           "the backing store. They can differ from the change in free space reported by Finder.\n")
    for e in ENGINES:
        w = real[e]
        yield (f'After the test suite, {e.capitalize()} held {size(w["logical_bytes"])} of Otto files, '
               f'with {size(w["used_bytes"])} used inside APFS and {size(w["physical_bytes"])} on the host. '
               f'That is {w["logical_bytes"] / w["physical_bytes"]:.2f}× by file length '
               f'and {w["used_bytes"] / w["physical_bytes"]:.2f}× by APFS usage.\n')
    yield from mix_markdown(data)
    yield "## Elapsed time\n"
    yield ("Positive percentages mean more waiting than on native APFS. Each percentage compares medians. "
           "Check the individual runs before interpreting small differences. These tests ran on a working "
           "Mac, with warm OS caches and variable background activity.\n")
    rows = []
    for key, title in WORKLOADS.items():
        w = data["workloads"][key]
        for phase, text in PHASES.items():
            if phase in w["native"]["timings_ms"]:
                times = [w[s]["timings_ms"][phase] for s in SIDES]
                rows.append([title + " · " + text, *map(elapsed, times),
                             *[f"{100 * (t / times[0] - 1):+.1f}%" for t in times[1:]]])
    yield from table(["Operation", "APFS", "Blood", "Rust", "Blood change", "Rust change"], rows)
    yield (f'The [full project](../bench/real/) uses Otto revision `{plan["revision"][:12]}`, {plan["rustc"]}, '
           f'{plan["jobs"]} jobs, incremental compilation {"enabled" if plan["incremental"] else "disabled"}, '
           f'{real["native"]["trials"]} fresh trials per configuration and {plan["edits"]} tagged edits per trial. '
           f'Each trial passed {real["native"]["tests"]} core tests. Each mounted trial matched the entire '
           'output tree by paths, file types, modes, links and contents before and after remount. '
           'Each edited executable ran a check for its unique tag. Validation and checkpoints sit outside '
           'the timed compiler commands. Source edits on native APFS finished before timing started.\n')
    yield (f'The [smaller compiler tasks](../bench/builds/) use {fixtures["versions"]["rustc"]} and '
           f'{fixtures["versions"]["go"]}, {fixtures["jobs"]} jobs and {fixtures["edits"]} edits. '
           f'The comparison runs {data["workloads"]["rust"]["native"]["trials"]} fresh trials on each side, '
           'rotating all six possible orders. Each trial creates two Git worktrees with separate Cargo outputs '
           'and a common Go cache. Here the rebuild time includes saving the edit. '
           '[Source, log and database workloads](../bench/data/) use generated data '
           'and time operations separately from the final verification.\n')
    if "go_tools" in data:
        import go_tools
        yield from go_tools.markdown(data["go_tools"])
    if "native_apfs" in data:
        import native_experiment
        yield from native_experiment.markdown(data["native_apfs"])
    yield from experiments_markdown(data)
    yield from density_markdown(data)
    if "live_read" in data:
        import live_read
        yield from live_read.markdown(data)
    yield from types_markdown(data)
    yield "## CPU, memory and operations\n"
    yield ("Compiler CPU is user plus system time for the selected compiler command and its children. "
           "Helper CPU and counters cover the whole workload through the last checkpoint. The helper's peak "
           "resident memory excludes the UI, compiler and OS file cache. Native APFS needs no SmartDisk helper. "
           "Each number is the median of the applicable samples.\n")
    rows = []
    for task, title in WORKLOADS.items():
        for e in ENGINES:
            w = data["workloads"][task][e]
            h = w["helper"]
            cpu = elapsed(w["compiler_cpu_ms"]["edit"]) if w.get("compiler_cpu_ms") else "—"
            rows.append([title + " · " + e.capitalize(), cpu, elapsed(h["cpu_ms"]),
                         f'{h["peak_rss_bytes"] / 2**20:.1f} MiB', f'{h["reads"]:,.0f}', f'{h["writes"]:,.0f}',
                         f'{h["syncs"]:,.0f}', f'{h["commits"]:,.0f}'])
    yield from table(["Task", "Edit CPU", "Helper CPU", "Peak RAM", "Read requests", "Write requests",
                      "Sync calls", "Store commits"], rows)
    yield ("Native compiler CPU for one edit was " +
           ", ".join(WORKLOADS[k] + " " + elapsed(data["workloads"][k]["native"]["compiler_cpu_ms"]["edit"])
                     for k in ("otto", "rust", "go")) + ".\n")
    otto = data["workloads"]["otto"]
    if "compiler_peak_rss_bytes" in otto["native"]:
        yield "### Peak resident memory for each Cargo command\n"
        yield ("Each cell is the median of the peak resident sizes Darwin reported for that command "
               "through `wait4`. Concurrent process peaks can occur at different times. "
               "Keep this measure separate from the helper and the system file cache.\n")
        phases = ("cold", "edit", "warm", "core-tests")
        yield from table(["Storage", "First build", "Edit", "Cache hit", "Core tests"],
                         [[name, *[f'{otto[key]["compiler_peak_rss_bytes"][phase]/2**20:.1f} MiB'
                                   for phase in phases]]
                          for key, name in (("native", "Native APFS"), ("rust", "Rust"), ("blood", "Blood"))])
    yield "### Live heap in the mounted helper\n"
    yield ("These are median snapshots at the final checkpoint across Darwin malloc zones, including the "
           "common host and SQLite. Blocks count live allocations. Reserved memory can exceed the resident "
           "set. Peak RSS covers the helper through the corresponding checkpoint.\n")
    rows = []
    for task, title in WORKLOADS.items():
        values = [data["workloads"][task][e]["helper"] for e in ENGINES]
        if all("heap_bytes_in_use" in h for h in values):
            rows.append([title, *[f'{h["heap_bytes_in_use"] / 2**20:.2f}' for h in values],
                         *[f'{h["heap_blocks_in_use"]:,.0f}' for h in values],
                         *[f'{h["heap_bytes_allocated"] / 2**20:.2f}' for h in values]])
    yield from table(["Workload", "Blood MiB", "Rust MiB", "Blood blocks", "Rust blocks", "Blood reserved MiB",
                      "Rust reserved MiB"], rows)
    yield "## Block engines\n"
    yield (f'The [in-memory benchmark](../bench/engines/) ran {m["cases"]:,} matched conditions in '
           f'{m["processes"]:,} processes with {m["operations"]} timed operations each. '
           'Both engines had to match a byte model and the encoded footprint. The table gives Blood relative '
           'to Rust. Each condition contributes its median paired change to the overall median. '
           'Negative means less. Peak memory includes fixture, reference and read buffers.\n')
    rows = []
    for mode in ("reuse", "request"):
        row = data["summary"][mode]
        rows.append(["Reused" if mode == "reuse" else "Fresh", *[f'{row[k]:+.2f}%' for k in
                                                              ("wall", "cpu", "peak_rss", "p95")]])
    yield from table(["Buffers", "Wall time", "CPU", "Peak RAM", "p95 latency"], rows)
    yield "### Same binary data and build-volume settings\n"
    yield ("Each row uses 64 KiB LZBITMAP blocks, reusable workspaces and the same 4 MiB sample from the "
           "Otto executable. Throughput uses the requested bytes. A small overwrite can require a full block "
           "decode and recompression. The final encoded footprint must match across both engines. "
           "These measurements exclude APFS, the network transport and SQLite.\n")
    rows = []
    fields = data["fields"]
    for op, label in (("seq_read", "Sequential read"), ("seq_write", "Sequential write"),
                      ("random_read", "Random read"), ("random_write", "Random write"),
                      ("partial_write", "Partial write"), ("hot_read", "Hot read"), ("hot_write", "Hot write")):
        a, b, encoded, image, request = data["cases"]["reuse/lzbitmap/64/file/" + op]
        rows.append([label, f"{request:,}", f"{image / encoded:.2f}×",
                     *[f'{x[fields.index("mib_s")]:,.1f}' for x in (a, b)],
                     *[f'{x[fields.index("p95_us")]:,.2f}' for x in (a, b)]])
    yield from table(["Operation", "Bytes per call", "Both ratios", "Blood MiB/s", "Rust MiB/s",
                      "Blood p95 μs", "Rust p95 μs"], rows)
    yield "### Heap requests\n"
    a = data["allocations"]
    yield (f'The [allocation probe](../bench/allocations/) observed **{a["calls"]:,} heap requests and '
           f'{a["maps"]:,} mapping requests in {a["operations"]:,} warmed operations** on the reusable path '
           'across both engines. The helper allocates one workspace when it opens the store and additional '
           'workspaces on first parallel use, then reuses them. '
           'The probe covers the linked static archives and excludes internal calls in shared libraries. '
           'It does not characterize the Swift app, SQLite or either language in general.\n')
    rows = []
    for key, label in (("reuse", "Reuse"), ("request", "Fresh per call")):
        for engine in ENGINES:
            counts = a["totals"][key][engine]
            rows.append([label, engine.capitalize(), *[f'{counts[k]:,}' for k in (
                "cases", "setup_calls", "first_calls", "first_maps", "warm_ops", "warm_calls", "warm_bytes")]])
    yield from table(["Buffers", "Engine", "Cases", "Setup calls", "First calls", "First maps",
                      "Warm operations", "Warm calls", "Warm bytes requested"], rows)
    yield ("Each case runs in a fresh process. Setup and first use each occur once per case. "
           "Warm bytes sum all allocation requests over the full run. A process can request and free "
           "the same memory repeatedly. Use the resident memory tables for RAM usage.\n")
    rows = []
    setup = data["heap"]["reuse/lzbitmap/64/compressed_read"]
    for side in ENGINES:
        row = setup[side]
        rows.append([side.capitalize(), f"{row[3]:g}", f"{row[4]:,.0f}", f"{row[6]:g}",
                     f"{row[7]:,.0f}", f"{row[0]:g}", f"{row[1]:,.0f}"])
    yield from table(["64 KiB LZBITMAP read", "Setup calls", "Setup bytes", "First calls", "First bytes",
                      "Warm calls/op", "Warm bytes/op"], rows)
    rows = []
    for codec in ("lz4", "lzbitmap"):
        for op, label in (("compressed_read", "Compressed read"), ("write", "Write"),
                          ("partial_write", "Partial write")):
            pair = data["heap"]["request/" + codec + "/64/" + op]
            rows.append([codec.upper() + " · " + label, *[f"{pair[e][0]:g}" for e in ENGINES],
                         *[f"{pair[e][1]:,.0f}" for e in ENGINES]])
    yield from table(["Fresh buffers, 64 KiB", "Blood calls", "Rust calls", "Blood bytes", "Rust bytes"], rows)
    yield ("Bytes are allocation traffic per call. They do not measure peak live RAM. The build extension uses LZBITMAP "
           "with 64 KiB blocks and reusable buffers.\n")
    yield "## Mac application\n"
    rows = []
    for e in ENGINES:
        g = data["gui"][e]
        rows.append([e.capitalize(), f'{g["executable_bytes"]:,}', elapsed(g["startup_ms"]),
                     elapsed(g["startup_cpu_ms"]), elapsed(g["idle_cpu_ms_per_s"]),
                     f'{g["idle_rss_bytes"] / 2**20:.2f} MiB'])
    yield from table(["App", "Executable bytes", "Launch", "Launch CPU", "Idle CPU per second", "Idle RSS"], rows)
    yield (f'The [GUI probe](../bench/gui/) alternated {data["gui"]["rounds"]} hidden launches of each app. '
           'Launch ends when macOS reports the app finished launching. Idle measurements cover a one-second '
           'window after settling. The block engine runs in a separate on-demand process.\n')
    yield "## Implementation and build cost\n"
    rows = []
    for e in ENGINES:
        t = tools[e]
        build = t["fresh_median"]
        rows.append([e.capitalize(), t["code_lines"], f'{t["trimmed_characters"]:,}', f'{t["helper_bytes"]:,}',
                     elapsed(build["wall_ms"]), elapsed(build["cpu_ms"]), f'{build["peak_rss_bytes"] / 2**20:.1f} MiB',
                     elapsed(t["unchanged_median"]["wall_ms"])])
    yield from table(["Engine", "Lines", "Characters", "CLI bytes", "Fresh build", "CPU", "Peak RAM", "Unchanged"], rows)
    yield (f'Compilers were {tools["blood"]["compiler"]} and {tools["rust"]["compiler"]}. '
           'Source counts cover production engine code only. They exclude tests, blank lines, comments and '
           'indentation. Rust spells out additional checks on spans, alignment and native memory. '
           f'Shorter source does not guarantee easier maintenance. Timings use {data["tool_rounds"]} alternating '
           'pairs of release library builds with two jobs each. CPU and memory are the build command’s wait4 statistics. '
           'CLI size is the signed volume helper, excluding the graphical app.\n')
    yield from structure(data)
    yield from files_and_checks(data)


def structure(data):
    tools, shared = data["tools"], data["shared"]
    rows = []
    for e in ENGINES:
        t = tools[e]
        rows.append([e.capitalize(), *[f'{t[k]:,}' for k in ("app_bytes", "app_allocated_bytes", "icon_bytes",
                                                            "helper_bytes", "helper_text_bytes", "archive_bytes")]])
    yield from table(["Bytes", "App files", "App allocated", "Icon", "Helper", "Helper machine code",
                      "Build archive"], rows)
    yield ("Bundle file bytes include signatures and icons. Allocated bytes sum per-file blocks. Machine code is "
           "the volume helper’s Mach-O `__text` section, including common code. Static archives stay in the "
           "build directory. Their sizes include code the linker can omit.\n")
    yield "### Complexity\n"
    rows = []
    for e in ENGINES:
        t = tools[e]
        top, longest = t["most_decisions"], t["longest_function"]
        rows.append([e.capitalize(), t["functions"], t["decisions"]["decisions"], t["median_decisions"],
                     f'`{top}` ({t["breakdown"][top]["decisions"]})',
                     f'`{longest}` ({t["breakdown"][longest]["lines"]} lines)', t["longest_line"]])
    yield from table(["Engine", "Functions", "Decisions", "Median per function", "Most decisions",
                      "Longest function", "Max line characters"], rows)
    yield (f'Both variants share {shared["Swift"]:,} Swift lines and {shared["C"]:,} C and header lines under '
           f'`Sources/`. Both export {tools["rust"]["exports"]} operations to the common host and '
           f'import {tools["rust"]["imports"]} functions. '
           '[Rust](../Rust/src/lib.rs) consolidates read and write dispatch, including extra validation of '
           'address ranges, alignment and aliasing before constructing slices. [Blood](../Blood/blocks.blood) '
           'takes slices from the native caller and splits its read and write loops. It relies on that '
           'caller to supply valid, distinct backing buffers. The common native tests exercise both.\n')
    yield ("The [source inventory](../bench/structure.py) counts each conditional, loop, extra match arm, "
           "short-circuit operator, Rust `?` and `let … else` once. These are source-level decisions. "
           "They exclude macro expansion, compiler-generated checks and calls into other functions. "
           "Code layout affects line counts. These measures cannot establish defect rates.\n")
    rows = []
    for e in ENGINES:
        totals = tools[e]["decisions"]
        rows.append([e.capitalize(), totals["conditions"], totals["loops"], totals["match_choices"],
                     totals["short_circuit"], totals["propagation"], totals["let_else"]])
    yield from table(["Engine", "Conditionals", "Loops", "Extra match arms", "Short circuits", "?", "let … else"], rows)


def files_and_checks(data):
    yield from sharing_markdown(data)
    yield "## Media and repeated builds\n"
    yield ("The [media test](../bench/media/) creates the files once and copies the encoded bytes unchanged. "
           "Each case gets a fresh development volume without sharing. Generated noise and metadata on these "
           "small samples affect the outcome. A game-style ZIP is only a proxy for packaged assets.\n")
    titles = dict(h264="H.264 video", png="PNG", jpeg="JPEG", deflated_assets="ZIP assets", rgb="Raw RGB")
    rows = []
    for k, name in titles.items():
        values = data["media"][k]
        rows.append([name, *[size(values[e]) for e in SIDES],
                     *[f'{100 * (1 - values[e] / values["native"]):+.1f}%' for e in ENGINES]])
    yield from table(["Sample", "APFS", "Blood", "Rust", "Blood saved", "Rust saved"], rows)
    yield ("The [corpus test](../bench/corpus/) streams the same build files repeatedly and checks every copy "
           "after remounting. The repeated content favors sharing. Worktrees with different binaries and "
           "intermediates will usually share less. The last three rows show replacement, deletion and offline "
           "compaction. APFS can keep unused sectors until reuse. Compact only reclaims free SQLite pages.\n")
    rows = []
    count = len(data["corpus"]["blood"]) - 3
    for i, sample in enumerate(data["corpus"]["blood"]):
        label = (f"{i+1} sets" if i else "1 set") if i < count else (
            "Replace subset", "Delete one set", "Compact")[i-count]
        rows.append([label, f'{sample["files"]:,}', size(sample["logical_bytes"]),
                     *[size(data["corpus"][e][i]["physical_bytes"]) for e in ENGINES]])
    yield from table(["Stage", "Files", "File lengths", "Blood", "Rust"], rows)
    scale = data["scale"]
    steps = scale["steps"]
    yield "### Cross-engine readback at scale\n"
    yield (f'{scale["writer"].capitalize()} streamed {len(steps)} identical sets, writing '
           f'{size(steps[-1]["logical_bytes"])} of file data. After eject, {scale["reader"].capitalize()} '
           f'verified the store offline, remounted it and compared every file with its reference digest. '
           'Repeated byte streams give block sharing a favorable workload. These ratios cannot predict '
           'space for independent worktrees.\n')
    indexes = {0, len(steps) - 1}
    for threshold in (70e9, 150e9):
        indexes.update([i for i, s in enumerate(steps) if s["logical_bytes"] >= threshold][:1])
    yield from table(["Sets", "Files", "File lengths", "Host at checkpoint", "Ratio"],
                     [[i + 1, f'{steps[i]["files"]:,}', size(steps[i]["logical_bytes"]),
                       size(steps[i]["physical_bytes"]),
                       f'{steps[i]["logical_bytes"] / steps[i]["physical_bytes"]:.2f}×'] for i in sorted(indexes)])
    yield (f'The helper peaked at {scale["write_peak"] / 2**20:.1f} MiB on the first mount and '
           f'{scale["read_peak"] / 2**20:.1f} MiB on the second. The final ejected store occupied '
           f'{size(scale["final"])}. Creation through final verification took {scale["seconds"] / 60:.1f} '
           'minutes, including the per-set checks and remount.\n')
    t = data["tests"]
    yield "## Data integrity\n"
    if "codec_rejections" in t:
        yield (f'A [failed test build](INTEGRITY.md) exposed an LZMesh encoding that could not be decoded. '
               f'Both engines now store the original bytes on a failed compression check. Replaying the '
               f'problem block with and without sharing produced {t["codec_rejections"]:,} rejected encodings. '
               f'All expected bytes matched across {t["replay_mounts"]} mounts, {t["replay_partial_writes"]} '
               'one-byte updates and handoffs in both directions.\n')
    yield (f'The command tests include {t["rule_builds"]} compiler runs with folder overrides and '
           f'{t["rule_choices"]} volume selection checks. These include native exclusions, mismatched settings, '
           'ejected volumes and ambiguous destinations.\n')
    yield ("Both apps used their bundled helpers to copy three selected files with general and folder-specific "
           "rules to two matching volumes, then checked them again after eject, verify and remount. Each "
           "refused changed input, mismatched settings, an offline destination and overwriting an existing copy.\n")
    yield ("Earlier fault injection exposed silent damage from short reads during compaction and when "
           "overwriting part of a packed database page. Both engines shared the affected C code. "
           "Compaction now verifies data before commit. The SQLite file layer rejects incomplete in-range "
           "reads. The extended matrix reruns the previously failing calls.\n")
    yield (f'- [Storage failures](../bench/iofault/) passed {t["io"]:,} injected cases including '
           f'{t["io_crash"]:,} abrupt exits. [Offline stress](../bench/faults/) ran {t["random_steps"]:,} '
           f'random steps and {t["crashes"]:,} controlled storage-worker terminations.')
    yield (f'- The common engine interface passed {t["abi_edits"]:,} randomized writes, '
           f'{t["decoder_errors"]:,} injected decoder errors and {t["digest_errors"]:,} digest alterations.')
    if "fallback_configs" in t:
        yield (f'- The [fallback tests](../bench/recovery/fallback.c) reopened and checked data '
               f'{t["fallback_reopens"]:,} times in {t["fallback_configs"]} combinations of engine, '
               'codec and sharing policy, including rollback when storing the original block failed.')
    if "write_configs" in t:
        yield (f'- [Guarded writes](../bench/recovery/writes.c) matched the entire reference image after '
               f'{t["guarded_writes"]:,} writes, {t["aborted_writes"]:,} SQL rollbacks and '
               f'{t["write_reopens"]:,} reopens across {t["write_configs"]:,} configurations.')
    if "reuse_configs" in t:
        yield (f'- [Block reuse](../bench/recovery/reuse.c) passed {t["reuse_images"]:,} full image comparisons, '
               f'rejected {t["rejected_candidates"]:,} damaged candidates and completed one transport '
               f'task per request in {t["task_checks"]:,} multi-batch transfers.')
    if "range_configs" in t:
        yield (f'- [Read tests](../bench/recovery/reads.c) matched {t["read_ranges"]:,} byte ranges against '
               f'a reference array and rejected {t["rejected_reads"]:,} reads with missing or damaged '
               f'data across {t["range_configs"]:,} configurations.')
    yield (f'- [File tests](../bench/integrity/FILES.md) included {t["mutations"]:,} mounted operations, '
           f'{t["tree_checks"]:,} tree checks and {t["sparse_windows"]:,} window comparisons in 180 GB sparse '
           'files. These sparse files test 64-bit addressing with only a few populated blocks.')
    yield (f'- [SQLite recovery](../bench/transactions/) covered {t["client_kills"]:,} interrupted clients and '
           f'{t["db_checks"]:,} integrity checks. [Engine swaps](../bench/interop/) covered {t["handoffs"]:,} '
           f'handoffs across {t["mounts"]:,} mounts. {t["exports"]:,} recovery exports opened independently.')
    yield (f'- [Eject checks](../bench/ejection/) exercised {t["simulated_ejects"]} simulated scenarios. '
           f'[Live checks](../bench/lifecycle/) passed {t["lifecycles"]} lifecycle groups. '
           f'The bundled run command produced and tested {t["commands"]} Cargo and Go builds.')
    yield (f'- [Cargo placement checks](../bench/cargo_edits/) ran {t["cargo_launches"]} additional commands. '
           f'The previous executable still ran after each of {t["cargo_failures"]} deliberate compile failures. '
           'The next edit, remount and another edit all succeeded.\n')
    if t["package_commands"]:
        yield (f'  The built-in package launcher handled {t["package_commands"]} of those commands and rejected '
               f'{t["package_refusals"]} additional attempts with conflicting settings or changed paths.\n')
    yield ("**Use disposable caches and keep backups elsewhere.** The test groups overlap. Passing them does "
           "not certify power-loss safety, kernel crashes, forced termination of a live mount helper or a "
           "missing journal. An older consistent database can pass verification even when its newest "
           "committed changes are missing.\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=ROOT / "bench/results")
    args = parser.parse_args()
    print("\n".join(markdown(load(args.input))).rstrip())
