"""Repeatable local data fixtures. Call a plan twice with fresh scratch paths."""
import json
import os
import random
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from time import perf_counter_ns


class VerificationError(Exception):
    """A filesystem returned an unexpected result."""


def require(condition, message):
    if not condition:
        raise VerificationError(message)


@contextmanager
def timed(times, phase):
    start = perf_counter_ns()
    try:
        yield
    finally:
        times[phase] = times.get(phase, 0) + perf_counter_ns() - start


def development(seed, quick):
    rng = random.Random(seed)
    contents = {}
    # Include multiple files crossing a 128 KiB compression block boundary.
    for i in range(64 if quick else 1024):
        relative = f"src/module_{i // 16:03}/rules_{i:04}.rs"
        parts = [f"// Rules for component {i}\n"]
        for j in range(1800 if i % 256 == 0 else rng.randint(5, 85)):
            value = rng.randint(10, 99999)
            parts.append(
                f"pub fn normalize_{j}(input: i32) -> i32 {{\n"
                f"    (input + {value}).clamp(0, {value * 2})\n}}\n\n"
            )
        contents[relative] = "".join(parts).encode()
    paths = sorted(contents)
    directories = sorted({path.rsplit("/", 1)[0] for path in paths})
    reads = [(name, rng.randrange(len(contents[name])))
             for name in rng.choices(paths, k=128 if quick else 2048)]
    replacements = {p: b"// Updated module\n" + contents[p] for p in paths[2::10]}
    patches = {}
    for p in paths[::10]:
        position = 131070 if len(contents[p]) > 131080 else len(contents[p]) // 2
        patches[p] = position
    final = {**contents, **replacements}
    for p, offset in patches.items():
        final[p] = contents[p][:offset] + b"1234" + contents[p][offset + 4:]

    def run(root, times):
        with timed(times, "create"):
            (root / "src").mkdir()
            for relative in directories:
                (root / relative).mkdir()
            for relative, data in contents.items():
                (root / relative).write_bytes(data)

        with timed(times, "metadata"):
            sizes = {}
            for directory in directories:
                with os.scandir(root / directory) as entries:
                    for entry in entries:
                        sizes[directory + "/" + entry.name] = entry.stat(follow_symlinks=False).st_size
        require(sizes == {p: len(b) for p, b in contents.items()}, "Source directory or size mismatch")

        with timed(times, "random_read"):
            observed = []
            for relative, offset in reads:
                with (root / relative).open("rb") as handle:
                    handle.seek(offset)
                    observed.append(handle.read(4096))
        require(observed == [contents[p][o:o + 4096] for p, o in reads], "Source random read mismatch")

        with timed(times, "atomic_save"):
            for relative, payload in replacements.items():
                target = root / relative
                scratch = target.with_name("." + target.name)
                with scratch.open("xb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(scratch, target)
        with timed(times, "patch"):
            for relative, position in patches.items():
                with (root / relative).open("r+b") as handle:
                    handle.seek(position)
                    handle.write(b"1234")
                    handle.flush()
                    os.fsync(handle.fileno())
        for relative, expected in final.items():
            require((root / relative).read_bytes() == expected, f"Source mismatch after edit in {relative}")
        return dict(source_files=len(paths), atomic_saves=len(replacements),
                    patches=len(patches), random_reads=len(reads))
    return run


def event(rng, number):
    return json.dumps({
        "ts": 1767225600000 + number * 17,
        "request": f"{rng.getrandbits(128):032x}",
        "service": rng.choice(["search", "catalog", "gateway", "sync"]),
        "method": rng.choice(["GET", "PUT", "PATCH"]),
        "route": f"/v2/items/{rng.randrange(20000)}",
        "status": rng.choice([200, 200, 204, 404, 429, 503]),
        "elapsed_us": rng.randrange(10000),
        "message": "Request completed",
    }, separators=(",", ":"))


def logs(seed, quick):
    rng = random.Random(seed)
    batches = 4 if quick else 48
    rotations = 1 if quick else 4
    lines = 128
    segments = []
    for i in range(rotations + 1):
        parts = []
        for j in range(batches):
            start = (i * batches + j) * lines
            parts.append("".join(event(rng, start + k) + "\n" for k in range(lines)).encode())
        segments.append(parts)

    def run(root, times):
        def name(version):
            return root / ("service.log" if version == 0 else f"service.log.{version}")

        for generation, segment in enumerate(segments):
            if generation:
                with timed(times, "rotate"):
                    for version in reversed(range(generation)):
                        os.replace(name(version), name(version + 1))
            with timed(times, "append_fsync"):
                for i in range(0, len(segment), 4):
                    with name(0).open("ab") as handle:
                        handle.writelines(segment[i:i + 4])
                        handle.flush()
                        os.fsync(handle.fileno())
        with timed(times, "tail_read"):
            with name(0).open("rb") as handle:
                handle.seek(-4096, os.SEEK_END)
                tail = handle.read()
        require(tail == segments[-1][-1][-4096:], "Tail read mismatch")
        for version, expected in enumerate(reversed(segments)):
            require(name(version).read_bytes() == b"".join(expected), f"Rotated log {version} mismatch")
        return dict(rotations=rotations, lines=len(segments) * batches * lines,
                    flushes=len(segments) * (batches // 4))
    return run


# Test a different process. Two handles in the same process can share SQLite's
# own locks even on a filesystem missing interprocess lock support.
LOCK_PROBE = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], uri=True, timeout=0, isolation_level=None)
row = db.execute('SELECT body FROM events WHERE id=0').fetchone()
try:
    db.execute('BEGIN IMMEDIATE')
except sqlite3.OperationalError as exc:
    busy = getattr(exc, 'sqlite_errorcode', None) == getattr(sqlite3, 'SQLITE_BUSY', 5)
    if not busy and str(exc) != 'database is locked':
        raise
    print(row[0])
else:
    db.rollback()
    sys.exit('Second writer acquired the lock')
finally:
    db.close()
"""


def verify_isolation(db, uri, expected):
    db.execute("BEGIN IMMEDIATE")
    db.execute("UPDATE events SET body='uncommitted' WHERE id=0")
    try:
        child = subprocess.run([sys.executable, "-I", "-B", "-c", LOCK_PROBE, uri],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        require(child.returncode == 0, "SQLite lock probe failed. " + child.stderr.strip())
        require(child.stdout.strip() == expected, "SQLite reader observed an uncommitted edit")
    finally:
        db.rollback()
    require(db.execute("SELECT body FROM events WHERE id=0").fetchone() == (expected,),
            "SQLite rollback did not restore the row")


@contextmanager
def connection(target, times, phase, *, uri=False):
    with timed(times, phase):
        db = sqlite3.connect(target, timeout=0, isolation_level=None, uri=uri)
    try:
        yield db
    finally:
        with timed(times, "close"):
            db.close()


def database(seed, quick, mode):
    rng = random.Random(seed)
    count = 4 if quick else 32
    batch_size = 128 if quick else 256
    rows = [(i, rng.randrange(512), event(rng, i)) for i in range(batch_size * count)]
    updates = [(event(rng, i + len(rows)), i) for i in range(5, len(rows), 8)]
    expected = rows.copy()
    for body, i in updates:
        expected[i] = i, rows[i][1], body
    lookups = rng.choices(range(len(rows)), k=128 if quick else 1024)

    def run(root, times):
        path = root / "events.sqlite"
        uri = path.as_uri() + "?mode=rw"
        with connection(str(path), times, "initialize") as db:
            with timed(times, "initialize"):
                active = db.execute(f"PRAGMA journal_mode={mode}").fetchone()[0]
                require(active.lower() == mode, f"SQLite requested {mode}, received {active}")
                db.execute("PRAGMA synchronous=FULL")
                require(db.execute("PRAGMA synchronous").fetchone() == (2,), "SQLite synchronous mode changed")
                db.execute("PRAGMA temp_store=MEMORY")
                if mode == "wal":
                    db.execute("PRAGMA wal_autocheckpoint=0")
                db.execute("CREATE TABLE events(id INTEGER PRIMARY KEY, user_id INTEGER, body TEXT)")
                db.execute("CREATE INDEX events_by_user ON events(user_id)")
            with timed(times, "insert_commit"):
                for start in range(0, len(rows), batch_size):
                    db.execute("BEGIN IMMEDIATE")
                    db.executemany("INSERT INTO events VALUES (?,?,?)", rows[start:start + batch_size])
                    db.commit()
            with timed(times, "update_commit"):
                for start in range(0, len(updates), batch_size):
                    db.execute("BEGIN IMMEDIATE")
                    db.executemany("UPDATE events SET body=? WHERE id=?", updates[start:start + batch_size])
                    db.commit()
            verify_isolation(db, uri, expected[0][2])
            wal_bytes = 0
            if mode == "wal":
                wal_bytes = path.with_name(path.name + "-wal").stat().st_size
                require(wal_bytes > 0, "SQLite left no WAL before checkpoint")
                with timed(times, "checkpoint"):
                    result = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                require(result == (0, 0, 0), f"SQLite failed to truncate WAL. Result {result}")
        with connection(uri, times, "reopen", uri=True) as reopened:
            with timed(times, "reopen"):
                require(reopened.execute("PRAGMA journal_mode").fetchone()[0] == mode,
                        "SQLite mode changed after closing")
            with timed(times, "random_read"):
                observed = [reopened.execute("SELECT * FROM events WHERE id=?", (i,)).fetchone()
                            for i in lookups]
            require(observed == [expected[i] for i in lookups], "SQLite indexed reads differ after reopen")
            checks = list(reopened.execute("PRAGMA integrity_check"))
            require(checks == [("ok",)], f"SQLite integrity_check failed. First result {checks[:1]}")
            actual = list(reopened.execute("SELECT * FROM events ORDER BY id"))
            require(actual == expected, "SQLite table content differs after reopen")
        return dict(journal_mode=mode, rows=len(rows), updates=len(updates),
                    insert_transactions=count, random_reads=len(lookups), integrity="ok",
                    wal_before_checkpoint_bytes=wal_bytes, isolated_reader=True, blocked_second_writer=True)
    return run


def make_workload(name, seed, quick):
    if name == "development":
        return development(seed, quick)
    if name == "logs":
        return logs(seed, quick)
    if name in ("wal", "delete"):
        return database(seed, quick, name)
    raise ValueError(f"Unknown workload {name}")
