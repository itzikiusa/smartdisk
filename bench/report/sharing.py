"""Report measured block sharing separately from compiler cache reuse."""
from itertools import permutations
from math import isfinite
from statistics import median
import apfs_cost


ENGINES = ("blood", "rust")
SIDES = ("native", *ENGINES)
BLOCK = 64 * 1024
GIB = 1024**3
LANGUAGES = ("go", "rust")
PHASES = ("cold", "edit_a", "warm_a", "resume_a", "switch", "edit_b", "warm_b",
          "switch_back", "final_a", "final_b")
ROUTES = dict(accepted=34, rejected=42, overrides=4)
OPERATIONS = ("cold", "edit", "unchanged", "switch_new", "switch_back")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def settings(cfg, engine, archives, profile=None, *, shared=True):
    require(isinstance(cfg, dict) and engine in ENGINES and cfg.get("engine", engine) == engine and
            cfg["engine_build"] == archives[engine] and cfg["shared_blocks"] is shared and
            cfg["codec"] == "lzbitmap" and cfg["block_bytes"] == BLOCK, "different sharing configuration")
    if profile:
        require(cfg["id"] == profile and cfg["engine"] == engine and type(cfg["capacity_bytes"]) is int
                and 0 < cfg["capacity_bytes"] <= 1 << 44, "wrong sharing profile or capacity")


def measurement(raw, capacity):
    keys = ("slots", "objects", "stored_bytes", "unshared_bytes")
    require(isinstance(raw, dict) and all(k in raw for k in keys), "missing block counters")
    slots, objects, stored, unshared = (raw[k] for k in keys)
    require(all(type(raw[k]) is int for k in keys) and 0 < objects <= slots <= capacity // BLOCK,
            "invalid number of mapped blocks or stored objects")
    duplicates = slots - objects
    saved = unshared - stored
    require(objects <= stored <= objects * BLOCK and duplicates <= saved <= duplicates * min(stored, BLOCK)
            and (objects != 1 or unshared == stored * slots), "inconsistent shared payload sizes")
    # Differences and percentages must be computed on the same verified image.
    return dict(slots=slots, objects=objects, duplicates=duplicates, stored_bytes=stored,
                unshared_bytes=unshared, saved_bytes=saved, saved_pct=100 * saved / unshared)


def summarize(name, engine, samples, total=None):
    require(samples, "no measured sharing trials")
    values = {k: median(sample[k] for sample in samples) for k in samples[0]}
    return dict(name=name, engine=engine, trials=len(samples), total=total or len(samples), **values)


def project_runs(projects, archives):
    evidence = {e: [] for e in ENGINES}
    totals = dict.fromkeys(SIDES, 0)
    for run in projects:
        require(run["verified"] is True and "layout" not in run, "failed or nonstandard Otto trial")
        cfg = run["config"]
        engine = cfg["engine"] if cfg is not None else "native"
        checks = [s for s in run["samples"] if s["phase"] == "verify"]
        totals[engine] += 1
        if cfg is None:
            require(not checks, "unexpected native image")
            continue
        settings(cfg, engine, archives)
        require(len(checks) == 1 and not any(s.get("metrics", {}).get("errors") for s in run["samples"]),
                "missing Otto verification or storage error")
        # Older trials predate the counter. A missing observation is never a zero.
        if "sharing" in checks[0]:
            evidence[engine].append(measurement(checks[0]["sharing"], 128 * GIB))
    require(len(set(totals.values())) == 1 and len(evidence["blood"]) == len(evidence["rust"]),
            "unpaired Otto measurements")
    return [summarize("Otto after tests", e, evidence[e], totals[e]) for e in ENGINES]


