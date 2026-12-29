"""Validate cache reuse and compare Go command, helper and host costs."""
import re
from statistics import median

from apfs_cost import host
from tuning import duration, integer, require

SIDES = ("native", "rust", "blood")
MIB = 2**20
DEFAULT = dict(codec="lzbitmap", block_bytes=65536, shared_blocks=True)
CODECS = {"lzbitmap": "LZBitmap", "lz4": "LZ4", "lzfse": "LZFSE", "lzmesh": "LZMesh",
          "lzraven": "LZRaven", "raw": "Raw"}


def case(row, archives, policy):
    side = row["side"]
    before, after = row["before"], row["after"]
    require(row["verified"] is True and side in SIDES
            and re.fullmatch(r"go[0-9]+\.[0-9]+(?:\.[0-9]+)?", row["version"]),
            "invalid Go cache trial")
    require(before["files"] > 100 and re.fullmatch(r"[0-9a-f]{64}", before["sha256"])
            and all(before[k] == after[k] for k in ("sha256", "files", "logical_bytes"))
            and host(before) > 0 and host(after) > 0, "Go cache changed on reopen")
    require(len(row["warm"]) == 3, "expected three warm builds")
    for i, build in enumerate([row["cold"], *row["warm"], row["reopened"]]):
        require(all(duration(build[k]) for k in ("wall_ms", "user_ms", "system_ms"))
                and build["wall_ms"] > 0 and integer(build["compiles"])
                and (build["compiles"] == 0 if i else build["compiles"] > 100), "unexpected Go build activity")

    result = dict(cold=row["cold"]["wall_ms"], warm=median(x["wall_ms"] for x in row["warm"]),
                  reopened=row["reopened"]["wall_ms"], files=before["files"], logical=before["logical_bytes"],
                  command_cpu=row["cold"]["user_ms"] + row["cold"]["system_ms"])
    config = row["config"]
    if side == "native":
        require(all(row[k] is None for k in ("config", "initial", "filled", "retained"))
                and row["verifications"] == [], "unexpected native Go volume")
        result["host"] = host(before)
    else:
        require(config == dict(id="go", engine=side, engine_build=archives[side], **policy, capacity_bytes=2**31)
                and config["shared_blocks"] is policy["shared_blocks"], "Go volume mismatch")
        require([v["stage"] for v in row["verifications"]] == ["build", "reuse"]
                and all(integer(v["physical_bytes"], 1) and v["verify_ms"] > 0 for v in row["verifications"]),
                "incomplete Go remount")
        for index, verification in enumerate(row["verifications"]):
            stats = verification["sharing"]
            slots, objects, stored, unshared = (stats[k] for k in
                                               ("slots", "objects", "stored_bytes", "unshared_bytes"))
            block = policy["block_bytes"]
            repeated = slots - objects
            require(all(integer(n, 1) for n in (slots, objects, stored, unshared))
                    and objects <= slots <= config["capacity_bytes"] // block
                    and objects <= stored <= objects * block and repeated <= unshared - stored <= repeated * block
                    and (policy["shared_blocks"] or repeated == 0), "invalid Go block sharing")
            if index == 0:
                result.update(repeated_blocks=repeated, saved_payload=unshared - stored)
        counters = []
        for phase in ("initial", "filled", "retained"):
            point = row[phase]
            m = point["metrics"]
            require(m["errors"] == 0 and integer(point["physical_bytes"], 1)
                    and all(integer(v) for v in m.values()), "Go checkpoint failed")
            counters.append(m)
        first, filled, last = counters
        for name in ("peak_rss_bytes", "user_cpu_us", "system_cpu_us", "reads", "writes", "written_bytes"):
            require(first[name] <= filled[name] <= last[name], "inconsistent Go helper counters")
        require(filled["written_bytes"] > first["written_bytes"] and filled["peak_rss_bytes"] > 0,
                "Go compiler did not use the cache")
        result.update(host=row["retained"]["physical_bytes"], rss=filled["peak_rss_bytes"],
                      helper_cpu=sum(filled[k] - first[k] for k in ("user_cpu_us", "system_cpu_us")) / 1000)
    return result


