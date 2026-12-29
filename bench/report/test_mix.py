"""Offline capacity checks. The Node comparison uses only the pure calculator."""
import json
import math
from pathlib import Path
import shutil
import subprocess
import unittest

import mix


def sample():
    def stages(key, sizes):
        return dict(stages={k: {key: n, "logical_bytes": 9999, "used_bytes": 300}
                            for k, n in zip(("built", "edited", "tested"), sizes)})
    # Deliberately unrelated logical lengths, repeated-copy and small Rust results.
    otto = dict(native=stages("stat_allocated_bytes", [100, 80, 200]),
                blood=stages("physical_bytes", [25, 32, 100]), rust=stages("physical_bytes", [50, 48, 50]))
    go = dict(native=dict(allocated_bytes=160, logical_bytes=10000),
              blood=dict(physical_bytes=120), rust=dict(physical_bytes=40))
    return dict(workloads=dict(otto=otto, go=go, rust=dict(physical_bytes=1)),
                scale=dict(physical_bytes=1, logical_bytes=1_000_000))


class MixTests(unittest.TestCase):
    @staticmethod
    def expanded():
        data = sample()
        sides = {"native": {"host_bytes": 180}, "blood": {"host_bytes": 40}, "rust": {"host_bytes": 45}}
        data["performance"] = dict(trees=dict(groups=[dict(trees=2, sides={"native": {}, "blood": {}}),
                                                      dict(trees=15, sides=sides)]))
        data["go_tools"] = dict(cases=dict(native=dict(host=120), blood=dict(host=30), rust=dict(host=60)))
        data["go_tools"]["alternatives"] = [dict(cases=dict(native=dict(host=80), blood=dict(host=24), rust=dict(host=16)))]
        return data

    @classmethod
    def with_cache_tools(cls):
        data = cls.expanded()

        def measured(side, baseline, package, active):
            cases = [dict(mode=mode, edited=dict(host_bytes=value, cache_bytes=2)) for mode, value in
                     (("native", baseline), ("package", package), ("active", active))]
            return dict(cases=cases, edit_order="interleaved", jobs=4, edits=6,
                        config=dict(engine=side, codec="lzmesh", block_bytes=131072, shared_blocks=True))

        data["performance"]["commands"] = [measured("rust", 100, 50, 40), measured("blood", 200, 110, 60)]
        data["native_apfs"] = dict(
            cargo=[dict(storage=dict(restored=dict(native_bytes=n, packed_bytes=p))) for n, p in ((75, 30), (25, 20))],
            go=dict(storage=dict(final=dict(native_bytes=100, packed_bytes=25))))
        data["cache_options"] = mix.cache_options(data)
        return data

    def test_placements_charge_both_locations_and_use_their_own_control(self):
        data = self.with_cache_tools()
        self.assertEqual(len(data["cache_options"]["placements"]), 2)
        package = mix.plan(data, stage="placement-0")
        active = mix.plan(data, stage="placement-1", go_basis="alternative-0")
        self.assertEqual(package["rust"]["cargo"], 90)
        self.assertAlmostEqual(package["blood"]["cargo"], 99)
        self.assertEqual(active["rust"]["cargo"], 72)
        self.assertEqual(active["blood"]["cargo"], 54)
        self.assertEqual(active["apfs"], package["apfs"])
        self.assertEqual(active["apfs"], dict(cargo=90, go=10, used=880, saved=120, ratio=1000 / 880, meets=False))
        self.assertIn("| 180 GB | 90.00 GB | 10.00 GB | 880.00 GB | 120.00 GB | 1.136× |", mix.markdown(data))
        self.assertEqual(mix.plan(data, rust=0, go=0)["apfs"]["saved"], 0)
        self.assertEqual(mix.plan(data, rust=70)["apfs"]["cargo"], 35)
        with self.assertRaises(ValueError):
            mix.plan(data, stage="placement-2")

    def test_do_not_combine_unmatched_placement_trials(self):
        for key, value in (("edit_order", "consecutive"), ("jobs", 3), ("edits", 2), ("rustc", "other"),
                           ("codec", "lz4"), ("block_bytes", 65536), ("shared_blocks", False)):
            data = self.with_cache_tools()
            one = data["performance"]["commands"][0]
            (one["config"] if key in one["config"] else one)[key] = value
            self.assertEqual(mix.cache_options(data)["placements"], {})
        data = self.with_cache_tools()
        items = data["performance"]["commands"]
        items.append(items[-1])
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            mix.cache_options(data)

    def test_real_multi_checkout_and_tools(self):
        data = self.expanded()
        result = mix.plan(data, stage="trees")
        self.assertEqual(result["blood"]["used"], 830)
        self.assertEqual(result["rust"]["used"], 845)
        self.assertEqual(mix.plan(data, stage="trees", go_basis="fixture")["rust"]["used"], 835)
        self.assertEqual(mix.plan(data, stage="trees", go_basis="alternative-0")["rust"]["go"], 8)
        report = mix.markdown(data)
        self.assertIn("| 180 GB | Independent checkouts | Blood | 780 GB | 830.00 GB | 170.00 GB | 1.205× |", report)
        self.assertIn("15 builds", "\n".join(report))
        with self.assertRaises(ValueError):
            mix.plan(sample(), stage="trees")
        with self.assertRaises(ValueError):
            mix.plan(sample(), go_basis="tools")
        with self.assertRaises(ValueError):
            mix.plan(data, go_basis="other")

    def test_default_uses_native_and_matching_host_allocations(self):
        result = mix.plan(sample())
        self.assertEqual(result["native"], 780)
        self.assertEqual(result["fraction"], 0.78)
        self.assertAlmostEqual(result["cap"], 1000 / 780)
        self.assertIsNone(result["required"])
        self.assertEqual(result["blood"], dict(cargo=90, go=30, used=900, saved=100, ratio=1000 / 900, meets=False))
        self.assertEqual(result["rust"], dict(cargo=45, go=10, used=835, saved=165, ratio=1000 / 835, meets=False))

    def test_only_cargo_depends_on_stage(self):
        for stage, cargo in (("built", 45), ("edited", 72), ("tested", 90)):
            result = mix.plan(sample(), stage=stage)["blood"]
            self.assertEqual(result["cargo"], cargo)
            self.assertEqual(result["go"], 30)
            self.assertEqual(result["saved"], 220 - cargo - 30)

    def test_unchanged_share_and_exact_goal_boundaries(self):
        native = mix.plan(dict(workloads={}), rust=0, go=0)
        self.assertEqual(native["cap"], 1)
        self.assertEqual(native["blood"]["saved"], 0)
        self.assertIsNone(native["required"])
        for goal in mix.GOALS:
            limit = 1000 / goal
            boundary = mix.plan(sample(), rust=1000 - limit, go=0, goal=goal)
            self.assertEqual(boundary["cap"], goal)
            self.assertIsNone(boundary["required"])
            one_more = mix.plan(sample(), rust=1000 - limit + 1, go=0, goal=goal)
            self.assertEqual(one_more["required"], 1000 - limit + 1)
            full = mix.plan(sample(), rust=1000, go=0, goal=goal)
            self.assertIsNone(full["cap"])
            self.assertEqual(full["required"], goal)
            self.assertEqual(full["blood"]["meets"], goal <= 2)
            self.assertEqual(full["rust"]["meets"], goal <= 4)
        self.assertEqual(mix.plan(sample(), drive=0.3, rust=0.1, go=0.2)["native"], 0)
        self.assertEqual(mix.plan(sample(), rust=500.000000001, go=0)["required"], 500_000_000_001)

    def test_feasible_mix_and_expansion(self):
        result = mix.plan(sample(), drive=500, rust=400, go=0)
        self.assertEqual(result["required"], 400 / 150)
        self.assertFalse(result["blood"]["meets"])
        self.assertTrue(result["rust"]["meets"])
        data = sample()
        data["workloads"]["go"]["rust"]["physical_bytes"] = 200
        row = mix.plan(data, rust=0)["rust"]
        self.assertEqual(row["used"], 1010)
        self.assertEqual(row["saved"], -10)
        self.assertLess(row["ratio"], 1)

    def test_rejects_bad_inputs_and_missing_evidence(self):
        for key in ("drive", "rust", "go"):
            for value in (-1, math.nan, math.inf, -math.inf, True, "", None, 1e-12, 1e20):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    mix.plan(sample(), **{key: value})
        for args in (dict(drive=0, rust=0, go=0), dict(drive=219.999999999), dict(stage="unknown"), dict(goal=3)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                mix.plan(sample(), **args)
        data = sample()
        del data["workloads"]["otto"]["rust"]["stages"]["tested"]
        with self.assertRaises(ValueError):
            mix.plan(data)
        self.assertEqual(mix.plan(data, rust=0)["blood"]["go"], 30)
        for bad in (0, -1, None, math.nan, math.inf):
            data = sample()
            data["workloads"]["go"]["native"]["allocated_bytes"] = bad
            with self.assertRaises(ValueError):
                mix.plan(data)

    def test_static_scenarios(self):
        lines = mix.markdown(sample())
        self.assertIn("| 180 GB | After tests | Blood | 780 GB | 900.00 GB | 100.00 GB | 1.111× |", lines)
        self.assertIn("| 180 GB | After tests | Rust | 780 GB | 835.00 GB | 165.00 GB | 1.198× |", lines)
        self.assertEqual(sum(line.startswith("| 70 GB |") for line in lines), 2)
        self.assertEqual(sum(line.startswith("| 150 GB |") for line in lines), 2)
        self.assertEqual(sum(line.startswith("| 180 GB |") for line in lines), 6)
        self.assertIn("1.282×", "\n".join(lines))
        self.assertIn("10 GB for 100×", "\n".join(lines))

    @unittest.skipUnless(shutil.which("node"), "Node is optional for cross-checking the browser calculator")
    def test_browser_and_markdown_agree(self):
        data = self.with_cache_tools()
        stages = [*mix.STAGES, *data["cache_options"]["placements"]]
        cases = [[drive, rust, go, stage, goal, basis] for stage in stages for goal in mix.GOALS
                 for basis in ("tools", "fixture", "alternative-0")
                 for drive, rust, go in ((1000, 70, 40), (1000, 150, 40), (1000, 180, 40), (500, 400, 0),
                                         (1000, 500, 0), (1000, 500.000000001, 0), (1, 0, 0), (0.3, 0.1, 0.2))]
        cases.extend([[], [1000, 180, 40, "trees", 2]])
        code = Path(__file__).with_name("mix.js").read_text() + """
const {data, cases} = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const assert = require('node:assert/strict');
for (const args of [[0, 0, 0], [100, 90, 11], [NaN], [1, null, 0], [1, 0, -1], [Infinity],
                    [1, 0, 0, 'unknown'], [1, 0, 0, 'constructor'], [1, 0, 0, 'tested', 3], [10, 0, 1e-12]]) {
  assert.throws(() => mixPlan(data, ...args), RangeError);
}
assert.throws(() => mixPlan({workloads:{}}), /measurement/);
assert.throws(() => mixPlan({workloads:{}}, 1000, 180, 0, 'trees'), /measurement/);
assert.throws(() => mixPlan(data, 1000, 180, 40, 'tested', 2, 'unknown'), RangeError);
process.stdout.write(JSON.stringify(cases.map(args => mixPlan(data, ...args))));
"""
        run = subprocess.run(["node", "-e", code], text=True, capture_output=True,
                             input=json.dumps(dict(data=data, cases=cases)), timeout=5)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout), [mix.plan(data, *args) for args in cases])


if __name__ == "__main__":
    unittest.main()
