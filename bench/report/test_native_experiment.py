from copy import deepcopy
import unittest

from native_experiment import STAGES, edit_probe


def example():
    states = {}
    for i, key in enumerate(STAGES):
        states[key] = dict(logical_bytes=8192, allocated_bytes=4096 if i < 4 else 8192, compressed=i < 4)
    return dict(verified=True, schema=1, edit_bytes=1, checked_bytes=8192, source_sha256="b" * 64,
                states=states, edit_ms=17)


class EditEvidence(unittest.TestCase):
    def test_keep_observed_order_and_whether_a_write_expands(self):
        record = example()
        record["states"] = dict(reversed(list(record["states"].items())))
        report = edit_probe(record)
        self.assertEqual([s["label"] for s in report["states"]], list(STAGES.values()))
        self.assertEqual([s["compressed"] for s in report["states"]], [True] * 4 + [False] * 2)
        record["states"] = {k: record["states"]["opened"] for k in STAGES}
        self.assertTrue(edit_probe(record)["states"][-1]["compressed"])
        self.assertNotIn("source_sha256", report)

    def test_missing_and_inconsistent_measurements(self):
        sample = example()
        for change in (lambda x: x.update(verified=False), lambda x: x.update(checked_bytes=8193),
                       lambda x: x.update(source_sha256="bad"), lambda x: x.update(edit_bytes=0),
                       lambda x: x["states"].pop("read"), lambda x: x["states"]["reopened"].update(compressed=1),
                       lambda x: x["states"]["mapped"].update(allocated_bytes=-1),
                       lambda x: x["states"]["opened"].update(compressed=False)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                candidate = deepcopy(sample)
                change(candidate)
                edit_probe(candidate)
