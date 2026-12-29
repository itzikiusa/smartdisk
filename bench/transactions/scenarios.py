"""SQLite clients and the byte-for-byte oracle for disposable SmartDisk tests."""
import hashlib
import multiprocessing
import signal
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

MODES = ("wal", "delete")
PRE_COMMIT = ("begin", "spilled", "savepoint", "duplicate", "prepared", "rolled_back")
POST_COMMIT = ("acknowledged", "next_dirty", "checkpoint_race", "checkpointed")
CUTS = PRE_COMMIT + ("commit_race",) + POST_COMMIT
# Last two cuts only apply to WAL. A race can end on either side of the barrier.
DELAYS = (0, 0.00005, 0.00025, 0.001, 0.004)
OWNERS = (0, 1, 2)
WRITES_PER_CLIENT = 4


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def records(seed, owner, revision):
    """A bounded mix of empty, sparse, repetitive, random and overflow BLOBs."""
    tag = f"{seed}:{owner}:{revision}"
    blobs = (hashlib.shake_256(tag.encode()).digest(131073), b"", bytes(32769),
             b"shared" * 11703, b"\x00\xff\x00", bytes(4095), bytes(4096), bytes(4097),
             b"repeated" * 1025, hashlib.shake_256(("x" + tag).encode()).digest(16383))
    return tuple((owner, i, revision, tag + f":{i}", data)
                 for i, data in enumerate(blobs) if i != 5 + revision % 4)


def connect(path, mode, create=False):
    require(mode in MODES, "Invalid journal mode")
    uri = path.as_uri() + ("?mode=rwc" if create else "?mode=rw")
    db = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=20)
    try:
        for name, value in (("foreign_keys", 1), ("fullfsync", 1), ("checkpoint_fullfsync", 1),
                            ("synchronous", 2), ("wal_autocheckpoint", 0)):
            db.execute(f"PRAGMA {name}={value}")
            require(db.execute(f"PRAGMA {name}").fetchone() == (value,), f"Unsupported {name}")
        if create:
            db.execute("PRAGMA page_size=4096")
            db.execute(f"PRAGMA journal_mode={mode}").fetchone()
        require(db.execute("PRAGMA journal_mode").fetchone() == (mode,), "Journal mode changed")
        require(db.execute("PRAGMA page_size").fetchone() == (4096,), "Wrong page size")
        # Force writes into the WAL or hot rollback journal before COMMIT.
        db.execute("PRAGMA cache_size=8")
        db.execute("PRAGMA cache_spill=ON")
        return db
    except BaseException:
        db.close()
        raise


