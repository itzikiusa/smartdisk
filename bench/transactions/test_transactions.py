"""Serial native checks for the crash harness, without a volume helper or mount."""
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import scenarios as sql


class Transactions(unittest.TestCase):
    def setUp(self):
        parent = tempfile.TemporaryDirectory()
        self.addCleanup(parent.cleanup)
        self.root = Path(parent.name).resolve()
        self.seed = 193
        self.path = self.root / "test.sqlite"

    def test_lost_commit_and_mixed_results_fail(self):
        state = sql.initialize(self.path, "wal", self.seed)
        old = sql.allowed_states(state, 1, {"cut": "prepared"})
        any_complete = sql.allowed_states(state, 1, {"cut": "commit_race", "race_ack": False})
        for case in ({"cut": "acknowledged"}, {"cut": "commit_race", "race_ack": True},
                     {"cut": "checkpoint_race", "race_ack": False}):
            with self.assertRaisesRegex(RuntimeError, "heads"):
                sql.verify(self.path, "wal", self.seed, sql.allowed_states(state, 1, case))
        with closing(sql.connect(self.path, "wal")) as db:
            db.execute("UPDATE heads SET revision=1 WHERE owner=0")
            with self.assertRaisesRegex(RuntimeError, "heads"):
                sql.verify(self.path, "wal", self.seed, old)
            with self.assertRaisesRegex(RuntimeError, "Row or BLOB"):
                sql.verify(self.path, "wal", self.seed, any_complete)

    def test_same_size_damage_and_missing_rows_fail(self):
        before = sql.initialize(self.path, "delete", self.seed)
        with closing(sql.connect(self.path, "delete")) as db:
            db.execute("UPDATE entries SET payload=zeroblob(length(payload)) WHERE item=0")
            with self.assertRaisesRegex(RuntimeError, "BLOB"):
                sql.verify(self.path, "delete", self.seed, (before,))
            db.execute("DELETE FROM entries WHERE item=0")
            with self.assertRaisesRegex(RuntimeError, "count"):
                sql.verify(self.path, "delete", self.seed, (before,))

    def test_wrong_database_and_mode_fail(self):
        state = sql.initialize(self.path, "wal", self.seed)
        with self.assertRaisesRegex(RuntimeError, "reuse"):
            sql.initialize(self.path, "delete", self.seed)
        with self.assertRaisesRegex(RuntimeError, "Journal mode"):
            sql.verify(self.path, "delete", self.seed, (state,))
        missing = self.root / "missing.sqlite"
        with self.assertRaises(sql.sqlite3.OperationalError):
            sql.verify(missing, "wal", self.seed, (state,))
        self.assertFalse(missing.exists())

    def test_every_client_cut(self):
        for mode in sql.MODES:
            path = self.root / (mode + ".sqlite")
            state = sql.initialize(path, mode, self.seed)
            for step, cut in enumerate(sql.CUTS, 1):
                if mode == "delete" and cut.startswith("checkpoint"):
                    continue
                with self.subTest(mode=mode, cut=cut):
                    result = sql.interrupt(path, mode, self.seed, step, cut, 0)
                    states = sql.allowed_states(state, step, result)
                    state, report = sql.verify(path, mode, self.seed, states)
                    self.assertGreater(report["payload_bytes"], 700000)
                    self.assertEqual(report["records"], 27)


if __name__ == "__main__":
    unittest.main()
