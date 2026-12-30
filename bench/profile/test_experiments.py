"""No mounted volumes are needed for frozen-capture validation."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import experiments as exp


def example(hints):
    archive, helper = "a" * 64, "b" * 64
    config = dict(engine="rust", engine_build=archive, codec="lzbitmap", block_bytes=65536, shared_blocks=True)
    raw = dict(frozen=True, verified=True, seed_digest="c" * 64, cargo="1.100.0", config=config,
               helper=helper, phases=[])
    profile = dict(verified=True, reconciled=True, helper=helper, config=dict(config), results=[])
    waits = dict(verified=True, phases=[])
    for i, name in enumerate(exp.PHASES):
        begin = 1000 + 100 * i
        advice = None
        offset = 0
        if hints and name == "edit-0":
            offset = 10
            advice = dict(elapsed_ns=9, files=3, hints=99, ranges=99, budget_bytes=2**30, issued_bytes=2**30,
                          advised_bytes=2**30-2, errors=0)
        metrics = dict(errors=0, commits=2, written_bytes=42, commit_ns=50)
        total = (50 + offset)/1e9
        raw["phases"].append(dict(phase=name, verified=True, metrics=metrics, advice=advice, helper_peak=i+1,
                                  host_bytes=900, checkpoint_start=begin-1-offset, total_start=begin-offset,
                                  start=begin, end=begin+50, checkpoint_end=begin+51, seconds=50/1e9,
                                  total_seconds=total, strip="debuginfo" if name in exp.MEASURE else None))
        waits["phases"].append(dict(phase=name, totals=dict(commits=2, dirty_bytes=42, commit_ns=38,
                                                           sync_ns=12, syncs=5)))
        if name in exp.MEASURE:
            profile["results"].append(dict(phase=name, metrics=dict(metrics), advice=advice, candidates=1320,
                                            times=dict(phase_ns=50, sampled_ns=48, max_gap_ns=10),
                                            total_seconds=total))
    return raw, profile, waits, archive, helper, hints


class FrozenTests(unittest.TestCase):
    def test_checkpoint_comparison_keeps_original_as_denominator(self):
        observations = [(100, 20), (60, 270), (120, 280), (80, 23)]
        values = [(total, size * exp.MIB) for total, size in observations]
        note = exp.journal_effect(values)
        self.assertIn("-40.0% when tested second and +50.0% when tested first", note)
        self.assertIn("280.0 MiB, compared with 23.0 MiB", note)
        for invalid in (values[:3], values + values, values[:3] + [(0, 32)]):
            with self.assertRaises(ValueError):
                exp.journal_effect(invalid)

    def test_unchanged_reads_use_last_map_and_larger_hit(self):
        with TemporaryDirectory() as directory:
            cache = Path(directory)
            (cache / "raw").mkdir()
            (cache / "raw/requests.csv").write_text(
                "start_ns,op,offset,length,error,elapsed_ns\n"
                "1,R,0,500000,0,5\n3,R,0,100000,0,2\n6,R,0,1000000,0,9\n")
            (cache / "before.tsv").write_text("0\t500000\tfirst.rlib\n")
            (cache / "edit-1.tsv").write_text("0\t600000\tlatest.rmeta\n")
            phases = {key: dict(phase=key, start=t, end=t+2, seconds=0.001, metrics=dict(read_bytes=n))
                      for key, t, n in (("reopened", 1, 500000), ("warm-0", 3, 100000), ("warm-1", 6, 1000000))}
            reads = list(exp.hit_reads(cache, "Control", phases))
            self.assertEqual(reads[0][1:], ["Reopened", "0.001", "0.5", "0.5", "0.0", "0.0", "0.0"])
            self.assertEqual(reads[1][1:], ["Hit 2", "0.001", "1.0", "0.0", "0.6", "0.0", "0.4"])
            phases["warm-1"]["metrics"]["read_bytes"] -= 1
            with self.assertRaises(ValueError):
                list(exp.hit_reads(cache, "Control", phases))

    def test_accept_exact_schedule(self):
        for enabled in (True, False):
            exp.validate_capture(*example(enabled))

    def test_reject_inconsistent_observations(self):
        changes = [
            lambda r, p, w: r.update(frozen=False),
            lambda r, p, w: p.update(helper="d" * 64),
            lambda r, p, w: w["phases"][3]["totals"].update(dirty_bytes=0),
            lambda r, p, w: r["phases"][3].update(verified=False),
            lambda r, p, w: r["phases"][2].update(strip="debuginfo"),
            lambda r, p, w: r["phases"][1]["advice"].update(hints=10),
            lambda r, p, w: r["phases"][1].update(total_seconds=50 / 1e9),
            lambda r, p, w: p["results"][1]["times"].update(sampled_ns=45),
            lambda r, p, w: p["results"][0].update(candidates=0),
            lambda r, p, w: r["phases"].pop(),
        ]
        for change in changes:
            args = example(True)
            change(*args[:3])
            with self.subTest(change=change), self.assertRaises(ValueError):
                exp.validate_capture(*args)
        for enabled in (True, False):
            args = example(enabled)
            with self.assertRaises(ValueError):
                exp.validate_capture(*args[:-1], not enabled)
