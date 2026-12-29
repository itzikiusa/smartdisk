"""Offline synthetic checks for the automatic sharing section."""
from copy import deepcopy
from itertools import permutations
import json
import unittest

import sharing as s


ARCHIVES = {"blood": "b", "rust": "r"}


def config(e, profile="builds"):
    return dict(engine=e, engine_build=ARCHIVES[e], block_bytes=s.BLOCK, codec="lzbitmap",
                id=profile, capacity_bytes=s.GIB, shared_blocks=True)


def counters():
    return dict(slots=10, objects=7, stored_bytes=700, unshared_bytes=1000)


def probe(e, lang, mounted):
    samples = [dict(phase=p, verified=True, checkout="b" if p in ("switch", "edit_b", "warm_b", "final_b") else "a",
                    main_fresh=p not in ("cold", "edit_a", "switch", "edit_b"),
                    dependency_fresh=p != "cold" and (lang == "go" or p != "switch")) for p in s.PHASES]
    names = ("build", "modules") if lang == "go" else (
        "home", "target_a", "target_b", "intermediates_a", "intermediates_b")
    points = []
    checks = []
    for name in ("fetched", "first", "second", "final"):
        caches = {k: dict(files=3, logical_bytes=2048, stat_allocated_bytes=4096) for k in names}
        point = dict(stage=name, caches=caches, logical_bytes=2048 * len(names),
                     stat_allocated_bytes=4096 * len(names))
        if mounted:
            point.update(metrics=dict(errors=0), physical_bytes=8192)
            if name != "fetched":
                checks.append(dict(stage=name, physical_bytes=8192, initial_metrics=dict(errors=0), sharing=counters()))
        points.append(point)
    reuse = dict(source_detached=True, dependency_files=3, dependency_bytes=1024, verified=True,
                 compiled_archives=1 if lang == "go" else 2, shared_build_cache=lang == "go",
                 isolated_outputs=lang == "rust", identity_checks=12)
    return dict(config=config(e, lang) if mounted else None, samples=samples, checkpoints=points,
                verifications=checks, reuse=reuse)


def copies(e, n):
    def snapshot(i):
        return dict(live_copies=i, files=2 * i, logical_bytes=1024 * i, metrics=dict(errors=0))
    churn = n == 3
    reader = e if churn else "blood"
    end = n - int(churn)
    return dict(config=config(e), reader=config(reader), verified=True, copies_requested=n,
                source=dict(files=2, logical_bytes=1024), churn_requested=churn,
                copies=[dict(number=i, checkpoint=snapshot(i)) for i in range(1, n + 1)],
                first_verify=dict(sharing=counters()), remount_readback=snapshot(n),
                churn=dict(after_replace=snapshot(3), after_delete=snapshot(2),
                           after_compact=snapshot(2), remount_readback=snapshot(2)),
                final=dict(sharing=counters(), **snapshot(end)))


def comparison(shared):
    report = dict(schema=1, verified=True, system="27", machine="arm64", sqlite="3.50", rounds=6, jobs=2,
                  seed=432, edits=2, fixtures={"main.rs": "x"}, versions=dict(go="g", cargo="c", rustc="r"),
                  retained_outputs=True, placement="runner", workloads={})
    for lang in s.LANGUAGES:
        trials, summary = {}, {}
        for i, side in enumerate(s.SIDES):
            # The native and Blood controls both take 10% longer in the on group.
            ms = ((110, 132, 143) if shared else (100, 120, 110))[i]
            host = ((200, 80, 110) if shared else (200, 100, 100))[i] * 10**6
            times = dict(cold=10 * ms, edit=ms, unchanged=ms / 4, switch_new=4 * ms, switch_back=ms / 2)
            samples = {k: [dict(edit_and_build_ms=t + adj) for adj in
                           ((-1, 1) if k in ("edit", "unchanged") else (0,))] for k, t in times.items()}
            summary[side] = dict(timings_ms=times)
            if side == "native":
                trials[side] = dict(samples=samples, two_checkouts=dict(stat_allocated_bytes=host))
                summary[side]["allocated_bytes"] = host
                continue
            peak = (24 if shared else 16) * 2**20
            points = [dict(physical_bytes=host, metrics=dict(errors=0, user_cpu_us=5000 + j * 60000,
                          system_cpu_us=1000 + j * 15000, peak_rss_bytes=peak)) for j in range(3)]
            stats = counters() if shared else dict(slots=10, objects=10, stored_bytes=1000, unshared_bytes=1000)
            helper = dict(errors=0, peak_rss_bytes=peak, cpu_ms=150)
            trials[side] = dict(config(side), shared_blocks=shared, samples=samples, sharing=stats,
                                metrics=helper, checkpoints=points, two_checkouts=dict(backend_end_bytes=host))
            summary[side].update(physical_bytes=host, helper=helper.copy())
        rows = [dict(order=order, **deepcopy(trials)) for order in permutations(s.SIDES)]
        report["workloads"][lang] = dict(samples=rows, summary=summary)
    return report


