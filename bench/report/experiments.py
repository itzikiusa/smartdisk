"""Static tables for the two optional Otto workflows."""
from collect import ENGINES, SIDES


CHECK = "check-only"
SPLIT = "native-binary"
OPERATIONS = {
    CHECK: [("cold", "First check"), ("edit", "Check after edit"), ("warm", "Unchanged check"),
            ("diagnostic", "Expected error"), ("correct", "After correction"), ("restore", "After restore")],
    SPLIT: [("cold", "Clean build"), ("unchanged", "Unchanged build"), ("edit", "Rebuild after edit"),
            ("warm", "Unchanged after edit"), ("restore", "After restore"), ("core-tests", "Core tests")],
}
STAGES = {
    CHECK: [("built", "First check"), ("tested", "After restore")],
    SPLIT: [("built", "Clean build"), ("edited", "After restore"), ("tested", "After tests")],
}


def elapsed(ms):
    return f"{ms / 1000:.3f} s" if ms >= 1000 else f"{ms:.2f} ms"


def size(n):
    return f"{n / 1e9:.2f} GB" if n >= 1e9 else f"{n / 1e6:.2f} MB"


def comparison(label, values, display):
    baseline = values[0]
    changes = [f"{100 * (x / baseline - 1):+.1f}%" if baseline else "—" for x in values[1:]]
    return [label, *map(display, values), *changes]


def table(columns, rows):
    return ["| " + " | ".join(columns) + " |", "| --- |" + " ---: |" * (len(columns) - 1),
            *["| " + " | ".join(row) + " |" for row in rows], ""]


def split_controls(data, rows):
    regular = data.get("workloads", {}).get("otto", {}).get("native")
    if not regular:
        return []
    ordinary = regular["timings_ms"]["edit"]
    wrapped = rows["native"]["times"]["edit"]
    comparisons = [["Ordinary APFS", str(regular.get("trials", "—")), elapsed(ordinary), "—", "—", "—"]]
    for side in SIDES:
        row = rows[side]
        ms = row["times"]["edit"]
        label = "Split APFS" if side == "native" else side.capitalize() + " split"
        comparisons.append([label, str(row["trials"]), elapsed(ms), f"{100 * (ms / ordinary - 1):+.1f}%",
                            "—" if side == "native" else f"{100 * (ms / wrapped - 1):+.1f}%",
                            elapsed(row["wrapper_verify_ms"]["edit"])])
    return [
        "Ordinary APFS uses the regular build without the wrapper. Split APFS runs the wrapper with both "
        "directories on native storage. Differences between the controls can include trial variation. The remaining "
        "split tables use Split APFS for every percentage.", "",
        *table(["Rebuild after edit", "Trials", "Cargo elapsed", "vs ordinary APFS", "vs split APFS",
                "Separate check"], comparisons),
    ]


def split_checks(rows):
    checks = [[label, str(rows["native"]["counts"][phase]),
               *[elapsed(rows[s]["wrapper_verify_ms"][phase]) for s in SIDES]]
              for phase, label in OPERATIONS[SPLIT]]
    reuse = []
    for engine in ENGINES:
        probe = rows[engine]["reopen_reuse"]
        reuse.append([engine.capitalize(), f'{probe["count"]} of {rows[engine]["trials"]}',
                      *[elapsed(probe[key]) for key in ("before_ms", "cargo_ms", "after_ms")]])
    return [
        "#### Verification outside the Cargo timer", "",
        "Each check starts the verifier, validates the link and hashes the managed executable and any "
        "separate public copy. These medians exclude the independent executable probes. File reads between "
        "commands can warm OS caches.", "",
        *table(["After command", "Checks per side", "Split APFS", "Blood", "Rust"], checks),
        "After remount, Cargo had to report the executable as fresh. The benchmark verified and ran it "
        "before and after that extra build, with no new link generation. The times below cover the two "
        "wrapper checks and the Cargo command separately. Native APFS has no remount step.", "",
        *table(["After remount", "Reused", "Check before", "Cargo elapsed", "Check after"], reuse),
    ]