def worktree_side(trials, side, summary, edits):
    """Match compare.py's pooled command medians and final host checkpoint."""
    times = {}
    for phase in OPERATIONS:
        count = edits if phase in ("edit", "unchanged") else 1
        batches = [r["samples"][phase] for r in trials]
        require(all(len(batch) == count for batch in batches), "missing worktree command")
        values = [command["edit_and_build_ms"] for batch in batches for command in batch]
        require(all(type(x) in (int, float) and isfinite(x) and x > 0 for x in values),
                "invalid worktree time")
        times[phase] = median(values)
    require(times == summary["timings_ms"], "worktree timings disagree with raw commands")
    result = dict(times=times)
    if side == "native":
        require(all("sharing" not in t and "checkpoints" not in t for t in trials), "invalid native control")
        host = [apfs_cost.host(t["two_checkouts"]) for t in trials]
        key = "allocated_bytes"
    else:
        host = []
        for trial in trials:
            points = trial["checkpoints"]
            require(len(points) == 3 and all(p["metrics"]["errors"] == 0 for p in points) and
                    points[-1]["physical_bytes"] == trial["two_checkouts"]["backend_end_bytes"],
                    "missing worktree checkpoint or storage error")
            host.append(points[-1]["physical_bytes"])
            start, end = points[0]["metrics"], points[-1]["metrics"]
            cpu = [end[k] - start[k] for k in ("user_cpu_us", "system_cpu_us")]
            metrics = trial["metrics"]
            require(metrics["errors"] == 0 and all(type(x) is int and x >= 0 for x in cpu) and
                    metrics["cpu_ms"] == sum(cpu) / 1000 and type(metrics["peak_rss_bytes"]) is int and
                    metrics["peak_rss_bytes"] == end["peak_rss_bytes"] > 0, "incorrect helper metrics")
        key = "physical_bytes"
        for field in ("cpu_ms", "peak_rss_bytes"):
            result[field] = median(t["metrics"][field] for t in trials)
            require(result[field] == summary["helper"][field], "helper summary mismatch")
    result["host_bytes"] = median(host)
    require(all(type(x) is int and x > 0 for x in host) and result["host_bytes"] == summary[key],
            "worktree host allocation mismatch")
    return result


def worktree_runs(builds, unshared, archives):
    fields = ("schema", "system", "machine", "sqlite", "versions", "fixtures", "jobs", "edits", "seed",
              "rounds", "placement", "retained_outputs")
    require(all(builds[k] == unshared[k] for k in fields) and builds["schema"] == 1 and
            all(type(builds[k]) is int for k in ("jobs", "edits", "seed", "rounds")) and
            builds["fixtures"] and all(builds["versions"][k] for k in ("rustc", "cargo", "go")) and
            builds["jobs"] > 0 and builds["edits"] > 0 and builds["rounds"] == 6 and
            builds["placement"] == "runner", "sharing groups use different compiler fixtures or settings")
    evidence = []
    cost = dict(rounds=builds["rounds"], edits=builds["edits"])
    for mode, group in (("on", builds), ("off", unshared)):
        require(group["verified"] is True and group["retained_outputs"] is True,
                "compiler outputs must be retained through verification")
        cost[mode] = {}
        for lang in ("rust", "go"):
            workload = group["workloads"][lang]
            rows = workload["samples"]
            require(len(rows) == 6 and {tuple(t["order"]) for t in rows} == set(permutations(SIDES)),
                    "incomplete paired compiler measurements")
            cost[mode][lang] = {}
            for side in SIDES:
                trials = [row[side] for row in rows]
                if side != "native":
                    observed = []
                    for trial in trials:
                        require(trial.get("id", "builds") == "builds", "unexpected worktree profile")
                        settings(trial, side, archives, shared=mode == "on")
                        value = measurement(trial["sharing"], 2 * GIB)
                        if mode == "off":
                            require(value["duplicates"] == value["saved_bytes"] == 0,
                                    "sharing detected in disabled group")
                        observed.append(value)
                    if mode == "on":
                        evidence.append(summarize(lang.capitalize() + " worktrees", side, observed))
                cost[mode][lang][side] = worktree_side(trials, side, workload["summary"][side], builds["edits"])
    return evidence, cost


