"""Synthetic evidence for live reads. No files, compilers or mounts needed."""
from copy import deepcopy
import json
import unittest

import live_read as live
import read_tuning


ARCHIVES = dict(blood="b" * 64, rust="c" * 64)
DIGEST = "d" * 64


def trial(engine="native", codec=None):
    native = engine == "native"
    baseline = live.MIB if native else live.MIB // 2

    def point(index=0):
        p = dict(physical_bytes=baseline)
        if not native:
            helper = dict.fromkeys(live.COUNTERS.split(), 0)
            helper.update(user_cpu_us=100 if index else 0, system_cpu_us=50 if index else 0,
                          peak_rss_bytes=10000 + index, peak_rss_growth_bytes=index)
            p.update(used_bytes=live.MIB, checkpoint_ms=0.5, helper=helper)
        return p

    row = dict(schema=1, verified=True, engine=engine, macos="26.1", architecture="arm64",
               first_access="after_reopen" if native else "after_remount", logical_bytes=live.MIB,
               reader_bytes=32768, payload_sha256=DIGEST, sample_count=4096, region_bytes=16384,
               distinct_regions=64, prepared=point(), before_mapping=point(), samples={},
               max_open_physical_bytes=baseline, payload_bytes_per_peak_backing_byte=live.MIB / baseline)
    if not native:
        row["config"] = dict(id="builds", engine=engine, engine_build=ARCHIVES[engine], codec=codec,
                             capacity_bytes=live.CAPACITY, shared_blocks=True, block_bytes=live.CODECS[codec][1] * 1024)
        row.update(dict.fromkeys(live.OFFLINE.split(), baseline))
    for i, name in enumerate(live.STAGES, 1):
        ns = 1_000_000 if native else 2_000_000
        read = dict(wall_ns=ns, user_cpu_us=400, system_cpu_us=100, peak_rss_bytes=1000 * i)
        if name in live.RANDOM:
            read.update(p50_ns=40, p95_ns=2050)
        if name in live.SCANS:
            read["mib_per_s"] = 1e9 / ns
        row["samples"][name] = dict(point(i), reader=read, growth_bytes=0)
    return row


def evidence():
    return [trial()] + [trial(e, c) for c in live.CODECS for e in live.ENGINES]


