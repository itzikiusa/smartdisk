"""Storage and time for generated media and small, changing data sets."""
from itertools import permutations
from math import isclose
import re
from statistics import median

from measured import ENGINES, LABEL, MIB, SIDES, integer, percent, policy, ratio, read, require, seconds, table
from paired_builds import check_metrics


MEDIA = dict(h264="H.264 video", png="PNG images", jpeg="JPEG images",
             deflated_assets="ZIP game assets", rgb="Raw RGB frames")
TASKS = dict(development="Source files", logs="Rotating logs", wal="SQLite WAL", delete="SQLite rollback")
SQL = ("initialize", "insert_commit", "update_commit", "close", "reopen", "random_read")
PHASES = dict(development=("create", "metadata", "random_read", "atomic_save", "patch"),
              logs=("append_fsync", "rotate", "tail_read"), wal=(*SQL, "checkpoint"), delete=SQL)
BATCHES = dict(development=(("atomic_save", "103 atomic saves"), ("patch", "103 small edits")),
               logs=(("append_fsync", "60 log flushes"), ("rotate", "Four rotations")),
               wal=(("insert_commit", "WAL inserts"), ("checkpoint", "WAL truncation")),
               delete=(("insert_commit", "Rollback journal inserts"),))
CAPACITY = 2 << 30


def mb(value):
    return f"{value / 1e6:.2f}"


def check_capture(raw, archives, workloads):
    require(set(archives) == set(ENGINES) and len(set(archives.values())) == 2
            and all(re.fullmatch("[a-f0-9]{64}", v) for v in archives.values()), "invalid engine identities")
    require(integer(raw["schema"]) and raw["schema"] == 1 and raw["verified"] is True
            and integer(raw["seed"]) and raw["seed"] == 1729 and set(raw["workloads"]) == set(workloads)
            and "error" not in raw, "incomplete workload comparison")


def stream(row, logical):
    require(seconds(row["seconds"]) and seconds(row["mib_per_s"])
            and isclose(row["mib_per_s"], logical / MIB / row["seconds"]), "invalid media transfer rate")
    return f'{row["seconds"] * 1000:.2f}'


def check_media_store(trial, native):
    logical, allocated = native["logical_bytes"], native["allocated_bytes"]
    require(trial["verified"] is True and integer(trial["empty_physical_bytes"], 1),
            "unverified media volume")
    for key in ("checkpoint", "offline_verify", "final_verify"):
        point = trial[key]
        host = point["physical_bytes"]
        require(integer(host, 1) and type(point["saved_bytes"]) is int
                and point["saved_bytes"] == allocated - host
                and isclose(point["saved_percent"], 100 * (1 - host / allocated))
                and isclose(point["logical_per_physical_byte"], logical / host)
                and isclose(point["native_per_physical_byte"], allocated / host),
                "invalid media allocation or savings")
        if key == "checkpoint":
            require(integer(point["used_bytes"], 1) and point["used_bytes"] <= CAPACITY,
                    "invalid mounted media size")
            check_metrics(point["metrics"])
        elif point.get("metrics") is not None:
            require(point["metrics"]["errors"] == 0, "offline media error")
    for key in ("readback", "remount_readback"):
        row = trial[key]
        require(integer(row["allocated_bytes"], 1) and integer(row["files"], 1)
                and row["files"] == native["files"] and integer(row["logical_bytes"], 1)
                and row["logical_bytes"] == logical, "incomplete media readback")
        stream(row, logical)


def media(root, archives):
    raw = read(root, "media")
    check_capture(raw, archives, MEDIA)
    cfg = raw["geometry"]
    require(raw["synthetic"] is True and raw["quick"] is False and raw["engine_builds"] == archives
            and cfg["id"] == "development" and cfg["shared_blocks"] is False
            and integer(cfg["capacity_bytes"]) and cfg["capacity_bytes"] == CAPACITY
            and raw["video_encoder"] in ("libx264", "h264_videotoolbox"), "incorrect media fixture")
    setting = policy(cfg)
    space, timing = [], []
    for index, (kind, label) in enumerate(MEDIA.items()):
        sample = raw["workloads"][kind]
        native = sample["native"]
        logical, allocated = native["logical_bytes"], native["allocated_bytes"]
        order = ("rust", "blood") if index % 2 else ("blood", "rust")
        require(tuple(sample["order"]) == order and integer(logical) and 10 * MIB <= logical <= 50 * MIB
                and integer(allocated, 1) and integer(native["files"], 1)
                and re.fullmatch("[a-f0-9]{64}", native["manifest_sha256"]), "invalid full media sample")
        stream(native, logical)
        copy = [label, stream(native["stream"], logical)]
        recheck = []
        for side in ENGINES:
            trial = sample[side]
            check_media_store(trial, native)
            host = trial["checkpoint"]["physical_bytes"]
            space.append([label, LABEL[side], mb(allocated), mb(host), ratio(allocated / host),
                          percent(100 * (1 - host / allocated)), mb(trial["final_verify"]["physical_bytes"])])
            copy.append(stream(trial["stream"], logical))
            recheck.append(stream(trial["remount_readback"], logical))
        timing.append(copy + recheck)
    return [
        table("Synthetic media · how much space did each copy use?",
              ["Sample", "Engine", "APFS MB", "Store MB", "Gain", "Saved", "Ejected MB"], space,
              f"One fresh volume per sample and engine. {setting}. Gain divides native file allocation by the "
              "whole store at checkpoint. Negative savings mean extra space. The final ejected store still "
              "contains the files. Small samples magnify fixed overhead. Noisy encoded patterns and the simpler "
              "raw frames can differ from personal photos, films and installed games."),
        table("Synthetic media · copy and verification time",
              ["Sample", "APFS copy ms", "Rust copy ms", "Blood copy ms", "Rust recheck ms", "Blood recheck ms"],
              timing, "One timed copy per setup. Each copy includes reading the same generated files and hashing "
              "their bytes. Timing excludes encoding, mounting and the later checkpoint. Recheck reads and verifies "
              "every file after a clean eject and remount. Caches can affect these times. Playback and game "
              "performance were outside this test.")
    ]