def collect(record, archives):
    trials = record["trials"]
    policy = record.get("policy", DEFAULT)
    require(type(policy) is dict and policy.keys() == DEFAULT.keys() and policy["codec"] in CODECS
            and integer(policy["block_bytes"]) and policy["block_bytes"] in [1024 * n for n in (4, 8, 16, 32, 64, 128)]
            and type(policy["shared_blocks"]) is bool, "invalid Go storage settings")
    require(record["schema"] == 1 and record["verified"] is True
            and record["packages"] == ["std", "cmd/go", "cmd/gofmt", "cmd/compile", "cmd/link"]
            and integer(record["jobs"], 1) and record["jobs"] <= 4
            and len(trials) in (3, 6), "unexpected Go cache workload")
    orders = [tuple(item["side"] for item in group) for group in trials]
    require(all(len(order) == 3 and set(order) == set(SIDES) for order in orders)
            and len(set(orders)) == len(trials)
            and all(sum(order[i] == side for order in orders) * 3 == len(trials)
                    for side in SIDES for i in range(3)), "unbalanced Go cache trials")
    require(len({item["version"] for group in trials for item in group}) == 1, "mixed Go toolchains")
    rounds = [{item["side"]: case(item, archives, policy) for item in group} for group in trials]
    results = {}
    for side in SIDES:
        rows = [group[side] for group in rounds]
        summary = {key: median(item[key] for item in rows) for key in rows[0]}
        summary["ratio"] = results["native"]["host"] / summary["host"] if side != "native" else 1
        for phase in ("cold", "warm", "reopened"):
            relative = [group[side][phase] / group["native"][phase] for group in rounds]
            summary[phase + "_pct"] = 100 * (median(relative) - 1)
            summary[phase + "_within"] = sum(v <= 1.05 for v in relative)
        results[side] = summary
    label = (f'{CODECS[policy["codec"]]} {policy["block_bytes"] // 1024} KiB · '
             f'sharing {"on" if policy["shared_blocks"] else "off"}')
    return dict(jobs=record["jobs"], rounds=len(trials), version=trials[0][0]["version"], cases=results,
                label=label, policy=policy)


def profiles(records, host, archives):
    records = [records] if isinstance(records, dict) else records
    require(isinstance(records, list) and records
            and all(r["os"] == host["macos"] and r["machine"] == host["machine"] for r in records),
            "Go toolchain trials from a different OS or architecture")
    runs = [collect(r, archives) for r in records]
    require(runs[0]["policy"] == DEFAULT and len({r["label"] for r in runs}) == len(runs)
            and len({(r["version"], r["jobs"]) for r in runs}) == 1, "incompatible Go storage comparisons")
    return dict(runs[0], alternatives=runs[1:])


def markdown(data):
    yield "### Go standard library and tools\n"
    yield (f'The [Go toolchain test](../bench/real/GO.md) built the standard library, Go driver, formatter, '
           f'compiler and linker from the installed {data["version"]} sources. Each of {data["rounds"]} rounds '
           f'rotated the order of all three configurations with {data["jobs"]} jobs and empty private caches. '
           'Cache hits required zero package compilations, including after reopening. All cache files matched '
           'and the formatter ran with the expected output. The compressed commands use the Go extension, '
           f'{data["label"]}. The native control uses Go directly.\n')
    yield "| Cache | First build | vs native | Warm | vs native | Reopened | vs native | Files | Host MB | Gain |"
    yield "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
    names = {"native": "Native APFS", "rust": "Rust", "blood": "Blood"}
    for side in SIDES:
        c = data["cases"][side]
        pair = " | ".join(f'{c[p]/1000:.3f} s | {c[p+"_pct"]:+.1f}%' for p in ("cold", "warm", "reopened"))
        yield f'| {names[side]} | {pair} | {c["files"]:,.0f} | {c["host"]/1e6:.2f} | {c["ratio"]:.2f}× |'
    yield ""
    yield "| Cache | Command CPU | Helper CPU | Helper peak RSS | Cold within 5% | Warm within 5% | Reopened within 5% |"
    yield "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"
    for side in SIDES:
        c = data["cases"][side]
        cpu = f'{c["helper_cpu"]/1000:.2f} s' if side != "native" else "—"
        ram = f'{c["rss"]/MIB:.1f} MiB' if side != "native" else "—"
        counts = " | ".join(f'{c[p+"_within"]}/{data["rounds"]}' for p in ("cold", "warm", "reopened"))
        yield f'| {names[side]} | {c["command_cpu"]/1000:.2f} s | {cpu} | {ram} | {counts} |'
    yield ""
    yield ("CPU covers the first build. The helper also covers the following checkpoint. Times are medians. "
           "Warm uses the median of three hits per round. Percentages compare matched rounds. The reopened hit "
           "follows a full hash pass on each side. The test leaves host caches warm. Its space measurement "
           "includes the entire backing store before eject. Existing personal build caches stay untouched.\n")
    if data.get("alternatives"):
        yield "#### How codec choice affects a Go cache\n"
        yield ("Each setting has its own matched APFS control. Sharing counts repeat references at the first "
               "offline verification. Saved payload excludes index costs and already contributes to the "
               "reported host allocation. Independent builds can produce different files and block alignment.\n")
        yield "| Storage | Engine | Rounds | First build vs native | Hit vs native | Reopened vs native | Host MB | Gain | Reused blocks | Saved payload MB |"
        yield "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
        for profile in [data, *data["alternatives"]]:
            for side in SIDES[1:]:
                c = profile["cases"][side]
                yield (f'| {profile["label"]} | {names[side]} | {profile["rounds"]} | {c["cold_pct"]:+.1f}% '
                       f'| {c["warm_pct"]:+.1f}% | {c["reopened_pct"]:+.1f}% | {c["host"]/1e6:.2f} '
                       f'| {c["ratio"]:.2f}× | {c["repeated_blocks"]:,.0f} | {c["saved_payload"]/1e6:.3f} |')
        yield ""
