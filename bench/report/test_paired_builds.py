"""Mutate synthetic reports from the real scheduler. Its Cargo and volume tests supply all fakes."""
from copy import deepcopy
from itertools import combinations
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import paired_builds as report


@patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "real"), *sys.path])
def fixture():
    import paired
    import test_paired

    fake = test_paired.TrialTests()
    fake.setUp()
    try:
        args = fake.args
        args.patch = fake.root / "mock-patch"
        args.patch.touch(mode=0o700)
        args.tools.update(second=args.tools["rust"], split=args.tools["blood"], delta=args.tools["rust"],
                          local=None, host=None)
        args.delta_names = {"local", "delta"}
        args.split_names = {"split", "host"}
        args.edits = 3
        args.varied_edits = True
        record = paired.run(args, fake.root)
    finally:
        fake.doCleanups()
    record.update(system="27.1", machine="arm64")
    trials = record["trials"]
    for name, trial in trials.items():
        durations = [10, 1, 100] if name == "native" else [10.5, 1.2, 30]
        edits = [r for r in trial["samples"] if r["phase"] == "edit"]
        for row, t in zip(edits, durations):
            row["seconds"] = t
        trial["summary"] = paired.summary(trial["samples"])
    record["comparisons"] = [paired.comparison(trials, a, b) for a, b in combinations(trials, 2)]
    return json.loads(json.dumps(record, sort_keys=True))


def raw(record):
    return dict(runs=[dict(id="trial-1", label="Two builds of Rust", record=record)])


def phase(record, name, p):
    return next(row for row in record["trials"][name]["samples"] if row["phase"] == p)


class PairedEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.record = fixture()

    def test_aggregate_matches_edits_and_layouts(self):
        data = report.collect(raw(self.record))
        run, = data["runs"]
        self.assertEqual(run["settings"]["tests_passed"], 42)
        cases = {c["label"]: c for c in run["cases"]}
        self.assertEqual(list(cases), self.record["schedule"][0]["order"])
        r = cases["rust"]
        self.assertEqual(r["engine_build"], cases["second"]["engine_build"])
        self.assertAlmostEqual(r["delta_s"], .2)
        self.assertAlmostEqual(r["delta_pct"], 5)
        self.assertEqual(r["within_5pct"], 2)
        self.assertEqual(r["helper"]["written_bytes"], 2048)
        self.assertEqual(r["helper"]["parts_ns"]["backend"], 133)
        self.assertEqual(r["storage"]["tested"]["ratio"], cases["native"]["storage"]["tested"]["host_bytes"] / 100)
        self.assertGreater(cases["split"]["storage"]["tested"]["host_bytes"], 100)
        self.assertEqual(cases["delta"]["storage"]["tested"]["host_bytes"], 100)
        self.assertEqual(cases["delta"]["delta"]["changed_bytes"], 2)
        self.assertEqual(cases["delta"]["delta"]["native_peak_bytes"], 20)
        self.assertEqual(cases["delta"]["wrapper_verify_s"], 7)
        self.assertEqual(cases["delta"]["checked_edit_s"], 17.5)
        self.assertEqual(cases["delta"]["checked_within_5pct"], 1)
        self.assertAlmostEqual(cases["delta"]["checked_delta_pct"], 75)
        self.assertEqual(r["checked_edit_s"], r["edit_s"])
        self.assertEqual(r["checked_within_5pct"], r["within_5pct"])
        self.assertEqual(cases["local"]["engine"], "native")
        self.assertNotIn("sha256", json.dumps(data))
        text = "\n".join(report.markdown(dict(paired=data)))
        self.assertIn("2/3", text)
        self.assertIn("Synthetic code size", text)

    def test_independent_settings_and_older_tag_only_group(self):
        other = deepcopy(self.record)
        other.pop("edit_mode")
        other.update(incremental=False, keep_debug_info=False)
        for trial in other["trials"].values():
            if trial["config"]:
                trial["config"]["codec"] = "lzfse"
            for row in trial["samples"]:
                row.pop("synthetic_arms", None)
                if "strip" in row:
                    row["strip"] = "debuginfo"
        records = raw(self.record)
        records["runs"].append(dict(id="trial-2", label="Older control", record=other))
        groups = report.collect(records)["runs"]
        self.assertEqual([g["settings"]["edit_mode"] for g in groups], ["synthetic-code-size", "tag"])
        records["runs"][1]["id"] = "trial-1"
        with self.assertRaises(ValueError):
            report.collect(records)

    def test_separate_public_copy_is_already_in_the_measured_tree(self):
        record = deepcopy(self.record)
        trial = record["trials"]["delta"]
        size = None
        for r in trial["samples"]:
            if "delta" in r:
                size = r["delta"]["bytes"]
            if "generation" in r:
                r.update(same_inode=False, public_bytes=size, public_allocated_bytes=4096)
        cases = report.collect(raw(record))["runs"][0]["cases"]
        row = next(c for c in cases if c["label"] == "delta")
        self.assertEqual(row["public_bytes"], row["binary_bytes"])
        self.assertEqual(row["same_inode_edits"], 0)
        self.assertEqual(row["storage"]["tested"]["host_bytes"], 100)
        phase(record, "delta", "reopen-edit")["public_bytes"] = 0
        with self.assertRaises(ValueError):
            report.collect(raw(record))

    def test_bad_samples_are_rejected(self):
        for side, p, changes in (
            ("native", "edit", dict(tag="edit-1")), ("native", "warm", dict(synthetic_arms=7)),
            ("rust", "cold", dict(strip="symbols")), ("rust", "core-tests", dict(tests_passed=41)),
            ("blood", "tested", dict(physical_bytes=99)), ("blood", "reread", dict(sha256="a"*64)),
            ("host", "tested", dict(native_bytes=0)), ("split", "edit", dict(generation=8)),
            ("split", "reopen-reuse", dict(fresh=False)), ("delta", "reopen-warm", dict(fresh=False)),
            ("delta", "reopen-edit", dict(tag="edit-0")), ("delta", "reread", dict(files=10_000)),
            ("local", "tested", dict(native_scratch_bytes=1)), ("rust", "edit", dict(user_seconds=-1)),
        ):
            with self.subTest(side=side, phase=p), self.assertRaises(ValueError):
                record = deepcopy(self.record)
                phase(record, side, p).update(changes)
                report.collect(raw(record))

    def test_rejects_forged_summaries_counters_and_publications(self):
        for mutate in (
            lambda r: r["comparisons"].pop(),
            lambda r: r["comparisons"][0]["edits"][0].update(delta_seconds=-.7),
            lambda r: r["comparisons"][0].update(median_delta_percent=-10),
            lambda r: r["comparisons"][0]["storage"]["tested"].update(baseline_per_candidate=99),
            lambda r: r["schedule"][1]["order"].reverse(),
            lambda r: r["trials"]["rust"]["config"].update(shared_blocks=True),
            lambda r: r["trials"]["blood"]["summary"]["edit"].update(max_peak_rss_bytes=3),
            lambda r: r["trials"]["delta"].update(native_peak_bytes=0),
            lambda r: r["trials"]["split"]["samples"].pop(),
            lambda r: phase(r, "rust", "mount")["metrics"].update(errors=1),
            lambda r: phase(r, "rust", "last_verify").update(verification_required=True),
            lambda r: phase(r, "rust", "built")["metrics"].update(written_bytes=0),
            lambda r: phase(r, "rust", "edit")["helper"]["metrics"].update(errors=2),
            lambda r: phase(r, "rust", "edit")["helper"]["parts_ns"].update(backend=55),
            lambda r: phase(r, "delta", "edit")["delta"].update(cloned=False),
            lambda r: phase(r, "delta", "edit")["delta"].update(post_sync_verify_ns=0),
            lambda r: phase(r, "local", "edit")["delta"].update(changed_bytes=10**9),
        ):
            with self.subTest(line=mutate.__code__.co_firstlineno), self.assertRaises(ValueError):
                record = deepcopy(self.record)
                mutate(record)
                report.collect(raw(record))
