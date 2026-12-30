"""Read a fixed set of private captures and expose validated numeric tables only."""
import json
from math import isclose
from pathlib import Path
import re
from statistics import median
import sys

# Keep the current tool's directory ahead of the offline report's modules.
sys.path.insert(1, str(Path(__file__).resolve().parents[1] / "report"))
import collect
import go_tools
import paired_builds
from paired_builds import integer, require, seconds
import workflows
import worktree_storage

SIDES = ("native", "rust", "blood")
ENGINES = SIDES[1:]
LABEL = dict(native="APFS", rust="Rust", blood="Blood")
MIB = 2 ** 20
DASH = "—"


def table(title, columns, rows, note):
    require(rows and all(len(r) == len(columns) for r in rows), "incomplete table")
    return dict(title=title, columns=columns, rows=[list(map(str, r)) for r in rows], note=note)


def percent(value):
    return f"{value:+.1f}%"


def ratio(value):
    return f"{value:.2f}×"


def gb(value):
    return f"{value / 1e9:.2f}"


def rss(value):
    return f"{value / MIB:,.1f}"


def policy(cfg):
    require(integer(cfg["block_bytes"]) and cfg["block_bytes"] in (4096, 8192, 16384, 32768, 65536, 131072)
            and type(cfg["shared_blocks"]) is bool, "invalid storage policy")
    return (f'{go_tools.CODECS[cfg["codec"]]} at {cfg["block_bytes"] // 1024} KiB '
            f'with sharing {"on" if cfg["shared_blocks"] else "off"}')


def build_info(run, cfg):
    version = re.fullmatch(r"rustc ([0-9]+\.[0-9]+\.[0-9]+)(?: \([\w .+-]+\))?", run["rustc"])
    require(version and integer(run["jobs"], 1) and type(run["incremental"]) is bool, "invalid Cargo settings")
    incremental = "on" if run["incremental"] else "off"
    return f'Rust {version[1]}, {run["jobs"]} jobs, incremental {incremental}. {policy(cfg)}.'


def read(root, name):
    path = root / (name + ".json")
    require(path.is_file() and not path.is_symlink(), "missing capture")
    return json.loads(path.read_text())


def identity(raw):
    tools = raw["engines"]
    require(raw["verified"] is True and set(tools) == set(ENGINES), "unverified toolchain")
    archives = {e: tools[e]["archive_sha256"] for e in ENGINES}
    require(len(set(archives.values())) == 2 and all(re.fullmatch("[a-f0-9]{64}", s)
            for s in archives.values()), "invalid engine identities")
    return archives


def operations(root):
    """Keep numeric observations and known labels, never benchmark input files."""
    data = collect.engine_data(root, prefix="release-")
    meta = data["metadata"]
    require(meta["engine_builds"] == identity(read(root, "toolchains"))
            and meta["processes"] == 20160 and meta["operations"] == 128 and meta["rounds"] == 4
            and len(data["cases"]) == 2520 and data["allocations"]["cases"] == 552, "incomplete operation grid")
    require(all(len(values) == 5 and all(len(row) == 6 and all(seconds(v, True) for v in row)
                for row in values[:2]) and all(integer(v) for v in values[2:])
                and 0 <= values[2] <= values[3] and values[4] > 0
                for values in data["cases"].values()), "invalid direct engine metrics")
    return dict(cases=data["cases"], allocation=data["allocations"]["totals"], summary=data["summary"])


def matching(cfg, side, archives):
    if side == "native":
        require(cfg is None, "unexpected native helper")
    else:
        require(cfg["engine"] == side and cfg["engine_build"] == archives[side], "wrong engine")


