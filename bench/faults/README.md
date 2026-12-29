# ImageStore integrity and crash tests

Run from the repository root on macOS with the selected compiler and Xcode command line tools installed.

~~~sh
scripts/build-blood.sh --test
bench/faults/run.sh --smoke
bench/faults/run.sh --stress --seed 7291
scripts/build-rust.sh --test
SMARTDISK_ENGINE=rust bench/faults/run.sh --stress --seed 7291
~~~

The runner links ImageStore with the selected archive, Apple Compression and SQLite. `SMARTDISK_ENGINE` selects `blood` (default) or `rust`. It accepts no image path. Every run creates private temporary files and every crash uses a new database in its own disposable subdirectory. No mount, privileged operation or existing volume is involved.

| Option | Smoke default | Stress default | Meaning |
| --- | ---: | ---: | --- |
| `--seed` | 7291 | 7291 | Unsigned decimal 64-bit seed |
| `--steps` | 48 | 2048 | Random operations per configuration, from 1 to 1,000,000 |
| `--threads` | 1 | 4 | Concurrent writers, from 1 to 4 |
| `--crashes` | 4 | 192 on macOS 26, 288 on 27+ | Separate SIGKILL and recovery trials, from 0 (skip) to 1,000,000 |

Place the mode first, then supply any overrides. The default mode is smoke. Both modes test every supported combination of policy, layout and block size. Smoke samples four crashes in total. To keep every crash stage for every configuration while adjusting the random operations and writer count, leave the stress crash count at its platform default.

~~~sh
bench/faults/run.sh --stress --seed 42 --steps 256 --threads 2
~~~

## Coverage per engine

Each policy uses 4, 8, 16, 32, 64 and 128 KiB blocks with sharing both disabled and enabled. The parent and each new crash writer check that ImageStore supports exactly the expected policies for the running macOS version.

| Configuration IDs | Policies in order | Layout | Systems |
| --- | --- | --- | --- |
| 0–23 | 0 raw, 1 LZ4, 2 LZFSE, 3 LZBITMAP | Direct | macOS 26+ |
| 24–47 | 0 raw, 1 LZ4, 2 LZFSE, 3 LZBITMAP | Shared | macOS 26+ |
| 48–59 | 4 LZMesh, 5 LZRaven | Direct | macOS 27+ |
| 60–71 | 4 LZMesh, 5 LZRaven | Shared | macOS 27+ |

The original 48 configuration IDs keep their seeded edit streams on both systems. Default stress counts for a single engine are deterministic.

| System | Configurations | Random steps | Threaded writes | Crash trials | Trials per kill point | Reopens including crashes |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| macOS 26 | 48 | 98,304 | 99,840 | 192 | 48 | 720 |
| macOS 27+ | 72 | 147,456 | 149,760 | 288 | 72 | 1,080 |

Each of the four writers performs 520 writes per configuration by default. In general, each performs eight plus the integer quotient of steps divided by threads. The runner reopens each configuration three times plus once every 251 random steps and once per crash trial.

Allow several minutes per engine for stress runs. For planning, at 12 MiB/s per core, encoding 1 GiB with LZRaven alone takes about 85 CPU seconds. A one-byte change can re-encode an entire block. The runner has no process timeout. It waits for a marker from the child before timing the interruption, so slower encoding does not reduce coverage or trigger an early kill.

## What a pass means

The expected bytes live in a separate flat array. Cases cover empty images, repeated content, changes to one shared copy, full zero writes, random entropy, partial writes crossing a block boundary, one-byte operations at both ends, and invalid ranges including integer overflow. Every valid write gets a read-back check. Full comparisons run after rejected operations, periodically during edits, and before and after each reopen. The runner checks the stored configuration and calls the public integrity verifier after reopening.

The threaded phase starts all writers together. Each owns separate bytes of the same image and the corresponding reference array. Adjacent ranges meet inside a physical block, so competing partial writes must preserve each other's bytes. Workers interleave sync calls and reads. After all workers finish, the runner compares every byte, compacts the offline database, reopens it, verifies it and compares the whole image again. Use at least two threads to exercise simultaneous callers.

## Crash trials

The parent writes a raw pair of expected images to a separate file and calls F_FULLFSYNC. A fresh child process creates and commits the initial image, then writes the second image in two unaligned pieces below the automatic commit threshold. The parent only signals that child, confirms SIGKILL with waitpid, then reopens the database and compares all bytes against the saved pair.

| Kill point | Required recovered state |
| --- | --- |
| partial, after staging the first piece | Entire initial image |
| before, after staging both pieces but before sync | Entire initial image |
| race, as the child begins sync | Entire initial or entire new image. A received success acknowledgement requires the new image. |
| after, paused after successful sync | Entire new image |

The race varies the delay and checks the pipe for a queued acknowledgement after the child dies. Timing and thread scheduling can vary between runs with identical data. The runner checks that each complete set of four sweeps covers each kill point exactly once per configuration. These tests exercise process termination and SQLite recovery. Power loss, drive firmware failures, kernel panics and mounted filesystem recovery require separate tests.

## Reading the output

Each line on stdout is a JSON object. Require both a zero exit status and a final event of type pass. The start event records the linked engine and archive revision, expected policy and configuration counts, seed, steps, threads and crash trials. Failures on stderr include the seed, configuration ID, phase, writer ID and step or crash trial.

The summary counts verified read calls, valid model writes, rejected API calls, reopens, compared bytes and observed crash outcomes. The writes counter includes lane_writes and excludes setup writes in killed processes. The race_ack counter is a subset of race_post. Compared bytes include repeated checks of the same regions. Use the mounted benchmarks for disk capacity and throughput.