def dependency_probe(run, lang):
    samples = run["samples"]
    require([s["phase"] for s in samples] == list(PHASES), "incomplete two-checkout sequence")
    for s in samples:
        phase = s["phase"]
        checkout = "b" if phase in ("switch", "edit_b", "warm_b", "final_b") else "a"
        expected = phase != "cold" and (lang == "go" or phase != "switch")
        require(s["verified"] is True and s["checkout"] == checkout and s["dependency_fresh"] is expected and
                s["main_fresh"] is (phase not in ("cold", "edit_a", "switch", "edit_b")),
                "unexpected compiler cache result")
    reuse = run["reuse"]
    require(reuse["verified"] is True and reuse["source_detached"] is True and reuse["dependency_files"] == 3 and
            reuse["identity_checks"] == len(samples) + 2 and
            type(reuse["dependency_bytes"]) is int and reuse["dependency_bytes"] > 0 and
            reuse["shared_build_cache"] is (lang == "go") and reuse["isolated_outputs"] is (lang == "rust") and
            reuse["compiled_archives"] == (1 if lang == "go" else 2), "incomplete dependency reuse checks")
    checkpoints = run["checkpoints"]
    require([p["stage"] for p in checkpoints] == ["fetched", "first", "second", "final"],
            "missing dependency cache checkpoint")
    roots = {"build", "modules"} if lang == "go" else {
        "home", "target_a", "target_b", "intermediates_a", "intermediates_b"}
    for point in checkpoints:
        caches = point["caches"]
        require(set(caches) == roots and all(type(v[k]) is int and v[k] >= 0 for v in caches.values()
                for k in ("stat_allocated_bytes", "logical_bytes", "files")) and
                all(point[k] == sum(v[k] for v in point["caches"].values()) and point[k] > 0
                    for k in ("stat_allocated_bytes", "logical_bytes")), "invalid cache allocation")
        if point["stage"] == "final":
            require(all(v["files"] and v["logical_bytes"] for v in caches.values()), "empty cache at final check")
        if run["config"]:
            require(point["metrics"]["errors"] == 0 and point["physical_bytes"] > 0,
                    "language cache storage error")
    return dict(files=reuse["dependency_files"], dependency_bytes=reuse["dependency_bytes"],
                archives=reuse["compiled_archives"], calls=len(samples), identity_checks=reuse["identity_checks"],
                hits=sum(s["dependency_fresh"] for s in samples),
                switch=next(s["dependency_fresh"] for s in samples if s["phase"] == "switch"))


def language_evidence(language_runs, archives):
    require(set(language_runs) == set(ENGINES), "missing language profile")
    reference = language_runs["blood"]
    stages = {"first": "first checkout", "second": "second checkout", "final": "final remount"}
    rows, proof = [], []
    for e in ENGINES:
        run = language_runs[e]
        require(run["schema"] == 1 and run["verified"] is True and run["engine"] == e and
                run["engine_build"] == archives[e] and run["routes"] == ROUTES and
                run["jobs"] == reference["jobs"] > 0 and run["versions"] == reference["versions"] and
                all(run["versions"][tool] for tool in ("rustc", "cargo", "go")) and
                set(run["languages"]) == set(LANGUAGES), "inconsistent language checks")
        for lang in LANGUAGES:
            trial = run["languages"][lang]
            native, mounted = trial["native"], trial["mounted"]
            cfg = mounted["config"]
            settings(cfg, e, archives, lang)
            stats = dependency_probe(mounted, lang)
            require(native["config"] is None and not native["verifications"] and
                    dependency_probe(native, lang) == stats, "cache behavior differs from native")
            proof.append(dict(language=lang, engine=e, **stats,
                              native_bytes=native["checkpoints"][-1]["stat_allocated_bytes"],
                              physical_bytes=mounted["checkpoints"][-1]["physical_bytes"]))
            checks = mounted["verifications"]
            require([v["stage"] for v in checks] == list(stages), "missing language verification")
            for v in checks:
                require(v["physical_bytes"] > 0 and not v["initial_metrics"]["errors"],
                        "invalid verified language image")
                value = measurement(v["sharing"], cfg["capacity_bytes"])
                label = lang.capitalize() + " caches · " + stages[v["stage"]]
                rows.append(summarize(label, e, [value]))
    require(all(len({p["dependency_bytes"] for p in proof if p["language"] == lang}) == 1
                for lang in LANGUAGES), "different dependency content sizes")
    return rows, proof


def copy_run(run, writer, reader, copies, archives):
    cfg = run["config"]
    settings(cfg, writer, archives, "builds")
    require(run["verified"] is True and run["copies_requested"] == len(run["copies"]) == copies and
            run["churn_requested"] is (copies == 3) and
            run["reader"] == dict(cfg, engine=reader, engine_build=archives[reader]),
            "unverified copies or different reader")
    source = run["source"]
    require(source["logical_bytes"] > 0 and source["files"] > 0, "empty build tree")
    for i, item in enumerate(run["copies"], 1):
        point = item["checkpoint"]
        require(i == item["number"] == point["live_copies"] and not point["metrics"]["errors"]
                and all(point[k] == i * source[k] for k in ("files", "logical_bytes")), "incomplete copy")
    final = copies - int(run["churn_requested"])
    require(run["final"]["live_copies"] == final and
            all(run["remount_readback"][k] == copies * source[k] and run["final"][k] == final * source[k]
                for k in ("files", "logical_bytes")), "copy verification mismatch")
    first = measurement(run["first_verify"]["sharing"], cfg["capacity_bytes"])
    rows = [summarize(f"{copies} identical copies", writer, [first])]
    if run["churn_requested"]:
        churn = run["churn"]
        require(churn["after_replace"]["live_copies"] == 3 and churn["after_delete"]["live_copies"] ==
                churn["after_compact"]["live_copies"] == 2 and
                all(churn["remount_readback"][k] == run["final"][k] for k in ("files", "logical_bytes")),
                "missing copy replacement, deletion or compaction")
        last = measurement(run["final"]["sharing"], cfg["capacity_bytes"])
        rows.append(summarize("Two sets after compaction", writer, [last]))
    return rows