def checkouts(root, archives):
    runs = [read(root, "trees-" + side) for side in SIDES]
    for side, run in zip(SIDES, runs):
        matching(run["config"], side, archives)
    group, = worktree_storage.collect(dict(groups=[dict(name="Otto", runs=runs)]))["groups"]
    require(group["trees"] == 15, "partial checkouts")
    rows, costs = [], []
    for side in SIDES:
        item = group["sides"][side]
        native = side == "native"
        hits = item["points"][-1]["within_5pct"]
        times = []
        for phase in ("cold", "warm", "reopen"):
            cell = f'{item[phase + "_seconds"]:.3f}'
            if not native:
                cell += f' · {percent(item[phase + "_delta_pct"])} · {hits[phase]}/15'
            times.append(cell)
        rows.append([LABEL[side], *times, f'{item["cargo_seconds"]:,.1f}',
                     DASH if native else percent(item["cargo_delta_pct"])])
        h = item["helper"]
        costs.append([LABEL[side], gb(item["logical_bytes"]), gb(item["host_bytes"]),
                      ratio(item["native_per_host"]), gb(item["saved_bytes"]),
                      f'{item["cargo_cpu_seconds"]:,.1f}', f'{h["cpu_seconds"]:,.1f}' if h else DASH,
                      rss(h["peak_rss_bytes"]) if h else DASH])
    return [
        table("15 retained Otto checkouts", ["Storage", "Cold", "Warm", "Reopened", "Total s", "Total change"],
              rows, f'{build_info(group, group)} Phase cells show median seconds, change from the APFS median and how many '
              'matched commands took at most 105% of APFS time. Total covers 45 serial commands per side. '
              'Reopened hits follow full readback. Background load can vary across separate runs.'),
        table("Space and CPU across 15 checkouts",
              ["Storage", "Logical GB", "Host GB", "Gain", "Saved GB", "Cargo CPU s", "Helper CPU s", "Helper peak MiB"],
              costs, "Host space includes all retained outputs at the final build checkpoint. APFS counts full clones once. "
              "Cargo CPU covers all 45 commands. Helper counters stop before readback and reopening.")
    ]


def single(root, archives):
    runs = []
    for i in range(1, 4):
        for side in SIDES:
            trial = read(root, f"release-otto-{i}-{side}")
            matching(trial["config"], side, archives)
            require(trial["verified"] is True and trial["objcopy_checked"] is True and trial["edits"] == 5,
                    "unverified single checkout")
            rows = trial["samples"]
            for row in rows:
                require(not row.get("storage_error") and not row.get("errors")
                        and row.get("verified", True) is True, "failed build")
                if "metrics" in row:
                    paired_builds.check_metrics(row["metrics"])
                if row["phase"] in paired_builds.COMMANDS:
                    require(seconds(row["seconds"]) and seconds(row["user_seconds"], True)
                            and seconds(row["system_seconds"], True), "bad command measurement")
            by_phase = {r["phase"]: r for r in rows}
            manifest = by_phase["readback"]
            require(re.fullmatch("[0-9a-f]{64}", manifest["sha256"]) and
                    all(manifest[k] == by_phase["tested"][k] for k in ("files", "logical_bytes")),
                    "missing readback")
            if side != "native":
                require(all(manifest[k] == by_phase["reread"][k] for k in ("files", "logical_bytes", "sha256"))
                        and all(integer(by_phase[p]["physical_bytes"], 1) for p in ("built", "edited", "tested")),
                        "invalid remount")
            runs.append(trial)
    require(len({(r["machine"], r["system"]) for r in runs}) == 1, "different machines")
    summary = collect.projects(runs)
    times, space = [], []
    heap = all(all(integer(summary[e]["helper"].get(k), 1) for k in ("heap_bytes_in_use", "heap_blocks_in_use"))
               for e in ENGINES)
    for phase, text, count in (("cold", "Cold", 3), ("edit", "Edited", 15), ("warm", "Warm", 15),
                               ("core-tests", "Core tests", 3)):
        row = [text, count]
        for side in SIDES:
            item = summary[side]
            elapsed = item["timings_ms"][phase]
            row.append(f'{elapsed/1000:.3f} · {item["compiler_cpu_ms"][phase]/1000:.3f} · '
                       f'{rss(item["compiler_peak_rss_bytes"][phase])}')
            if side != "native":
                row.append(percent(100 * (elapsed / summary["native"]["timings_ms"][phase] - 1)))
        times.append(row)
    for side in SIDES:
        item = summary[side]
        field = "physical_bytes" if side != "native" else "apfs_unique_bytes"
        sizes = [item["stages"][p][field] for p in ("built", "edited", "tested")]
        h = item.get("helper")
        if h:
            require(seconds(h["cpu_ms"], True) and integer(h["peak_rss_bytes"], 1), "invalid helper")
        space.append([LABEL[side], *map(gb, sizes), ratio(summary["native"]["allocated_bytes"] / sizes[-1]),
                      f'{h["cpu_ms"]/1000:.2f}' if h else DASH, rss(h["peak_rss_bytes"]) if h else DASH])
        if heap:
            space[-1].extend([rss(h["heap_bytes_in_use"]), f'{h["heap_blocks_in_use"]:,}'] if h else [DASH, DASH])
    tests = summary["native"]["tests"]
    require(integer(tests, 1), "no test count")
    return [
        table("One Otto checkout across three runs", ["Phase", "Per side", "APFS", "Rust", "Rust change", "Blood", "Blood change"],
              times, f'{build_info(runs[0], runs[1]["config"])} Each cell gives elapsed seconds, command CPU seconds and peak RSS '
              f'in MiB. Values are medians per command. Changes compare elapsed medians across separate runs. '
              f'Each run passed {tests:,} core tests.'),
        table("Retained space and helper cost for one checkout",
              ["Storage", "Cold GB", "Restored GB", "Tested GB", "Gain", "Helper CPU s", "Helper peak MiB"]
              + (["Live heap MiB", "Live blocks"] if heap else []),
              space, "Medians over three runs. Gain compares host space after tests. Helper CPU covers the entire "
              "sequence through the test checkpoint. Helper memory is the median run peak."
              + (" Heap figures count allocations still live at that checkpoint." if heap else ""))
    ]