def markdown(data):
    """Return complete Markdown lines. Each experiment has a separate native control."""
    experiments = data["experiments"]
    lines = [
        "## Two more ways to work on Otto", "",
        "These [experiments](../bench/real/) use the same source revision, compiler, job count and incremental "
        "setting as the full build. Each compares against its own native APFS control. Positive changes mean "
        "more time or space. Times are medians of individual Cargo commands, including child processes. "
        "Source edits, result checks and storage checkpoints fall outside each command. CPU is user plus "
        "system time and can exceed elapsed time with several jobs.", "",
    ]
    for key in (CHECK, SPLIT):
        rows = experiments[key]
        control = rows["native"]
        n = control["trials"]
        native_label = "Split APFS" if key == SPLIT else "Native APFS"
        if key == CHECK:
            lines += [
                "### Compiler feedback with `cargo check`", "",
                "This run type-checks `ottod` without linking a runnable application. Cargo had to recheck the "
                "edited target, reuse unchanged results, report each specific injected error and accept each "
                "correction. Both mounted caches also passed a separate unchanged check after remount. "
                "There is no corresponding remount operation on the native control.", "",
            ]
        else:
            lines += [
                "### Link the executable on native APFS", "",
                "This [experimental wrapper](../bench/hotlink/) leaves the executable on native storage and "
                "puts compiler intermediates on the measured filesystem. Cargo elapsed time includes wrapper "
                "startup and staging. Post-build verification has a separate timer. Each split trial passed "
                f'{control["tests"]:,} core tests.', "",
                *split_controls(data, rows),
            ]
        scope = "split configuration" if key == SPLIT else "configuration"
        lines += [(f"One fresh trial per {scope}. Repeated edits in a single trial give limited evidence "
                   "about variation between builds." if n == 1 else
                   f"{n} fresh trials per {scope}. Counts include every timed command across those trials."), ""]
        for metric, label in (("times", "Elapsed"), ("compiler_cpu_ms", "Cargo CPU")):
            comparisons = []
            for phase, name in OPERATIONS[key]:
                entry = comparison(name, [rows[s][metric][phase] for s in SIDES], elapsed)
                entry.insert(1, str(control["counts"][phase]))
                comparisons.append(entry)
            lines += table([label, "Calls per side", native_label, "Blood", "Rust", "Blood change",
                            "Rust change"], comparisons)
        lines += table(["Host space", native_label, "Blood", "Rust", "Blood change", "Rust change"],
                       [comparison(name, [rows[s]["storage"][stage]["host"] for s in SIDES], size)
                        for stage, name in STAGES[key]])
        if key == SPLIT:
            lines += [
                "Each total adds the two directories within each trial before taking the median. The native "
                "target includes the managed executable, generation metadata and any separate Cargo copy. "
                "The intermediate tree includes Cargo’s symlink. The last column counts trials where the "
                "public executable had a different inode at the end. Shared APFS extents can affect physical use.", "",
            ]
            lines += table(["After tests", "Intermediates", "Native target", "Combined", "Distinct copies"],
                           [[native_label if s == "native" else s.capitalize(),
                             *[size(rows[s]["storage"]["tested"][k]) for k in ("cache", "native", "host")],
                             f'{rows[s]["distinct"]} of {n}'] for s in SIDES])
            lines += split_checks(rows)
    lines += ["### Helper cost in the experiments", "",
              "Helper CPU spans the full workflow from the initial checkpoint through the last checkpoint "
              "before readback and remount. Peak RSS covers the helper process through that point. "
              "Values are medians across trials. Native APFS uses no helper. Compiler memory was not sampled.", ""]
    lines += table(["Workflow", "Blood CPU", "Rust CPU", "Blood peak RSS", "Rust peak RSS"],
                   [[label, *[elapsed(experiments[key][e]["helper"]["cpu_ms"]) for e in ENGINES],
                     *[f'{experiments[key][e]["helper"]["peak_rss_bytes"] / 2**20:.1f} MiB' for e in ENGINES]]
                    for key, label in ((CHECK, "Cargo check"), (SPLIT, "Native link"))])
    return lines