def initialize(path, mode, seed):
    require(not path.exists() and not path.is_symlink(), "Refusing to reuse a database")
    with closing(connect(path, mode, create=True)) as db:
        db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE heads(owner INTEGER PRIMARY KEY, revision INTEGER NOT NULL);
            CREATE TABLE entries(
                owner INTEGER NOT NULL REFERENCES heads(owner),
                item INTEGER NOT NULL, revision INTEGER NOT NULL,
                label TEXT UNIQUE NOT NULL, payload BLOB NOT NULL,
                PRIMARY KEY(owner, item)
            );
            CREATE INDEX entries_by_revision ON entries(revision, owner, item);
        """)
        for owner in OWNERS:
            db.execute("INSERT INTO heads VALUES (?, 0)", (owner,))
            db.executemany("INSERT INTO entries VALUES (?,?,?,?,?)", records(seed, owner, 0))
        db.commit()
    return (0, 0, 0)


def prepare(db, seed, owner, revision, pause=None):
    rows = records(seed, owner, revision)
    db.execute("BEGIN IMMEDIATE")
    if pause:
        pause("begin")
    db.execute("UPDATE heads SET revision=? WHERE owner=?", (revision, owner))
    db.execute("DELETE FROM entries WHERE owner=?", (owner,))
    db.executemany("INSERT INTO entries VALUES (?,?,?,?,?)", rows[:4])
    if pause:
        pause("spilled")
    db.execute("SAVEPOINT candidate")
    db.execute("UPDATE entries SET payload=zeroblob(150001) WHERE owner=? AND item=0", (owner,))
    if pause:
        pause("savepoint")
    db.execute("ROLLBACK TO candidate")
    db.execute("RELEASE candidate")
    try:
        db.execute("INSERT INTO entries VALUES (?,?,?,?,?)", rows[0])
    except sqlite3.IntegrityError as exc:
        require("UNIQUE" in str(exc) and db.in_transaction, "Wrong duplicate key behavior")
    else:
        raise RuntimeError("Duplicate key accepted")
    if pause:
        pause("duplicate")
    db.executemany("INSERT INTO entries VALUES (?,?,?,?,?)", rows[4:])
    if pause:
        pause("prepared")


def crash_client(channel, path, mode, seed, revision, cut):
    """Wait for the parent to kill this single SQLite client while handles are live."""
    def pause(here):
        if cut == here:
            channel.send_bytes(b"ready")
            # A race starts only when the parent releases this gate.
            require(channel.recv_bytes() == b"go" and here.endswith("_race"), "Unexpected gate")

    with closing(connect(path, mode)) as db:
        prepare(db, seed, 0, revision, pause)
        if cut == "rolled_back":
            db.rollback()
            pause(cut)
        pause("commit_race")
        db.commit()
        pause("acknowledged")
        if cut == "next_dirty":
            prepare(db, seed, 0, -revision)
            pause(cut)
        if cut.startswith("checkpoint"):
            pause("checkpoint_race")
            result = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            require(result == (0, 0, 0), f"WAL truncate failed {result}")
            pause("checkpointed")
        require(cut.endswith("_race"), "No crash gate reached")
        channel.send_bytes(b"finished")
        channel.recv_bytes()


def interrupt(path, mode, seed, revision, cut, turn):
    """Spawn without inherited SQLite handles. Never signal a helper or process group."""
    require(cut in CUTS and (mode == "wal" or not cut.startswith("checkpoint")), "Invalid cut")
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    worker = ctx.Process(target=crash_client, args=(child, path, mode, seed, revision, cut))
    worker.start()
    child.close()
    delay = None
    try:
        require(parent.poll(60) and parent.recv_bytes() == b"ready", "Missing client crash gate")
        if cut.endswith("_race"):
            parent.send_bytes(b"go")
            delay = DELAYS[turn % len(DELAYS)]
            if delay:
                time.sleep(delay)
        worker.kill()
        worker.join(30)
        require(worker.exitcode == -signal.SIGKILL, f"Unexpected client exit {worker.exitcode}")
        # Drain acknowledgments even if one was sent just before SIGKILL.
        try:
            message = parent.recv_bytes()
        except (EOFError, ConnectionResetError):
            message = None
        require(message is None or (cut.endswith("_race") and message == b"finished"),
                "Unexpected client acknowledgment")
        sidecar = path.with_name(path.name + ("-wal" if mode == "wal" else "-journal"))
        size = sidecar.stat().st_size if sidecar.exists() else 0
        if cut in ("spilled", "savepoint", "duplicate", "prepared", "next_dirty"):
            require(size > 4096, f"Missing dirty {mode} sidecar at {cut}")
        if mode == "wal" and cut == "acknowledged":
            require(size > 4096, "Committed transaction left no WAL")
        if mode == "delete" and cut == "acknowledged":
            require(not sidecar.exists(), "Journal still present after committed DELETE transaction")
        if cut == "checkpointed":
            require(size == 0, "WAL was not truncated")
        return {"cut": cut, "cut_delay_s": delay, "race_ack": message is not None,
                "sidecar_bytes": size}
    finally:
        if worker.is_alive():
            worker.kill()
            worker.join(30)
        parent.close()
        if not worker.is_alive():
            worker.close()


def allowed_states(before, revision, result):
    after = (revision, *before[1:])
    if result["cut"] in PRE_COMMIT:
        return (before,)
    if result["cut"] == "commit_race" and not result["race_ack"]:
        return before, after
    return (after,)


def verify(path, mode, seed, allowed):
    """The parent derives complete expected values independently of database reads."""
    with closing(connect(path, mode)) as db:
        db.execute("BEGIN")
        require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite integrity failure")
        require(not db.execute("PRAGMA foreign_key_check").fetchall(), "Foreign key violation")
        heads = db.execute("SELECT owner, revision FROM heads ORDER BY owner").fetchall()
        state = next((x for x in allowed if heads == list(enumerate(x))), None)
        require(state is not None, f"Unexpected heads {heads}, expected {allowed}")
        expected = [row for owner in OWNERS for row in records(seed, owner, state[owner])]
        actual = db.execute("SELECT * FROM entries ORDER BY owner, item").fetchall()
        require(len(actual) == len(expected), f"Wrong row count {len(actual)}, expected {len(expected)}")
        for observed, wanted in zip(actual, expected):
            require(observed == wanted, f"Row or BLOB mismatch at owner, item and revision {wanted[:3]}")
        index = db.execute("SELECT revision, owner, item FROM entries INDEXED BY entries_by_revision "
                           "ORDER BY revision, owner, item").fetchall()
        require(index == sorted((r[2], r[0], r[1]) for r in expected), "Index content mismatch")
        db.commit()
    return state, {"records": len(expected), "payload_bytes": sum(len(r[-1]) for r in expected)}


def concurrent_writes(path, mode, seed, before):
    """Two independent writer connections share a database, each updating one owner."""
    gate = Barrier(2, timeout=30)

    def client(owner):
        with closing(connect(path, mode)) as db:
            for i in range(1, WRITES_PER_CLIENT + 1):
                gate.wait()
                revision = before[owner] + i
                prepare(db, seed, owner, revision)
                db.commit()
                actual = db.execute("SELECT * FROM entries WHERE owner=? ORDER BY item", (owner,))
                require(tuple(actual) == records(seed, owner, revision), "Writer lost a committed edit")

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(client, (1, 2)))
    return before[0], before[1] + WRITES_PER_CLIENT, before[2] + WRITES_PER_CLIENT