def go(root, archives):
    trial = go_tools.collect(read(root, "go-tools"), archives)
    require(trial["rounds"] == 6, "incomplete rotations")
    rows = []
    for side in SIDES:
        c = trial["cases"][side]
        times = []
        for p in ("cold", "warm", "reopened"):
            cell = f'{c[p]/1000:.3f}'
            if side != "native":
                cell += f' · {percent(c[p + "_pct"])} · {c[p + "_within"]}/6'
            times.append(cell)
        rows.append([LABEL[side], *times, f'{c["host"]/1e6:.1f}', ratio(c["ratio"]),
                     f'{c["command_cpu"]/1000:.2f}', f'{c["helper_cpu"]/1000:.2f}' if "helper_cpu" in c else DASH,
                     rss(c["rss"]) if "rss" in c else DASH])
    return [table("Go standard library and tools across six rotations",
                  ["Storage", "Cold", "Warm", "Reopened", "Host MB", "Gain", "CPU s", "Helper CPU s", "Helper peak MiB"],
                  rows, f'{trial["version"]} with {trial["label"]}. Times show median seconds, median paired change '
                  'and rounds within 5% of APFS or faster. Warm uses three hits per round. CPU covers the cold build '
                  'and helper counters include its checkpoint. All cache hits compiled zero packages.')]


def commands(root, archives, tools, prefix, order):
    raw = [read(root, prefix + "-" + e) for e in ENGINES]
    groups = workflows.collect(raw, raw[0], archives)
    require(len(groups) == 2 and all(groups[0][k] == groups[1][k] for k in
            ("rustc", "machine", "system", "strip")), "incompatible command groups")
    rows = []
    for e, group in zip(ENGINES, groups):
        require(group["edit_order"] == order and group["edits"] == 6 and group["edit_mode"] == "varied"
                and group["config"]["engine"] == e and policy(group["config"]) == policy(groups[0]["config"])
                and workflows.helper_identity(group, tools) == "App helper", "unexpected workflow")
        cases = group["cases"]
        require({c["mode"] for c in cases} == ({"native", "active", "package"} if order == "interleaved"
                else {"native", "active"}), "incomplete workflow")
        for case in cases:
            h = case["helper"]
            mode = {"native": "APFS", "package": "Package", "active": "Active"}[case["mode"]]
            delta = case["total_s"] - cases[0]["total_s"]
            rows.append([LABEL[e] + " · " + mode, f'{case["edit_s"]:.3f}', percent(case["delta_pct"]) if h else DASH,
                         f'{case["within"]}/6' if h else DASH, f'{case["warm_s"]:.3f}', f'{case["total_s"]:.2f}',
                         f'{delta:+.2f} s · {percent(case["total_pct"])}' if h else DASH,
                         gb(case["edited"]["host_bytes"]), ratio(case["ratio"]), f'{case["cpu_s"]:.2f}',
                         f'{h["cpu_s"]:.2f}' if h else DASH, rss(h["peak_rss_bytes"]) if h else DASH])
    return [table("Six matched edits per engine · " + order,
                  ["Trial", "Edit s", "Change", "Within 5%", "Warm s", "Total s", "Total change",
                   "Host GB", "Gain", "CPU s", "Helper CPU s", "Helper peak MiB"], rows,
                  f'{build_info(groups[0], groups[0]["config"])} Each engine has its own APFS control. '
                  'Package keeps the active package native. Active keeps its incremental files native too. '
                  'Change is the median paired difference for varied synthetic edits. Total includes six edits, '
                  'six hits and automatic checks. Space covers both locations. Helper CPU includes the checkpoint. '
                  'Helper memory is the mount peak through the last edit, including the cold build.')]