def evidence():
    language_runs = {}
    for e in s.ENGINES:
        trials = {lang: dict(native=probe(e, lang, False), mounted=probe(e, lang, True)) for lang in s.LANGUAGES}
        language_runs[e] = dict(schema=1, engine=e, engine_build=ARCHIVES[e], verified=True,
                                versions=dict(go="go1", cargo="x", rustc="x"), jobs=2,
                                routes=dict(accepted=34, rejected=42, overrides=4), languages=trials)
    projects = []
    for r in range(3):
        projects.append(dict(config=None, samples=[], verified=True))
        for e in s.ENGINES:
            point = dict(phase="verify")
            if r:
                point["sharing"] = counters()
            projects.append(dict(config=config(e), verified=True, samples=[point, dict(phase="last_verify")]))
    return dict(language_runs=language_runs, projects=projects, builds=comparison(True), unshared=comparison(False),
                corpus={e: copies(e, 3) for e in s.ENGINES}, scale=copies("rust", 32), archives=ARCHIVES)


class SharingTests(unittest.TestCase):
    def test_counts_proof_and_markdown(self):
        inputs = evidence()
        inputs["projects"][4]["samples"][0]["sharing"]["private"] = "/local/path"
        inputs["scale"]["first_verify"]["sharing"]["unshared_bytes"] = 1700
        inputs["corpus"]["blood"]["final"]["sharing"]["slots"] = 11
        report = s.collect(**inputs)
        self.assertNotIn("/local/path", json.dumps(report))
        self.assertEqual([r["trials"] for r in report["compiler"]], [2, 2, 6, 6, 6, 6])
        self.assertEqual(report["compiler"][0]["total"], 3)
        self.assertEqual(report["compiler"][0]["duplicates"], 3)
        self.assertEqual(report["compiler"][0]["saved_bytes"], 300)
        self.assertEqual(report["compiler"][0]["saved_pct"], 30)
        self.assertEqual(report["copies"][-1]["saved_bytes"], 1000)
        self.assertEqual(report["copies"][1]["duplicates"], 4)
        self.assertEqual(len(report["languages"]), 12)
        self.assertEqual([(r["hits"], r["archives"]) for r in report["proof"]], [(9, 1), (8, 2)] * 2)
        text = "\n".join(s.markdown(dict(sharing=report)))
        self.assertIn("Otto after tests | Blood | 2/3 | 10 | 7 | 3 | 300 | 30.00%", text)
        self.assertIn("32 identical copies | Rust | 1/1", text)
        self.assertIn("Go | Blood | 3 | 12 | 9/10 | Reused | 1", text)

    def test_median_of_individual_percentages_and_differences(self):
        cases = [(1000, 1000), (5000, 1000), (2000, 1800)]
        values = [s.measurement(dict(slots=7 if before == after else 12, objects=7,
                                     stored_bytes=after, unshared_bytes=before), s.GIB) for before, after in cases]
        item = s.summarize("Example", "rust", values)
        self.assertEqual(item["saved_pct"], 10)
        self.assertEqual(item["saved_bytes"], 200)

    def test_rejects_impossible_counters(self):
        for update in (dict(slots=False), dict(objects=0), dict(objects=11), dict(stored_bytes=-1),
                       dict(slots=8, unshared_bytes=700), dict(slots=7), dict(slots=100000),
                       dict(unshared_bytes=10**7), dict(stored_bytes=0), dict(slots=9.5)):
            with self.subTest(update=update), self.assertRaises(ValueError):
                s.measurement(dict(counters(), **update), s.GIB)

    def test_groups_have_own_controls_and_real_host_costs(self):
        report = s.collect(**evidence())
        costs = report["cost"]
        self.assertEqual(costs["off"]["rust"]["native"]["times"]["edit"], 100)
        self.assertEqual(costs["on"]["rust"]["native"]["times"]["edit"], 110)
        self.assertEqual(costs["off"]["go"]["rust"]["cpu_ms"], 150)
        self.assertEqual(costs["on"]["go"]["blood"]["host_bytes"], 80_000_000)
        self.assertEqual(costs["on"]["go"]["rust"]["host_bytes"], 110_000_000)
        text = "\n".join(s.cost_tables(costs))
        self.assertIn("all 12 edits", text)
        self.assertIn("120.00 ms → 132.00 ms | +10.0% | +20.0% → +20.0%", text)
        self.assertIn("Go | Blood | 100.00 MB | 80.00 MB | -20.0%", text)
        self.assertIn("Rust | Rust | 100.00 MB | 110.00 MB | +10.0%", text)
        self.assertIn("16.0 MiB → 24.0 MiB", text)

    def test_rejects_unmatched_groups_or_wrong_measurement(self):
        baseline = comparison(True)

        def rust(r):
            return r["workloads"]["rust"]["samples"][0]["rust"]

        mutations = (
            lambda r: r.update(verified=False), lambda r: r.update(edits=3), lambda r: r.update(seed=1),
            lambda r: r.update(jobs=1), lambda r: r.update(retained_outputs=False),
            lambda r: r["fixtures"].update(source="different"), lambda r: r["versions"].update(go="new"),
            lambda r: rust(r).update(codec="raw"), lambda r: rust(r).update(engine_build="different"),
            lambda r: rust(r).update(id="development"), lambda r: rust(r).update(block_bytes=32768),
            lambda r: rust(r).update(shared_blocks=True), lambda r: rust(r).update(sharing=counters()),
            lambda r: rust(r)["sharing"].update(stored_bytes=999),
            lambda r: rust(r)["checkpoints"].pop(), lambda r: rust(r)["metrics"].update(cpu_ms=0),
            lambda r: rust(r)["samples"]["edit"].pop(),
            lambda r: r["workloads"]["go"]["samples"][1].update(order=s.SIDES),
            lambda r: r["workloads"]["go"]["summary"]["native"]["timings_ms"].update(edit=0),
            lambda r: r["workloads"]["rust"]["samples"][1]["native"]["samples"]["cold"].clear(),
        )
        for i, change in enumerate(mutations):
            off = comparison(False)
            change(off)
            with self.subTest(change=i), self.assertRaises(ValueError):
                s.worktree_runs(baseline, off, ARCHIVES)

    def test_incomplete_or_mismatched_inputs(self):
        base = evidence()
        def reject(change):
            inputs = deepcopy(base)
            change(inputs)
            with self.assertRaises(ValueError):
                s.collect(**inputs)
        reject(lambda x: x["projects"][4]["samples"][0].pop("sharing"))
        reject(lambda x: x["projects"][7]["config"].update(codec="lz4"))
        reject(lambda x: x["builds"].update(retained_outputs=False))
        reject(lambda x: x["builds"]["workloads"]["go"]["samples"].pop())
        reject(lambda x: x["builds"]["workloads"]["rust"]["samples"][1]["blood"].pop("sharing"))
        reject(lambda x: x["corpus"]["blood"]["final"].pop("sharing"))
        reject(lambda x: x["scale"].update(reader=config("rust")))
        reject(lambda x: x["scale"]["first_verify"].pop("sharing"))
        reject(lambda x: x["language_runs"]["blood"]["routes"].update(accepted=1))
        reject(lambda x: x["language_runs"]["rust"].update(engine_build="other"))
        def cargo(x):
            return x["language_runs"]["rust"]["languages"]["rust"]["mounted"]
        reject(lambda x: cargo(x)["samples"][4].update(dependency_fresh=True))
        reject(lambda x: cargo(x)["reuse"].update(source_detached=False))
        reject(lambda x: cargo(x)["verifications"].pop())
        reject(lambda x: cargo(x)["checkpoints"][-1]["metrics"].update(errors=2))


if __name__ == "__main__":
    unittest.main()