def check_task(name, trial):
    times = trial["timings_ms"]
    require(trial["verified"] is True and "error" not in trial and integer(trial["files"], 1)
            and integer(trial["logical_bytes"], 1) and integer(trial["file_blocks_bytes"], 1)
            and set(times) == {"total", *PHASES[name]} and all(seconds(t) for t in times.values())
            and isclose(times["total"], sum(times[k] for k in PHASES[name])), "incomplete timed workload")
    checks = trial["checks"]
    if name == "development":
        require(trial["files"] == 1024 and checks == dict(source_files=1024, atomic_saves=103,
                patches=103, random_reads=2048), "incomplete source edits")
    elif name == "logs":
        require(trial["files"] == 5 and checks == dict(rotations=4, lines=30720, flushes=60),
                "incomplete log rotation")
    else:
        wal = checks["wal_before_checkpoint_bytes"]
        require(checks["journal_mode"] == name and checks["rows"] == 8192 and checks["updates"] == 1024
                and checks["insert_transactions"] == 32 and checks["random_reads"] == 1024
                and checks["integrity"] == "ok" and checks["isolated_reader"] is True
                and checks["blocked_second_writer"] is True and integer(wal) and (wal > 0) == (name == "wal"),
                "incomplete database checks")


def check_store(trial, archive):
    points = trial["checkpoints"]
    require(trial["engine_build"] == archive and trial["shared_blocks"] is False and len(points) == 2
            and all(seconds(trial[k + "_ms"]) for k in ("create", "mount", "eject", "verify")),
            "incorrect storage setup or verification")
    for point in points:
        check_metrics(point["metrics"])
        require(integer(point["physical_bytes"], 1) and integer(point["used_bytes"], 1)
                and point["used_bytes"] <= CAPACITY and seconds(point["checkpoint_ms"]), "invalid checkpoint")
    before, after = points
    require(trial["before_bytes"] == before["physical_bytes"] and trial["after_bytes"] == after["physical_bytes"]
            and trial["backend_delta_bytes"] == trial["after_bytes"] - trial["before_bytes"],
            "inconsistent backend allocation")
    metrics = trial["metrics"]
    check_metrics(metrics)
    for key in ("user_cpu_us", "system_cpu_us", "written_bytes"):
        require(metrics[key] == after["metrics"][key] - before["metrics"][key], "inconsistent helper counters")
    require(metrics["peak_rss_bytes"] == after["metrics"]["peak_rss_bytes"]
            and metrics["written_bytes"] > 0 and metrics["cpu_ms"] ==
            (metrics["user_cpu_us"] + metrics["system_cpu_us"]) / 1000, "invalid helper usage")
    return policy(trial)