def collect(language_runs, projects, builds, corpus, scale, archives, unshared):
    """Only retain numeric results, known labels and verified engine identities."""
    try:
        require(set(archives) == set(corpus) == set(ENGINES) and len(set(archives.values())) == 2
                and all(archives.values()), "mismatched engine pair")
        compiler = project_runs(projects, archives)
        worktrees, cost = worktree_runs(builds, unshared, archives)
        languages, proof = language_evidence(language_runs, archives)
        copies = []
        require(all(corpus["blood"]["source"][k] == corpus["rust"]["source"][k]
                    for k in ("files", "logical_bytes")), "different repeated inputs")
        for e in ENGINES:
            copies.extend(copy_run(corpus[e], e, e, 3, archives))
        writer, reader = scale["config"]["engine"], scale["reader"]["engine"]
        require({writer, reader} == set(ENGINES), "missing handoff between engines")
        copies.extend(copy_run(scale, writer, reader, 32, archives))
        return dict(compiler=compiler + worktrees, cost=cost, languages=languages, copies=copies, proof=proof,
                    reader=reader, routes=ROUTES.copy())
    except (KeyError, TypeError, IndexError) as error:
        raise ValueError("incomplete sharing evidence") from error


def number(x):
    return f"{x:,.1f}" if x % 1 else f"{x:,.0f}"


def pct(x):
    return "<0.01%" if 0 < x < 0.005 else f"{x:.2f}%"