def shared_cases(root, archives, tools):
    """Project a validated five-way schedule onto one shared APFS reference."""
    return compare_cases(read(root, "active-joint"), archives, tools)


def compare_cases(raw, archives, tools):
    groups = workflows.collect([raw], raw, archives)
    require(raw["schema"] == 2 and len(groups) == 4 and raw["edits"] == 10,
            "incomplete shared comparison")
    reference = groups[0]["cases"][0]
    entries = [("APFS", reference)]
    for group in groups:
        native, active = group["cases"]
        require(group["shared_control"] and group["incremental"] and native == reference
                and native["mode"] == "native" and active["mode"] == "active"
                and workflows.helper_identity(group, tools) == "App helper", "unmatched active workflow")
        cfg = group["config"]
        entries.append((LABEL[cfg["engine"]] + " · " + go_tools.CODECS[cfg["codec"]], active))

    return raw, entries


def day(root, archives, tools):
    _, entries = shared_cases(root, archives, tools)
    return cost_scenarios(entries)


def cost_scenarios(entries):
    reference = entries[0][1]["edit_times"]
    scenarios = []
    for label, case in entries:
        edit = sum(case["edit_times"]) / len(case["edit_times"])
        warm = sum(case["warm_times"]) / len(case["warm_times"])
        require(isclose(10 * (edit + warm), case["total_s"]), "unmatched daily cost")
        slow = [dict(index=i, native=native, seconds=elapsed)
                for i, (native, elapsed) in enumerate(zip(reference, case["edit_times"]), start=1)
                if elapsed > native * 1.05]
        require(not slow if label == "APFS" else len(slow) + case["within"] == 10,
                "inconsistent matched edit counts")
        scenarios.append(dict(label=label, cold=case["cold_s"], edit=edit, warm=warm, ratio=case["ratio"],
                              total=case["total_s"], slow=slow))
    return scenarios


def joint(root, archives, tools):
    return build_tables(*shared_cases(root, archives, tools))