def task_data(name, workload, archives):
    rows, summary = workload["samples"], workload["summary"]
    require(len(rows) == 6 and set(summary) == set(SIDES)
            and {tuple(row["order"]) for row in rows} == set(permutations(SIDES)), "unbalanced trial order")
    settings = set()
    for row in rows:
        for side in SIDES:
            trial = row[side]
            check_task(name, trial)
            if side != "native":
                settings.add(check_store(trial, archives[side]))
            else:
                require(not any(k in trial for k in ("engine_build", "metrics", "checkpoints", "after_bytes")),
                        "unexpected native volume")
        require(len({row[s]["logical_bytes"] for s in SIDES}) == 1, "different logical workload")
    require(len(settings) == 1, "different storage settings")
    for side in SIDES:
        trials = [row[side] for row in rows]
        s = summary[side]
        require(s["logical_bytes"] == median(t["logical_bytes"] for t in trials)
                and s["allocated_bytes"] == median(t["file_blocks_bytes"] for t in trials),
                "incorrect workload sizes")
        native = summary["native"]
        if side != "native":
            require(s["physical_bytes"] == median(t["after_bytes"] for t in trials)
                    and s["used_bytes"] == median(t["checkpoints"][-1]["used_bytes"] for t in trials)
                    and isclose(s["apfs_ratio"], native["allocated_bytes"] / s["physical_bytes"])
                    and s["helper"]["errors"] == 0, "incorrect host summary")
        for phase in (*PHASES[name], "total"):
            ms = median(t["timings_ms"][phase] for t in trials)
            require(seconds(s["timings_ms"][phase]) and isclose(s["timings_ms"][phase], ms),
                    "incorrect timing summary")
            if side != "native":
                delta = median(100 * (r[side]["timings_ms"][phase] / r["native"]["timings_ms"][phase] - 1)
                               for r in rows)
                require(isclose(s["paired_overhead_pct"][phase], delta), "incorrect paired comparison")
    return rows, summary, settings.pop()


def churn(root, archives):
    raw = read(root, "release-data")
    check_capture(raw, archives, TASKS)
    require(raw["rounds"] == 6 and raw["edits"] == 8, "different workload plan")
    space, timing, operations = [], [], []
    policies = {}
    for name, label in TASKS.items():
        rows, summary, setting = task_data(name, raw["workloads"][name], archives)
        policies[name] = setting
        native = summary["native"]
        if name == "wal":
            wal = ", ".join(LABEL[s] + " " + mb(median(r[s]["checks"]["wal_before_checkpoint_bytes"]
                                                        for r in rows)) + " MB" for s in SIDES)
        for side in ENGINES:
            data = summary[side]
            host = data["physical_bytes"]
            empty = median(r[side]["before_bytes"] for r in rows)
            gain = native["allocated_bytes"] / host
            space.append([label, LABEL[side], mb(native["logical_bytes"]), mb(native["allocated_bytes"]),
                          mb(empty), mb(host), ratio(gain), mb(native["allocated_bytes"] - host)])
            within = sum(r[side]["timings_ms"]["total"] <= 1.05 * r["native"]["timings_ms"]["total"] for r in rows)
            setup = median(r[side]["create_ms"] + r[side]["mount_ms"] for r in rows)
            close = median(r[side]["eject_ms"] + r[side]["verify_ms"] for r in rows)
            timing.append([label, LABEL[side], f'{native["timings_ms"]["total"]:.2f}',
                           f'{data["timings_ms"]["total"]:.2f}', percent(data["paired_overhead_pct"]["total"]),
                           f"{within}/6", f"{setup:.1f}", f"{close:.1f}"])
        for phase, title in BATCHES[name]:
            cells = [title, f'{native["timings_ms"][phase]:.3f}']
            for side in ENGINES:
                cells.extend([f'{summary[side]["timings_ms"][phase]:.3f}',
                              percent(summary[side]["paired_overhead_pct"][phase])])
            operations.append(cells)
    require(len({policies[k] for k in ("logs", "wal", "delete")}) == 1, "different database settings")
    return [
        table("Synthetic files and databases · space after changes",
              ["Workload", "Engine", "File MB", "APFS MB", "Empty MB", "Host MB", "Gain", "Saved MB"], space,
              f'Six fresh trials per setup. Source files used {policies["development"]}. Logs and SQLite used '
              f'{policies["wal"]}. File size is logical length. Gain divides median APFS file allocation by the '
              'median whole store after changes. Empty space cost stays included. Negative savings mean extra '
              'space. Samples ended before cleanup, so the test cannot show how much space deletion returns.'),
        table("Synthetic files and databases · time for the whole workload",
              ["Workload", "Engine", "APFS ms", "Mounted ms", "Change", "Within 5%", "Setup ms", "Finish ms"],
              timing, "Medians from six rounds covering all run orders. Changes are median differences in "
              "percent against the APFS trial in the same round. Within 5% counts faster runs too. Workload time "
              "sums the timed operations. Setup covers creation and mounting. Finish covers eject and offline "
              "verification. Setup, finish, extra checks and volume checkpoints are outside the work timer."),
        table("Selected operations · time for each batch",
              ["Operation", "APFS ms", "Rust ms", "Rust change", "Blood ms", "Blood change"], operations,
              "Synthetic samples used 1,024 source files, 30,720 log lines or 8,192 rows in 32 insert transactions. "
              "Rotations kept all five log files. SQLite DELETE selects rollback journaling. It does not delete "
              f"database rows. Median write-ahead log lengths before truncation were {wal}. File length alone "
              "cannot establish how much host storage was freed. Timings and matched changes use six rounds.")
    ]