class LiveReadReportTests(unittest.TestCase):
    def test_independent_scan_is_matched_and_excluded_from_mixed_work(self):
        rows = evidence()
        for run in rows:
            run["independent"] = {k: deepcopy(run[k]) for k in ("before_mapping", "max_open_physical_bytes",
                                                                  "payload_bytes_per_peak_backing_byte")}
            run["independent"]["samples"] = {k: deepcopy(run["samples"][k]) for k in live.SCAN_STAGES}
        report = live.collect(rows, ARCHIVES)
        self.assertTrue(report["independent_scan"])
        blood = report["rows"][1]
        self.assertEqual(blood["total"]["reader_cpu_ms"], 3)
        self.assertEqual(blood["independent"]["vs_native_pct"], 100)
        self.assertIn("First scan on a separate remount", "\n".join(live.markdown(dict(live_read=report))))
        for change in (lambda row: row.pop("independent"),
                       lambda row: row["independent"]["samples"].pop("closed"),
                       lambda row: row["independent"]["samples"]["full"]["reader"].update(mib_per_s=27),
                       lambda row: row["independent"].update(max_open_physical_bytes=27)):
            broken = deepcopy(rows)
            change(broken[1])
            with self.assertRaises(ValueError):
                live.collect(broken, ARCHIVES)

    def test_read_variants_use_the_same_executable_and_a_balanced_native_control(self):
        native = trial()
        rewrite = dict(logical_bytes=live.MIB, macos=native["macos"], architecture=native["architecture"],
                       artifact_sha256=DIGEST)
        cases = [dict(kib=0, ahead=0, lanes=0, runs=[native]),
                 dict(kib=512, ahead=1, lanes=4, runs=[trial("rust", "lzmesh")])]
        group = dict(codec="lzmesh", cases=cases)
        report = read_tuning.collect([group], ARCHIVES, rewrite)
        self.assertEqual(report[0]["cases"][1]["scattered_ms"], 2)
        self.assertIn("512 KiB · 1 ahead · 4 lanes", "\n".join(
            read_tuning.markdown(dict(read_tuning=report))))
        for bad in (dict(group, cases=cases + cases[1:]), dict(group, codec="lzbitmap"), dict(group, independent=True),
                    dict(group, cases=list(reversed(cases)))):
            with self.assertRaises(ValueError):
                read_tuning.collect([bad], ARCHIVES, rewrite)
        for update in (dict(kib=64), dict(ahead=-1), dict(lanes=3), dict(runs=[]),
                       dict(runs=[trial("blood", "lzmesh")]),
                       dict(runs=[dict(trial("rust", "lzmesh"), payload_sha256="a" * 64)])):
            with self.assertRaises(ValueError):
                read_tuning.collect([dict(group, cases=[cases[0], dict(cases[1], **update)])],
                                    ARCHIVES, rewrite)

    def test_valid_shuffled_trials_and_privacy(self):
        inputs = evidence()[::-1]
        original = deepcopy(inputs)
        report = live.collect(inputs, ARCHIVES)
        self.assertEqual(inputs, original)
        self.assertTrue(report["content_matched"])
        self.assertEqual(len(report["rows"]), 7)
        native, blood = report["rows"][:2]
        self.assertEqual(native["label"], "Native APFS")
        self.assertNotIn("helper_cpu_ms", native["total"])
        self.assertEqual(blood["native_per_peak"], 2)
        self.assertEqual(blood["full"]["vs_native_pct"], 100)
        self.assertEqual(blood["repeat"]["mib_per_s"], 500)
        self.assertEqual(blood["random"]["p95_ns"], 2050)
        self.assertEqual(blood["total"]["reader_cpu_ms"], 3)
        self.assertAlmostEqual(blood["total"]["helper_cpu_ms"], .9)
        self.assertEqual(blood["total"]["helper_growth_bytes"], 6)
        text = "\n".join(live.markdown(dict(live_read=report)))
        for forbidden in (DIGEST, *ARCHIVES.values()):
            self.assertNotIn(forbidden, json.dumps(report) + text)
        for required in ("Native APFS", "LZRaven", "2.00×", "p50 / p95", "remounted", "file-backed"):
            self.assertIn(required, text)

    def test_per_trial_peak_excludes_close_and_precedes_median(self):
        runs = evidence()
        for stage in ("mapped", "repeat"):
            row = trial("blood", "lzbitmap")
            for key, growth in ((stage, 4096), ("closed", 8192)):
                row["samples"][key].update(physical_bytes=live.MIB // 2 + growth, growth_bytes=growth)
            row["max_open_physical_bytes"] += 4096
            row["payload_bytes_per_peak_backing_byte"] = live.MIB / row["max_open_physical_bytes"]
            runs.append(row)
        result = live.collect(runs, ARCHIVES)["rows"][1]
        self.assertEqual(result["trials"], 3)
        self.assertEqual(result["space"]["growth"], 4096)
        self.assertEqual(result["space"]["mapped"], live.MIB // 2)
        self.assertEqual(result["space"]["peak"], live.MIB // 2 + 4096)
        self.assertEqual(result["space"]["closed"], live.MIB // 2 + 8192)

    def test_reject_missing_control_or_profile(self):
        for index in range(7):
            runs = evidence()
            runs.pop(index)
            with self.subTest(index=index), self.assertRaises(ValueError):
                live.collect(runs, ARCHIVES)

    def test_reject_unmatched_or_inconsistent_trials(self):
        mutations = [
            ("verified", False), ("payload_sha256", "e" * 64), ("reader_bytes", 32769),
            ("architecture", "x86_64"), ("sample_count", 4095), ("distinct_regions", 63),
            ("first_access", "after_reopen"), ("config.engine_build", ARCHIVES["rust"]),
            ("config.block_bytes", 131072), ("config.shared_blocks", False), ("config.id", "development"),
            ("final_offline_bytes", 0), ("before_mapping.helper.user_cpu_us", 1),
            ("before_mapping.checkpoint_ms", float("nan")), ("samples.mapped.growth_bytes", -12),
            ("samples.full.helper.errors", 1), ("samples.full.helper.peak_rss_growth_bytes", 7),
            ("samples.full.reader.peak_rss_bytes", 10), ("samples.repeat.reader.mib_per_s", 0.01),
            ("samples.random.reader.p95_ns", 20), ("samples.random_repeat.reader.p50_ns", False),
            ("samples.closed.reader.system_cpu_us", -1), ("max_open_physical_bytes", live.MIB),
            ("payload_bytes_per_peak_backing_byte", float("inf")), ("path", "/private/fixture")
        ]
        for path, value in mutations:
            runs = evidence()
            row = runs[1]
            *parents, key = path.split(".")
            for part in parents:
                row = row[part]
            row[key] = value
            with self.subTest(path=path), self.assertRaises(ValueError):
                live.collect(runs, ARCHIVES)

    def test_reject_missing_digest_sample_or_eject(self):
        for key in ("payload_sha256", "random_repeat", "after_eject_physical_bytes"):
            runs = evidence()
            del (runs[1]["samples"] if key == "random_repeat" else runs[1])[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                live.collect(runs, ARCHIVES)


if __name__ == "__main__":
    unittest.main()