def build_tables(raw, entries):
    reference = entries[0][1]
    timing, costs, io = [], [], []
    count = raw["edits"]
    for label, row in entries:
        h = row["helper"]
        hits = sum(b <= 1.05 * a for a, b in zip(reference["warm_times"], row["warm_times"]))
        extra = row["total_s"] - reference["total_s"]
        timing.append([label, f'{row["cold_s"]:.2f}', f'{row["edit_s"]:.3f}',
                       percent(row["delta_pct"]) if h else DASH, f'{row["within"]}/{count}' if h else DASH,
                       f'{row["warm_s"]:.3f}', f'{hits}/{count}' if h else DASH, f'{row["total_s"]:.2f}',
                       f'{extra:+.2f} s · {percent(row["total_pct"])}' if h else DASH])
        storage = row["edited"]
        if h:
            samples = h["per_edit"]
            peak = max(range(count), key=lambda n: row["edit_times"][n])
            largest = max(range(count), key=lambda n: samples[n]["read_bytes"])
            io.append([label, f'{h["read_bytes"]/1e6:,.1f}',
                       f'{median(x["written_bytes"] for x in samples)/1e6:,.1f}',
                       f'{row["edit_times"][peak]:.2f}', f'{samples[peak]["read_bytes"]/1e6:,.1f}',
                       f'{samples[largest]["read_bytes"]/1e6:,.1f}', f'{row["edit_times"][largest]:.2f}'])
        native_bytes = storage["native_bytes"] if h else storage["host_bytes"]
        costs.append([label, gb(storage["host_bytes"] - native_bytes), gb(native_bytes), gb(storage["host_bytes"]),
                      ratio(row["ratio"]), f'{row["cpu_s"]:.2f}', f'{h["cpu_s"]:.2f}' if h else DASH,
                      rss(h["peak_rss_bytes"]) if h else DASH])
    pairs = [[i + 1, *[f'{r["edit_times"][i]:.3f} · {r["warm_times"][i]:.3f}' for _, r in entries]]
             for i in range(count)]
    mode = {"varied": "varied synthetic", "tag": "tag-only"}[raw["edit_mode"]]
    return [
        table("Ten matched edits with one APFS control",
              ["Storage", "Cold s", "Edit s", "Edit change", "Edits within 5%", "Hit s", "Hits within 5%",
               "Total s", "Total change"], timing,
              f'Rust {raw["rustc"].split()[1]}, {raw["jobs"]} jobs, incremental on. Each layout ran the same '
              f'{mode} edits in rotating order. Edit and hit times are medians. Edit change uses matched percentages. '
              'Counts include faster commands. Total covers ten edits and ten hits including automatic checks. '
              'Each cold build ran once and is separate.'),
        table("Shared comparison · space and edit costs",
              ["Storage", "Store GB", "Native GB", "Host GB", "Gain", "Command CPU s", "Helper CPU s", "Helper peak MiB"],
              costs, "APFS uses cargo build. Compressed layouts use cargo rustc with 128 KiB blocks and sharing on. "
              "The active package and its incremental files stay on APFS. Host space includes both locations after "
              "source restoration. CPU shows medians per edit. Helper counters include checkpoints. "
              "Helper memory is the mount peak through the last edit, including the cold build."),
        table("How much work reached the compressed volume",
              ["Setup", "Read MB", "Write MB", "Slowest s", "Reads then MB", "Most read MB", "Wait then s"], io,
              "Median requested read and write bytes per edit through checkpoint. The last four columns pair "
              "the slowest edit with its own reads and the largest read volume with that edit’s duration. "
              "APFS can satisfy reads in memory. Native package traffic stays outside these counters."),
        table("Every edit and its next cache hit", ["Edit", *[label for label, _ in entries]], pairs,
              "Each cell gives edit seconds followed by unchanged build seconds. Rows match the same source change "
              "across all five layouts.")
    ]


def paired(root, archives):
    record = read(root, "pairs-fixed")
    run, = paired_builds.collect(dict(runs=[dict(id="fixed", label="Fixed edits", record=record)]))["runs"]
    settings = run["settings"]
    require(settings["edit_mode"] == "tag", "different paired experiment")
    rows = []
    layout = {paired_builds.ORDINARY: "Full", paired_builds.SPLIT: "Native executable",
              paired_builds.DELTA: "Changed ranges"}
    for case in run["cases"]:
        side = case["engine"]
        if side != "native":
            require(case["engine_build"] == archives[side], "different paired archive")
        name = LABEL[side] + " · " + layout[case["layout"]] if side != "native" else LABEL[side]
        if case["label"] == "Control":
            name += " control"
        h = case["helper"]
        tested = case["storage"]["tested"]
        rows.append([name, f'{case["checked_edit_s"]:.3f}', percent(case["checked_delta_pct"]) if h else DASH,
                     f'{case["checked_within_5pct"]}/{settings["edits"]}' if h else DASH,
                     f'{case["checked_warm_s"]:.3f}', gb(tested["host_bytes"]), ratio(tested["ratio"]),
                     f'{case["cpu_s"]:.2f}', f'{h["cpu_s"]:.2f}' if h else DASH,
                     rss(h["peak_rss_bytes"]) if h else DASH])
    return [table("Executable placement · matched tag edits",
                  ["Layout", "Edit s", "Change", "Within 5%", "Warm s", "Host GB", "Gain",
                   "Cargo CPU s", "Helper CPU s", "Helper peak MiB"], rows,
                  f'{build_info(settings, settings)} All layouts share one APFS control. Changes use paired medians. '
                  'Wall times include wrapper verification and exclude launcher startup. Command CPU excludes '
                  'external checks. Helper counters extend through checkpoints. Helper memory includes the cold '
                  'build through the last edit. Space is measured after tests.')]


