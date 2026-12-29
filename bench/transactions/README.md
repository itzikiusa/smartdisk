# SQLite process crash recovery

This is a destructive test of newly created fixtures only. Run it from the project root with Python 3.9 or later on macOS. Use an existing local scratch parent with free space for a new 8 GiB logical SmartDisk store. The helper must support the databases extension.

```sh
python3 -B bench/transactions/test_transactions.py -v
python3 -B bench/transactions/verify.py \
  --tool .build/SmartDisk-Blood.app/Contents/MacOS/smartdisk-volume \
  --scratch "$TMPDIR" --rounds 10 --seed 193
```

The first command exercises the oracle and each crash gate against ordinary local SQLite files. The second runs the mounted integration checks. It makes a fresh private directory and prints that path to standard error. The directory retains the detached store and a host-side `events.jsonl` file with the seed, each armed gate, verification results and the final report. JSON on standard output summarizes the run. Any failure returns a nonzero exit status. If an eject fails, keep the directory intact until the helper has safely released the volume.

## What a pass establishes

- Each round kills 11 WAL clients and 9 DELETE clients. Only the individually spawned SQLite child receives SIGKILL. The storage helper and operating system stay running.
- Each transaction rewrites one group of related rows, including empty, repeated and high-entropy BLOBs up to 131,073 bytes. The database uses 4 KiB pages, a small cache to induce spills, synchronous FULL, fullfsync and checkpoint_fullfsync. The test checks the actual pragma values and checks for dirty sidecars before reopening.
- Interruptions occur after BEGIN, dirty writes, a savepoint edit, a duplicate key rejection, preparation, explicit rollback, an acknowledged COMMIT and a subsequent dirty transaction. Additional gates race COMMIT and, for WAL, TRUNCATE checkpointing. The last WAL gate kills the client after a successful checkpoint.
- Before COMMIT, only the exact previous state is acceptable. After the acknowledgment, only the exact new state is acceptable. For a COMMIT race without an acknowledgment, the complete old or complete new state is acceptable. The parent drains acknowledgments after each kill. Requested gate delays cycle between zero and 4 ms. Scheduling varies, so the race counters describe observed outcomes and cannot establish an exact instruction where the process stopped.
- For each recovery, the parent reconstructs every expected record from the seed, owner and permitted revision. It compares all columns and payload bytes, checks a secondary index and requires clean SQLite integrity and foreign key checks. Native negative controls test missing rows, same-size payload damage, a lost acknowledgment and mixed revisions.
- In the first round the two prepared databases and then the two committed databases each cross a clean eject, complete image verification and remount before any SQLite recovery. Each round also runs two competing writer connections per mode, four commits each, and a volume checkpoint. A final remount and fresh read of both databases precede a final eject and image verification.

A ten-round pass therefore covers 200 interrupted clients, 160 concurrent writer commits, 224 full database comparisons and four offline image verifications. The process crash tests do not simulate power loss, a failed storage helper or broken hardware. Passing them provides evidence for the tested operations and host only.
