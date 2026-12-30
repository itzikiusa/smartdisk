"""Check the static README against the same results as the offline report."""
import unittest
from xml.etree import ElementTree as ET

import charts
import publish


class ChartTests(unittest.TestCase):
    def setUp(self):
        self.data = publish.load_snapshot(charts.HERE / "results.json.gz")

    def test_checked_in_images_match_results_and_are_linked(self):
        readme = (charts.HERE.parents[1] / "README.md").read_text(encoding="utf-8")
        self.assertEqual(publish.reference_digest(self.data), publish.REFERENCE)
        for name, svg in charts.figures(self.data).items():
            with self.subTest(name=name):
                self.assertIn(f"](docs/benchmarks/{name})", readme)
                self.assertEqual((charts.OUTPUT / name).read_bytes(), svg.encode("utf-8"))
                root = ET.fromstring(svg)
                self.assertEqual(root.get("role"), "img")
                for tag in ("title", "desc"):
                    self.assertTrue(root.findtext("{http://www.w3.org/2000/svg}" + tag))

    def test_reject_incomplete_run_and_stale_control(self):
        self.data["live"] = True
        with self.assertRaisesRegex(ValueError, "completed"):
            charts.figures(self.data)
        self.data["live"] = False
        self.data["joint"][3]["rows"][0][1] = "0.100 · 0.100"
        with self.assertRaisesRegex(ValueError, "build totals"):
            charts.figures(self.data)

    def test_reject_missing_outlier(self):
        self.data["day"][1]["slow"].clear()
        with self.assertRaisesRegex(ValueError, "matched edit"):
            charts.figures(self.data)

    def test_reject_reversed_media_savings(self):
        row = self.data["media"][0]["rows"][0]
        row[5] = row[5].lstrip("-")
        with self.assertRaisesRegex(ValueError, "media savings"):
            charts.figures(self.data)

    def test_keep_coincident_edits_visible(self):
        points = charts.packed_points([1, 21, 1, 1, 1, 1])
        self.assertEqual([x for x, _ in points], [1, 21, 1, 1, 1, 1])
        self.assertEqual(len(set(points)), len(points))
        with self.assertRaisesRegex(ValueError, "more room"):
            charts.packed_points([1] * 6)