def implementation(raw):
    rounds = raw["rounds"]
    require(raw["jobs"] == 2 and integer(rounds, 2) and rounds % 2 == 0, "invalid toolchain sequence")
    shared = raw["shared"]
    require(all(integer(shared[k], 1) for k in ("Swift", "C")), "missing shared source counts")
    source, cost = [], []
    for e in ENGINES:
        item = raw["engines"][e]
        require(all(integer(item[k], 1) for k in ("code_lines", "test_lines", "functions", "helper_bytes",
                    "archive_bytes", "app_bytes")), "invalid toolchain size")
        funcs = item["breakdown"]
        scores = [f["decisions"] for f in funcs.values()]
        require(len(scores) == item["functions"] and all(integer(n) for n in scores)
                and item["decisions"]["decisions"] == sum(scores), "incomplete decision counts")
        source.append([LABEL[e], item["code_lines"], item["test_lines"], item["functions"], sum(scores), max(scores),
                       f'{item["archive_bytes"]/1e6:.2f}', f'{item["helper_bytes"]/1e6:.2f}',
                       f'{item["app_bytes"]/1e6:.2f}'])
        for key, label in (("fresh", "Clean"), ("unchanged", "Unchanged")):
            samples = item[key]
            require(len(samples) == rounds and all(seconds(r["wall_ms"]) and seconds(r["cpu_ms"], True)
                    and integer(r["peak_rss_bytes"], 1) for r in samples), "bad toolchain timing")
            times = {k: median(s[k] for s in samples) for k in ("wall_ms", "cpu_ms", "peak_rss_bytes")}
            require(all(isclose(value, item[key + "_median"][k]) for k, value in times.items()),
                    "incorrect toolchain median")
            cost.append([LABEL[e], label, f'{times["wall_ms"]:.2f}', f'{times["cpu_ms"]:.2f}',
                         rss(times["peak_rss_bytes"])])
    return [
        table("Rust and Blood implementation size",
              ["Engine", "Code lines", "Test lines", "Functions", "Decisions", "Most in one function",
               "Archive MB", "Helper MB", "App MB"], source,
              f'Both share {shared["Swift"]:,} Swift and {shared["C"]:,} C lines. Decision counts are syntax '
              'estimates. Compiler archives are intermediate files. The app bundle includes the helper.'),
        table("Building the block engine", ["Engine", "Build", "Wall ms", "CPU ms", "Peak MiB"], cost,
              f'Medians over {rounds} builds per condition with two jobs. These costs apply to compiling the engine.')
    ]


def gui(root, tools):
    data = collect.gui_trials(read(root, "gui"), tools)
    rows = []
    for engine in ENGINES:
        c = data[engine]
        require(all(seconds(c[k], True) for k in ("startup_ms", "startup_cpu_ms", "idle_cpu_ms_per_s",
                "idle_rss_bytes")), "invalid GUI measurement")
        rows.append([LABEL[engine], f'{c["startup_ms"]:.1f}', f'{c["startup_cpu_ms"]:.1f}',
                     f'{c["idle_cpu_ms_per_s"]:.3f}', rss(c["idle_rss_bytes"])])
    return [table("Desktop app at launch and idle",
                  ["Engine", "Launch ms", "Launch CPU ms", "Idle CPU ms per s", "Idle RSS MiB"], rows,
                  f'Medians of {data["rounds"]} alternating launch rounds. The short idle window measures the '
                  'desktop app. A zero can reflect timer resolution.')]


def load(root):
    """Only fixed section labels reach the page on validation or input failures."""
    root = Path(root)
    tables, warnings = [], []
    try:
        raw = read(root, "toolchains")
        archives = identity(raw)
        tools = raw["engines"]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return dict(tables=[], warnings=["Engine identities could not be verified. Comparisons are unavailable."])
    sources = [
        ("Checkout measurements", checkouts, (root, archives)),
        ("Interleaved commands", commands, (root, archives, tools, "cli-active", "interleaved")),
        ("Consecutive commands", commands, (root, archives, tools, "cli-inc", "consecutive")),
        ("Single checkout", single, (root, archives)),
        ("Go tools", go, (root, archives)),
        ("Paired executable layouts", paired, (root, archives)),
        ("Implementation and build costs", implementation, (raw,)),
        ("Desktop launch and idle", gui, (root, tools)),
    ]
    for label, render, args in sources:
        try:
            tables.extend(render(*args))
        except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, ArithmeticError):
            warnings.append(label + " omitted because the source records are missing or failed validation.")
    return dict(tables=tables, warnings=warnings)
