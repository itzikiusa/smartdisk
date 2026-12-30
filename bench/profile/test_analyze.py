from pathlib import Path
import tempfile
import unittest
import analyze


class Checkpoints(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.trace = Path(temp.name) / "requests.csv"
        self.rows = ["2,W,120,99,0,3", "10,R,100,2,0,4", "16,W,110,20,0,2", "15,R,100,30,0,4",
                     "22,W,123,25,0,3", "32,R,120,1,0,1"]
        self.phases = [dict(start=11, end=20, metrics=dict(reads=2, writes=2, read_bytes=32, written_bytes=45)),
                       dict(start=31, end=38, metrics=dict(reads=1, writes=0, read_bytes=1, written_bytes=0))]

    def check(self, rows):
        self.trace.write_text(",".join(analyze.attribute.HEADER) + "\n" + "\n".join(rows) + "\n")
        analyze.reconcile(self.trace, self.phases)

    def test_out_of_order_completions_and_delayed_writes(self):
        self.check(self.rows)

    def test_reject_missing_requests_even_if_command_itself_is_complete(self):
        for i in range(1, len(self.rows)):
            with self.subTest(i=i), self.assertRaises(ValueError):
                self.check(self.rows[:i] + self.rows[i + 1:])

    def test_reject_crossed_counters_duplicate_windows_and_failed_request(self):
        entry = self.phases[0]["metrics"]
        entry["written_bytes"], entry["read_bytes"] = 32, 45
        with self.assertRaises(ValueError):
            self.check(self.rows)
        entry["written_bytes"], entry["read_bytes"] = 45, 32
        with self.assertRaises(ValueError):
            self.check([*self.rows, "40,W,0,1,-1,1"])
        self.phases.append(self.phases[-1])
        with self.assertRaises(ValueError):
            self.check(self.rows)

    def test_reject_uncounted_prefetch_at_start(self):
        self.phases[0]["total_start"] = 2
        with self.assertRaises(ValueError):
            self.check(self.rows)
