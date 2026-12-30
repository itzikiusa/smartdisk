import io
import unittest

import barriers


def stream(*rows):
    return io.StringIO(",".join(barriers.HEADER) + "\n" + "\n".join(rows) + "\n")


COMMIT = "100,commit,other,auto,160,0,100,0,100"
WAL = "110,sync,wal,auto,160,0,40,3,100"
MAIN = "160,sync,main,auto,160,0,22,3,100"


def data():
    return dict(verified=True, phases=[
        dict(phase="edit-0", first_commit=0, verified=True, checkpoint_start=20, checkpoint_end=400,
             metrics=dict(errors=0, commits=2, commit_ns=170, written_bytes=224))])


class CommitTests(unittest.TestCase):
    def test_join_uses_commit_id_and_excludes_standalone_vfs_calls(self):
        events = stream("50,sync,wal,other,0,0,1,3,0", MAIN, WAL, COMMIT,
                        "230,commit,other,sync,0,0,24,0,230",
                        "275,sync,wal,sync,64,0,25,3,270", "270,commit,other,sync,64,0,60,0,270")
        phase, = barriers.report(events, data())["phases"]
        self.assertEqual(phase["totals"], dict(commits=2, dirty_bytes=224, commit_ns=160, median_ns=80,
                         p95_ns=100, syncs=3, sync_ns=87, by_file_ns=dict(wal=65, main=22, other=0)))
        self.assertEqual(phase["by_source"]["auto"]["sync_ns"], 62)
        self.assertEqual(phase["by_source"]["sync"]["dirty_bytes"], 64)

    def test_reject_inconsistent_records(self):
        for rows in ((WAL,), (COMMIT, COMMIT), (COMMIT, WAL, WAL),
                     (COMMIT, MAIN.replace("160,sync", "180,sync")),
                     (COMMIT, WAL.replace("auto", "sync")),
                     (COMMIT, WAL.replace("160", "32")),
                     (COMMIT, WAL.replace("wal", "unknown")),
                     (COMMIT.replace(",0,100,", ",1,100,"),), ("100,commit",)):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                barriers.read(stream(*rows))

    def test_require_agreement_with_independent_counters_and_time_interval(self):
        for field, value in [("commits", 1), ("errors", 1), ("commit_ns", 155),
                             ("written_bytes", 192), ("commits", 3), ("checkpoint_end", 329)]:
            sample = data()
            phase = sample["phases"][0]
            (phase if field in phase else phase["metrics"])[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                barriers.report(stream(COMMIT, "270,commit,other,sync,64,0,60,0,270"), sample)
