# SQLite I/O fault matrix

This macOS probe exercises the ImageStore C API directly. It never mounts a
volume, starts a helper, or accepts an image path. Each run builds one standalone
test executable inside its own private temporary directory. Only the trial
process installs a fault injector between ImageStore's checked SQLite VFS
and the system VFS. A fresh process reopens the files through the production
path after each trial, including the WAL and shared-memory files if they remain.

From the repository root, build the desired engine first. Blood is the default.

```sh
scripts/build-blood.sh --test
python3 -B bench/iofault/run.py --quick
python3 -B bench/iofault/run.py --extended --details
scripts/build-rust.sh --test
SMARTDISK_ENGINE=rust python3 -B bench/iofault/run.py --extended
```

Skip the build step for a current static library. Each report identifies
the linked engine and revision. Tests run serially within one invocation.

The lightweight runner controls use Python and temporary SQLite fixtures.
They exercise profile selection, coverage of repeated calls, durability rules,
and rejection of raw fallback, missing objects and stale checksums.

```sh
python3 -B -m unittest discover -s bench/iofault -v
```

For a full fault sweep with both engines already built, run each serially.

```sh
SMARTDISK_ENGINE=blood python3 -B bench/iofault/run.py --all-configs --extended --all-offsets
SMARTDISK_ENGINE=rust python3 -B bench/iofault/run.py --all-configs --extended --all-offsets
```

## Base scenario

1. Seed a 64 KiB image with deterministic incompressible bytes, sync, checkpoint
   and close it. Start each trial from a private copy of that same closed seed.
2. Record an uninterrupted run. A single 60 KiB request replaces most of the
   image with duplicate blocks, holes and an incompressible block. One original
   block stays untouched. Sync, checkpoint, compact and read back.
3. Replay one observed call by ordinal. Check its API phase, database or WAL,
   method, offset and length against the control trace. Truncate records the
   requested size in the offset field. Sync records its flags in the length field.
4. Inject exactly one error or terminate the trial process with `_exit(86)`.
   Locks, shared memory and all other I/O continue to use the native VFS.
5. Reopen without the injector, run `sdi_verify` and compare every byte
   against the two complete states. Before sync, only the seed is valid.
   If interrupted inside sync, either whole transaction is possible. A successful
   sync requires the entire new state even if checkpoint or compaction failed.
   A failed sync must also leave sync, read, write and close reporting errors
   on that handle.

| Method | Returned faults | Process termination |
| --- | --- | --- |
| `xRead` | `SQLITE_IOERR_READ`, prefix read with zero-filled tail and `SQLITE_IOERR_SHORT_READ` | Before read |
| `xWrite` | `SQLITE_FULL`, `SQLITE_IOERR_WRITE` before or after writing half the bytes | Before write or after a real half write |
| `xSync` | `SQLITE_IOERR_FSYNC` | Before or immediately after real sync |
| `xTruncate` | `SQLITE_IOERR_TRUNCATE` | Before truncate |

## Extended scenarios

`--extended` adds both of the following to the base matrix. To repeat just
one scenario with all applicable configurations and offsets, run these
commands individually.

```sh
python3 -B bench/iofault/run.py --scenario packed --all-configs --all-offsets
python3 -B bench/iofault/run.py --scenario recovery --all-configs --all-offsets
```

**Packed rows.** Eight unique compressed blocks share a SQLite leaf page.
The probe checks the actual stored payload lengths, cell offsets and page
contents. It evicts the connection's pager cache with
`SQLITE_FCNTL_RESET_CACHE` before a 173-byte partial overwrite of slot 6.
The trace must show a physical read of the leaf during that write, including
the objects table when sharing is enabled. The `tail-read` injection reads
all but the final 16 bytes of a page and reports `SQLITE_IOERR_SHORT_READ`.
This can leave slot 6 readable while damaging untouched slot 0. The verifier
checks the full image and indexes, including neighbors outside the write.
The raw policy is excluded because it cannot create the compressed fixture.

**WAL recovery.** A separate writer syncs two transactions, spills dirty
pages from a third with `sqlite3_db_cacheflush`, then exits without closing.
The runner checks WAL growth and commit markers after each stage. Every
trial starts with private copies of the database and WAL, omitting the dead
writer's shared-memory index. The opener must reread both committed frames
and the uncommitted tail. The probe interrupts index reconstruction, reads
and checkpointing. The only acceptable recovery state, labeled `old`, is
the exact image after the second sync. This scenario also covers raw records.

## Coverage and results

The default tests direct LZ4 and shared LZFSE. `--all-configs` exercises
each available policy with both direct and shared storage. The native probe
checks ImageStore's codec support against the running macOS version.
LZMesh and LZRaven require macOS 27 or later.

| Host | Policies | Base | Packed | Recovery | All profiles |
| --- | --- | ---: | ---: | ---: | ---: |
| macOS 26 | Raw (0), LZ4 (1), LZFSE (2), LZBitmap (3) | 8 | 6 | 8 | 22 |
| macOS 27+ | Policies 0–3 plus LZMesh (4) and LZRaven (5) | 12 | 10 | 12 | 34 |

Each uninterrupted control checks the stored policy, layout and block size.
It examines the first two repeated slots in the base scenario and all eight
populated slots in the other scenarios. Compressed records must contain
a nonempty codec stream followed by the expected decoded SHA-256, totaling
less than 4 KiB. Raw records must equal their original bytes. The JSON
fields `available_codecs` and `control_encoding` report host support and
the number of checked slots, compressed slots and largest checked payload.
Slot counts include repeated references to a shared object.

The default sampling selects the first and last
call for each phase, file and method, plus the first full-page write in each
group. `--quick` selects the first call in each group. Both sampling modes
always include the packed leaf reads and the final frame of each WAL stage
in their respective scenarios. `--all-offsets` selects every recorded call,
including repeated offsets. Injection counts depend on the actual SQLite
trace. `--details` adds exact call coordinates, API results and recovered
state for successful trials. The runner reuses one seed per profile, runs
one disposable trial at a time and omits successful case details by default.

Standard output contains a JSON report. `ok` requires every configuration and
trial to pass, including the required methods on both files in the control
trace. Recovery uses the existing WAL and need not issue a new WAL write.
An unexpected trace, process exit, missing coverage or failed verification
returns a nonzero exit code. `completed` counts cases where SQLite tolerated
the injected error and all API calls succeeded with the correct recovered
bytes. `error` counts cases with an observed API failure. `abrupt` counts
intentional process exits. Control runs are excluded from case totals.

`--keep-failures` preserves synthetic failed cases in a private temporary
directory named in `retained_failures`. Each case has an `interrupted` copy
and a separate `reopen` copy used by the verifier. By default temporary
artifacts are removed at the end of each case.

Process exit leaves the operating system's page cache intact. These checks
exercise SQLite recovery and ImageStore acknowledgement behavior. They cannot
establish durability under a power cut or media failure.