def sharing_table(rows):
    lines = [
        "| Workload | Writer | Measured | Mapped blocks | Objects | Repeat references | Saved bytes | Saved % |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    order = {name: i for i, name in enumerate(dict.fromkeys(r["name"] for r in rows))}
    for row in sorted(rows, key=lambda r: order[r["name"]]):
        lines.append(f'| {row["name"]} | {row["engine"].capitalize()} | {row["trials"]}/{row["total"]} '
                     f'| {number(row["slots"])} | {number(row["objects"])} | {number(row["duplicates"])} '
                     f'| {number(row["saved_bytes"])} | {pct(row["saved_pct"])} |')
    return [*lines, ""]


def cost_tables(cost):
    def change(on, off):
        return "0.0%" if on == off else f"{100 * (on / off - 1):+.1f}%"

    def elapsed(ms):
        return f"{ms / 1000:.3f} s" if ms >= 1000 else f"{ms:.2f} ms"

    lines = [
        "### How much does block sharing cost on worktrees?", "",
        "Both groups used LZBITMAP and 64 KiB blocks. The off group stored a separate encoded payload "
        "for every mapped block. Each group ran all six orders of native APFS, Blood and Rust on fresh "
        "outputs. The groups ran separately, so background activity can affect the comparison. The native "
        "rows show each group’s control. APFS settings stayed the same.", "",
        'Each pair shows **off → on**. Clean and second-worktree times are medians of six builds. Edit times '
        f'include the source save and use all {cost["rounds"] * cost["edits"]} edits per configuration. '
        "Change compares on with off. Edit vs APFS compares each median with the native time from its own "
        "group. Use that column to check the 5% budget.", "",
        "| Worktrees | Storage | Clean build | Edit | Edit change | Edit vs APFS | Second worktree |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    space = [
        "| Worktrees | Storage | Host off | Host on | Change | Helper CPU | Helper peak RSS |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for lang in ("rust", "go"):
        groups = [cost[mode][lang] for mode in ("off", "on")]
        for side in SIDES:
            off, on = pair = [group[side] for group in groups]
            label = "Native APFS" if side == "native" else side.capitalize()
            prefix = f"| {lang.capitalize()} | {label} |"
            clean, edit, second = [" → ".join(elapsed(r["times"][k]) for r in pair)
                                   for k in ("cold", "edit", "switch_new")]
            delta = change(on["times"]["edit"], off["times"]["edit"])
            relative = "—" if side == "native" else " → ".join(
                change(group[side]["times"]["edit"], group["native"]["times"]["edit"]) for group in groups)
            lines.append(f"{prefix} {clean} | {edit} | {delta} | {relative} | {second} |")
            cpu = rss = "—"
            if side != "native":
                cpu = " → ".join(elapsed(r["cpu_ms"]) for r in pair)
                rss = " → ".join(f'{r["peak_rss_bytes"] / 2**20:.1f} MiB' for r in pair)
            host = " | ".join(f'{r["host_bytes"] / 1e6:.2f} MB' for r in pair)
            space.append(f'{prefix} {host} | {change(on["host_bytes"], off["host_bytes"])} | {cpu} | {rss} |')
    return [*lines, "", *space, "",
            "Host space covers both checkouts at the last checkpoint, including storage metadata for the "
            "mounted volumes. A negative change means the on group used less space. Helper CPU covers the full "
            "workload between checkpoints. Peak RSS is the helper’s peak through the last checkpoint. "
            "Both are medians across the six trials. Native APFS uses no helper.", ""]


def markdown(data):
    report = data["sharing"]
    lines = [
        "## What did automatic block sharing save?", "",
        "After eject, SmartDisk verified each image and counted the encoded payloads referenced by its "
        "64 KiB blocks. Two positions with identical content can point to one stored object. Repeat "
        "references equal mapped blocks minus stored objects. Saved bytes count each encoded payload "
        "once per reference, then subtract the bytes stored once per object. The percentage uses the "
        "per-reference total as its denominator.", "",
        "These are additional savings within the compressed payload. They already contribute to the host "
        "results above. Holes have no mapped blocks. The calculation excludes SQLite overhead and any "
        "duplication the compiler or APFS already avoided. Blocks can contain APFS metadata.", "",
        "The worktree trials used a common Go build cache and separate Cargo output directories. "
        "Measured shows verified images with counters out of all trials for the writer. Each column is "
        "the median of per-image values. Differences and percentages are calculated before taking medians, "
        "so displayed columns may not add up. A missing counter never becomes a zero.", "",
        *sharing_table(report["compiler"]),
        *cost_tables(report["cost"]),
        "### Did both checkouts use the same dependency?", "",
        "Each [language test](../bench/builds/languages.py) used a generated dependency. The test removed "
        "access to its local origin after one fetch, verified the cached files by inode and digest, and "
        "ran the resulting executables. The native control and mounted test had to show the same cache hits "
        "across ten builds. The mounted cache survived two remounts.", "",
        "Go shared the module and build caches. Checkout B could reuse the compiled dependency. Rust shared "
        "a Git checkout under Cargo home and used separate output directories, so B compiled its own library. "
        "A compiler hit avoids compiling the dependency. Linking can still occur.", "",
        "| Fixture | Engine | Checked files | Identity checks | Dependency hits | First B build | Archives |",
        "| --- | --- | ---: | ---: | ---: | --- | ---: |",
    ]
    for p in sorted(report["proof"], key=lambda r: r["language"]):
        result = "Reused" if p["switch"] else "Compiled"
        lines.append(f'| {p["language"].capitalize()} | {p["engine"].capitalize()} | {p["files"]} '
                     f'| {p["identity_checks"]} | {p["hits"]}/{p["calls"]} | {result} | {p["archives"]} |')
    lines += [
        "",
        "Each pair used one native and one mounted run. Final checkpoint sizes count the configured "
        "caches, including the Rust executables. Go executables stayed outside the cache.", "",
        "| Fixture | Engine | Checked dependency bytes | Native allocation (B) | Mounted store (B) |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    for p in sorted(report["proof"], key=lambda r: r["language"]):
        lines.append(f'| {p["language"].capitalize()} | {p["engine"].capitalize()} | {p["dependency_bytes"]:,} '
                     f'| {p["native_bytes"]:,} | {p["physical_bytes"]:,} |')
    routes = report["routes"]
    lines += [
        "",
        f'Each engine also accepted {routes["accepted"]} cache routing commands, including '
        f'{routes["overrides"]} folder overrides, and rejected {routes["rejected"]} invalid commands '
        "before launching their child programs. The following measurements come from one synthetic "
        "exercise per engine and language. Each stage shows the whole image at that point.", "",
        *sharing_table(report["languages"]),
        "### Repeated copies of the same build files", "",
        "Each copy wrote the same files again by byte stream. The three-copy test then replaced selected "
        "files, deleted one set and compacted the store. The final snapshot includes two live sets. "
        f'{report["reader"].capitalize()} verified and reopened the 32-copy image written by the other engine. '
        "Repeated data favors sharing. These results are unsuitable for projecting independent worktrees.", "",
        *sharing_table(report["copies"]),
    ]
    return lines
