import gzip
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import publish


def sample():
    def panel(name="test", rows=1):
        return dict(title=name, columns=["A", "B"], rows=[["a", "b"]] * rows, note="control")
    return dict(stage="Recording", current="An edit", activity="Running", time=123, live=True,
                tables=[panel(name, n) for name, n in zip(publish.CORE, [3, 3, 6, 4, 4, 3, 3, 8, 2, 4, 2])],
                results=[panel()] * 4, extra=[panel()] * 5,
                operations=dict(cases={str(i): [] for i in range(2520)}))


class PublishTests(unittest.TestCase):
    def test_full_precision_codec_inputs_match_visible_tables(self):
        choices = [dict(label=str(i), sample_bytes=300, rows={
            k: [dict(ratio=3.789, encode=104.4, decode=1298.8) for _ in range(5)] for k in ("64","128")
        }) for i in range(12)]
        tables = [dict(title=f"File types · {k} KiB blocks", columns=list(range(6)),
                       rows=[[str(i)] + ["3.79× · 104 / 1,299"] * 5 for i in range(12)]) for k in ("128","64")]
        publish.validate_choices(choices, tables)
        for change in (dict(ratio=4), dict(encode=-3), dict(decode=float("inf")), dict(encode=False)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                trial = json.loads(json.dumps(choices))
                trial[4]["rows"]["64"][2].update(change)
                publish.validate_choices(trial, tables)

    def setUp(self):
        checks = patch.object(publish, "REFERENCE", publish.reference_digest(sample()))
        checks.start()
        self.addCleanup(checks.stop)

    def test_reject_unreviewed_values_even_when_table_dimensions_match(self):
        record = sample()
        record["tables"][0]["rows"][0][0] = "unexpected value"
        with self.assertRaisesRegex(ValueError, "review the dashboard"):
            publish.render(record)

    def test_compressed_or_plain_snapshot_matches_the_live_file(self):
        with tempfile.TemporaryDirectory() as folder:
            for suffix in ("json", "json.gz"):
                path = Path(folder) / ("snapshot." + suffix)
                payload = json.dumps(sample()).encode("utf-8")
                path.write_bytes(gzip.compress(payload) if suffix.endswith(".gz") else payload)
                self.assertEqual(publish.render(publish.load_snapshot(path)), publish.render(sample()))
            path.write_bytes(gzip.compress(b" " * (8 * 1024 ** 2) + b"{}"))
            with self.assertRaisesRegex(ValueError, "oversized"):
                publish.load_snapshot(path)

    def test_partial_or_mismatched_cost_projection_is_not_published(self):
        record = sample()
        labels = ["APFS", *list(publish.LAYOUT.values())[1:]]
        day = [dict(label=name, cold=1, edit=1.5, warm=.5, ratio=1, total=20, slow=[]) for name in labels]

        def panel(rows):
            return dict(note="", title="metric", columns=list(range(len(rows[0]))), rows=rows)

        joint = [panel([[d["label"], "1.00", 0, 0, "10/10", 0, 0, "20.00"] for d in day]),
                 panel([[d["label"], 1, 1, 1, "1.00×"] for d in day]), panel([[1]]*4),
                 panel([[str(i)] + ["1.500 · 0.500"]*5 for i in range(1, 11)])]
        joint[3]["columns"] = ["Edit", *labels]
        publish.render(dict(record, joint=joint, day=day, live=False, follow=True))
        swapped = dict(joint[3], columns=["Edit", *labels[::-1]])
        for change in (dict(day=day), dict(joint=joint), dict(joint=joint, day=day[::-1]),
                       dict(follow="yes"), dict(joint=joint[:3], day=day),
                       dict(joint=joint[:3] + [swapped], day=day),
                       dict(joint=joint, day=day[:4]+[dict(day[-1], edit=1.4, warm=0.6)]),
                       dict(joint=joint, day=day[:4]+[dict(day[-1], slow=None)]),
                       dict(joint=joint, day=day[:4]+[dict(day[-1], total=21)]),
                       dict(joint=joint, day=day[:4]+[dict(day[-1], ratio=2)])):
            with self.assertRaises(ValueError):
                publish.render(dict(record, **change))

    def test_example_categories_follow_the_workload_and_engine(self):
        rows = [[label, engine] + ["1"] * 6 for label in
                ("Source files", "Rotating logs", "SQLite WAL", "SQLite rollback") for engine in ("Rust", "Blood")]
        panel = dict(title="Storage", rows=rows, columns=list(range(8)), note="")
        record = dict(sample(), churn=[panel])
        publish.render(record)
        rows[2], rows[3] = rows[3], rows[2]
        with self.assertRaisesRegex(ValueError, "storage categories"):
            publish.render(record)

    def test_inert_snapshot_and_no_partial_suite(self):
        record = sample()
        text = "</script><img src=bad> אב"
        record["current"] = text
        html = publish.render(record).decode()
        self.assertNotIn(text, html)
        data = html.split('id="measurements">', 1)[1].split("</script>", 1)[0]
        self.assertEqual(json.loads(data)["current"], text)
        for key, bad in (("current", "/Users/account/"), ("time", float("inf")),
                         ("tables", record["tables"][:-1]), ("warnings", ["missing"]),
                         ("extra", []), ("results", []), ("operations", {})):
            with self.subTest(key=key), self.assertRaises(ValueError):
                publish.render(dict(record, **{key: bad}))

    def test_no_clobber_and_detect_external_change(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"Live.html"
            record = sample()
            digest = publish.publish(path, record)
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            with self.assertRaises(FileExistsError):
                publish.publish(path, record)
            updated = publish.publish(path, dict(record, stage="reopening"), digest)
            with self.assertRaises(ValueError):
                publish.publish(path, record, digest)
            link = path.with_suffix(".hard")
            os.link(path, link)
            with self.assertRaises(ValueError):
                publish.publish(path, record, updated)
            link.unlink()
            link.symlink_to(path)
            with self.assertRaises(ValueError):
                publish.publish(link, record, updated)
            path.write_text("unrelated content")
            with self.assertRaises(ValueError):
                publish.publish(path, record, updated)
            self.assertEqual(path.read_text(), "unrelated content")
            self.assertEqual(set(path.parent.iterdir()), {path, link})

    def test_viewer_stops_with_trial_and_reverts_to_last_reviewed_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            capture, output, log = base/"measurements.json", base/"test.html", base/"run.log"
            record = dict(sample(), live=False, follow=True)
            capture.write_text(json.dumps(record))
            log.write_text("native cold\ncold 100\nrust-lzmesh edit edit-0\n/Users/private\n")
            live = []
            with patch("publish.os.kill", side_effect=[None, ProcessLookupError()]) as checking, \
                    patch("publish.time.sleep", side_effect=lambda _:live.append(output.read_text())), \
                    patch("builtins.print"):
                publish.watch_run(capture, output, None, os.getpid()+1, log)
            checking.assert_called_with(os.getpid()+1, 0)
            self.assertIn('"cold":1', live[0])
            self.assertNotIn("/Users/private", live[0])
            self.assertEqual(output.read_bytes(), publish.render(record))

    def test_failed_update_preserves_last_verified_repeat(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            snapshot, output, log, result = (base / name for name in ("reference", "page", "log", "new"))
            data = dict(sample(), live=False, follow=True)
            snapshot.write_text(json.dumps(data))
            latest = dict(data, time=321, current="Newer measurement")
            expected = publish.publish(output, latest)
            log.write_text("native cold\ncold 20\n")
            for payload in ("{", "{}", ""):
                result.write_bytes(b"")
                with self.subTest(content=payload), patch("publish.os.kill", side_effect=[None, ProcessLookupError()]), \
                        patch("publish.time.sleep", side_effect=lambda _:result.write_text(payload)), \
                        patch("builtins.print"), self.assertRaisesRegex(ValueError, "did not validate"):
                    publish.watch_run(snapshot, output, expected, os.getpid()+1, log, result)
                self.assertEqual(output.read_bytes(), publish.render(latest))
            result.write_text("stale")
            with self.assertRaisesRegex(ValueError, "empty file"):
                publish.watch_run(snapshot, output, expected, os.getpid()+1, log, result)
            self.assertEqual(output.read_bytes(), publish.render(latest))

    def test_completed_repeat_replaces_interim_counts(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            snapshot, output, log, result = (base / name for name in ("reference", "page", "log", "new"))
            data = dict(sample(), live=False, follow=True)
            snapshot.write_text(json.dumps(data))
            log.write_text("native cold\ncold 20\n")
            result.touch()
            new = dict(data, time=321, current="Newer measurement")
            with patch("publish.os.kill", side_effect=[None, ProcessLookupError()]), \
                    patch("publish.time.sleep", side_effect=lambda _:result.write_text('{"id":42}')), \
                    patch("publish.complete_run", return_value=new) as complete, patch("builtins.print"):
                publish.watch_run(snapshot, output, None, os.getpid()+1, log, result)
            self.assertEqual(complete.call_args.args[1], {"id":42})
            self.assertEqual(output.read_bytes(), publish.render(new))

    def test_progress_emits_only_fixed_labels_and_counts(self):
        stats = publish.progress(["native cold", "cold 42", "rust-lzbitmap edit edit-2", "edit 0.25",
                                  "warm /Users/private", "blood-lzmesh warm edit-2", "invalid /Users/private"])
        samples = stats.pop("samples")
        self.assertEqual(samples["Native APFS"]["cold"], [42.0])
        self.assertEqual(samples["Rust · LZBitmap"]["edit"], [0.25])
        self.assertEqual(stats, dict(phase="Unchanged build · Blood · LZMesh", layout="blood-lzmesh",
                                    cold=1, edits=1, hits=0, restores=0, hashes=0, rechecks=0, verified=0))
        finals = publish.progress(["readback 0", "verify 0", "reread 0", "last_verify 0", "reread 1"])
        self.assertEqual([finals[k] for k in ("hashes", "rechecks", "verified")], [1, 1, 1])
        self.assertNotIn("private", str(stats))
        self.assertEqual(publish.progress(["Failed command trial private"])["phase"], "Trial stopped for inspection")
