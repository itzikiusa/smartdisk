"""Summary tables for verified profile runs. Never embed raw paths or traces."""
import json
from pathlib import Path
import argparse
import re

from measured import gb, percent, ratio, read, table, require
import native_experiment
import typesweep


def sparse_cases(results, archives):
    """Keep sparse addressing tests separate from dense compression ratios."""
    size, window = 180_000_000_000, 128 * 1024
    points = [0, 2 << 30, 4 << 30, 8 << 30, 32 << 30, 70_000_000_000, 128 << 30, size]
    starts = [max(0, min(offset - window//2, size - window)) for offset in points]
    rows, digests = [], set()
    for engine in ("rust", "blood"):
        trial = results[engine]["large"]
        require(trial["verified"] is True and trial["engine"] == engine and trial["engine_build"] == archives[engine]
                and trial["file_bytes"] == size and trial["starts"] == starts and trial["window_bytes"] == window
                and len(trial["snapshots"]) == 3, "incomplete sparse file trial")
        phases = []
        for snap in trial["snapshots"]:
            check = snap["check"]
            require(0 < snap["physical_bytes"] < 2**30 and check["compared_bytes"] == (len(starts)*3-2) * window
                    and re.fullmatch("[a-f0-9]{64}", check["windows_sha256"]), "invalid sparse file observation")
            phases.append(check["windows_sha256"])
        require(len(set(phases)) == 3 and trial["compared_bytes"] == sum(
            snap["check"]["compared_bytes"] * 2 for snap in trial["snapshots"]), "invalid sparse file checks")
        digests.add(tuple(phases))
        rows.append([engine.capitalize(), f"{size/1e9:g}", len(starts), window//1024, len(phases),
                     f'{trial["compared_bytes"]/2**20:.1f}'])
    require(len(digests) == 1, "sparse data differs between engines")
    return table("180 GB sparse file · editing near the end of a large file",
                 ["Engine", "Logical GB", "Regions", "Region KiB", "Changes checked", "Compared MiB"], rows,
                 "Each engine wrote eight regions, edited them through a memory map, then shortened and "
                 "regrew the file. Each stage checked the regions and adjacent empty areas before and after "
                 "remounting. Both engines produced matching bytes. Most of this file was empty. "
                 "This checks large offsets and truncation. Only build data contributes to the Rust space estimate.")


def safety(root, checks, archives):
    import archive
    import collect

    checked = archive.checks(checks)
    values = collect.correctness(checked)
    values.update(collect.codec_replay(read(root, "replay-release"), archives))
    expected = dict(crashes=576, io=13122, mutations=12288, client_kills=400, handoffs=120,
                    replay_partial_writes=512, replay_mounts=12)
    require(all(values[k] == count for k, count in expected.items()), "different stress suite")
    names = [
        ("Interruption", "Store crashes", "crashes", "Reopens", "reopens"),
        ("I/O failures", "Injected cases", "io", "Of which abrupt exits", "io_crash"),
        ("Mounted files", "File operations", "mutations", "Tree comparisons", "tree_checks"),
        ("Database clients", "Interrupted clients", "client_kills", "Integrity checks", "db_checks"),
        ("Switching engines", "Handoffs", "handoffs", "Mounts", "mounts"),
        ("Reading", "Valid ranges", "read_ranges", "Invalid reads rejected", "rejected_reads"),
        ("Writing", "Guarded writes", "guarded_writes", "Rolled back", "aborted_writes"),
        ("Sharing", "Candidate comparisons", "reuse_images", "Rejected candidates", "rejected_candidates"),
        ("Bad encodings", "Fallback reopens", "fallback_reopens", "Replay rejections", "codec_rejections"),
        ("Editing after fallback", "One-byte writes", "replay_partial_writes", "Replay mounts", "replay_mounts"),
        ("Rule selection", "Tested choices", "rule_choices", "Routed builds", "rule_builds"),
        ("Lifecycle", "Lifecycle cases", "lifecycles", "Export comparisons", "exports"),
    ]
    return [table("What passed on disposable data", ["Suite", "Check", "Count", "Related check", "Count"],
                  [[title, task, f"{values[n]:,}", check, f"{values[m]:,}"] for title, task, n, check, m in names],
                  "Counts across both engines from the mounted stress suite and the separate regression replay. "
                  "The tests include expected errors. Each checks the result against a reference or expected "
                  "failure. Categories can overlap and do not represent independent chances of failure."),
            sparse_cases(checked, archives)]


def native(root):
    """One-time packing has a different lifetime and cost than mounted storage."""
    runs = [read(root, name) for name in ("native-matched", "native-consecutive")]
    require([r["edit_order"] for r in runs] == ["interleaved", "consecutive"]
            and all(r["edits"] == 8 and r["edit_mode"] == "varied" for r in runs),
            "unexpected native cache schedule")
    data = native_experiment.collect(
        dict(cargo=runs, go=read(root, "native-go"), edit=read(root, "native-edit")),
        dict(macos=runs[0]["system"], machine=runs[0]["machine"]), runs[0])
    require(data["go"]["rounds"] == 6
            and [s["compressed"] for s in data["edit"]["states"]] == [True]*3 + [False]*3
            and sum(run["times"]["edit"]["within_5pct"] for run in data["cargo"]) == 15,
            "native cache observations changed")
    summaries = []
    cache_rows = []
    for name, entry in zip(("Rust · alternating", "Rust · consecutive", "Go · six pairs"),
                           [*data["cargo"], data["go"]]):
        cargo = "edits" in entry
        timings = entry["times"]
        pack = entry["pack"]
        storage = entry["storage"]["edited" if cargo else "final"]
        cache_rows.append([name, gb(storage["native_bytes"]), gb(storage["packed_bytes"]),
                           ratio(storage["ratio"]), f'{pack["copy_wall_ms"]/1000:.2f}',
                           f'{pack["verify_wall_ms"]/1000:.2f}', f'{pack["wall_ms"]/1000:.2f}'])
        for phase in (["edit", "warm", "session", "restore"] if cargo else ["warm", "reopened"]):
            label = {"edit": "edit", "warm": "hit", "session": "total", "restore": "restore",
                     "reopened": "after readback"}[phase]
            t = timings[phase]
            a, b = t["native"], t["packed"]
            summaries.append([name + " · " + label, f'{a["wall_ms"]/1000:.3f}', f'{b["wall_ms"]/1000:.3f}',
                              percent(t["delta_pct"]), f'{t["within_5pct"]}/{t["pairs"]}',
                              f'{a["cpu_ms"]/1000:.2f} / {b["cpu_ms"]/1000:.2f}',
                              f'{a["peak_rss_bytes"]/2**20:,.0f} / {b["peak_rss_bytes"]/2**20:,.0f}'])
    changes = [[s["label"], f'{s["logical_bytes"]/1e6:.3f}', f'{s["allocated_bytes"]/1e6:.3f}',
                "Yes" if s["compressed"] else "No"] for s in data["edit"]["states"]]
    return [
        table("One-time APFS cache compression · space and preparation",
              ["Cache", "Control GB", "Packed GB", "Gain", "Copy s", "Verify s", "Setup s"], cache_rows,
              "Optional cache tools. Each run built a separate cache and packed it once with the macOS copier. "
              "Space covers active files after edits or the final Go hit. The control and packed folders are "
              "measured separately. Earlier copies, temporary space and the first build are excluded. "
              "Future writes can use ordinary space."),
        table("One-time APFS compression · speed during use",
              ["Workload", "Control s", "Packed s", "Change", "Within 5%", "CPU s", "Peak MiB"], summaries,
              "Each Rust total includes eight varied edits and eight hits. Go rows use the median of three hits "
              "per round and a separate hit after readback. CPU and peak RSS list control first, packed second. "
              "Peak is the largest child peak. Timings exclude packing and verification. Different system loads "
              "can make a packed cache appear faster."),
        table("Opening one APFS-compressed library for a one-byte edit",
              ["Action", "File MB", "Allocated MB", "Compressed"], changes,
              "The file remained compressed while reading. Opening for writing expanded it before the byte "
              "changed. Both originals and the edited copy matched the expected bytes. This test used the native "
              "one-time copier. SmartDisk’s mounted volumes keep compressing later writes.")
    ]


def file_choices(root):
    """Keep full precision for interactive thresholds and the displayed table for reference."""
    groups = typesweep.collect(read(root, "types"))["groups"]
    return [{k: group[k] for k in ("label", "rows", "sample_bytes")} for group in groups]


def payloads(root):
    sweep = typesweep.collect(read(root, "types"))
    names = dict(LZ4="LZ4", LZBITMAP="LZBitmap", LZFSE="LZFSE", LZMESH="LZMesh", LZRAVEN="LZRaven")
    output = []
    for kib in ("128", "64"):
        rows = []
        for group in sweep["groups"]:
            row = [group["label"]]
            for v in group["rows"][kib]:
                saved = ratio(v["ratio"]) if v["ratio"] else "All zeros"
                row.append(f'{saved} · {v["encode"]:,.0f} / {v["decode"]:,.0f}')
            rows.append(row)
        output.append(table(f"File types · {kib} KiB blocks",
                            ["Sample", *[names[k] for k in sweep["codecs"]]], rows,
                            f'Each result gives payload ratio · encode / decode MiB per second. Up to '
                            f'{sweep["sample_mib"]} MiB per type. The same sample goes through each codec. '
                            'All blocks decoded correctly. File I/O, deduplication and filesystem overhead are '
                            'excluded. Use mounted measurements to estimate actual disk space.'))
    return output


def profile(data):
    require(data["verified"] is True and data["reconciled"] is True and data["config"]["engine"] == "rust"
            and data["config"]["codec"] == "lzbitmap" and data["config"]["block_bytes"] == 65536
            and data["config"]["shared_blocks"] is True, "unexpected sample")
    rows, tools, caches, mapping, sweeps = [], [], [], [], []
    labels = {"rustc": "Compiler", "ld": "Linker", "rust-objcopy": "Strip symbols"}
    for index, item in enumerate(data["results"]):
        phase = item["phase"]
        require(item.get("advice") is None,
                "the base profile must not include requests from a prefetch experiment")
        name = "Restore" if phase == "restore" else "Edit " + str(index + 1)
        m = item["metrics"]
        t = item["times"]
        require(m["errors"] == t["requests"]["errors"] == 0 and item["candidates"] == 1320
                and t["max_gap_ns"] <= 100_000_000 and t["sampled_ns"] >= t["phase_ns"] * 0.95,
                "invalid sample")
        sweeps.append(f'{t["samples"]:,} samples, {t["max_gap_ns"]/1e6:.1f} ms largest gap')
        pending = m["written_bytes"] - t["requests"]["written_bytes"]
        rows.append([name, f'{item["seconds"]:.3f}', f'{m["read_bytes"]/1e9:.3f}',
                     f'{m["written_bytes"]/1e9:.3f}', f'{pending/1e6:.1f}', f'{m["read_ns"]/1e9:.3f}',
                     f'{m["encode_ns"]/1e9:.3f}', f'{m["commit_ns"]/1e9:.3f}', m["commits"]])
        for key, label in labels.items():
            p = t["processes"].get(key)
            if not p:
                tools.append([name + " · " + label] + ["—"] * 5)
                continue
            r = t["overlap"].get(key, dict(active_ns=0, read_bytes=0, written_bytes=0))
            tools.append([name + " · " + label, f'{r["active_ns"]/1e9:.3f}', f'{p["cpu_ns"]/1e9:.2f}',
                          f'{p["peak_group_rss_bytes"]/1048576:,.0f}', f'{r["read_bytes"]/1e6:,.0f}',
                          f'{r["written_bytes"]/1e6:,.0f}'])
        rd, wr = item["files"]["R"], item["files"]["W"]
        mapping.append([name, f'{rd["classes"].get(".rlib", {}).get("bytes", 0)/1e6:,.0f}',
                        f'{rd["unknown_bytes"]/1e6:,.0f}', f'{wr["classes"].get("ottod",{}).get("bytes",0)/1e6:,.0f}',
                        f'{wr["unknown_bytes"]/1e6:,.0f}'])
        caches.append([name, f'{t["requests"]["reads"]:,}'] +
                      [f'{r["avoided_ns"]/1e6:.2f}' for r in item["best"][1:]])
    return [
        table("A closer look at one fully compressed checkout",
              ["Command", "Wait s", "Read GB", "Write GB", "Outside wait MB", "Read s", "Encode s", "Commit s", "Commits"], rows,
              "Instrumented Rust helper, LZBitmap 64 KiB with sharing. Wait ends when Cargo returns. "
              "I/O includes the closing checkpoint. Outside wait is the portion of writes outside the command "
              "window, including deferred flushes. Totals matched the request trace. Timings can overlap. "
              "The executable passed signature and execution checks across remount."),
        table("When the volume did the work",
              ["Stage", "Innermost s", "Tool CPU s", "Group peak MiB", "Read MB", "Write MB"], tools,
              "The sampler targets 10 ms. Wall time and I/O follow the innermost process. Delayed writes can "
              "come from earlier stages. CPU and peak summed RSS cover each tool’s sampled lifetime, including "
              "time with child processes. Other tools and post-command flushes are excluded. In order of runs, "
              + " · ".join(sweeps) + "."),
        table("Which files matched the disk requests",
              ["Command", "Rust library reads MB", "Unknown reads MB", "Executable writes MB", "Unknown writes MB"],
              mapping, "Selected categories in the command window only. APFS extent maps before and after an edit "
              "can miss temporary files. Unmatched or ambiguous bytes remain unknown."),
        table("Simulation · time in whole reads a cache could serve, in milliseconds",
              ["Command", "Reads", "≤16 MiB", "≤64 MiB", "≤256 MiB", "≤1 GiB"], caches,
              "1,320 configurations replayed per trace, each starting empty. Best result chosen independently "
              "for each trace and memory limit. The sum includes overlapping waits and excludes cache overhead, "
              "partial hits and changes in timing. "
              "These estimates cover read work only. Build time needs separate measurement.")
    ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("analysis", type=Path)
    args = parser.parse_args()
    print(json.dumps(dict(results=profile(json.loads(args.analysis.read_text()))), allow_nan=False))
