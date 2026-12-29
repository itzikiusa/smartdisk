# ImageStore integrity and crash tests

Run from the repository root on macOS with the selected compiler and Xcode command line tools installed.

~~~sh
scripts/build-blood.sh --test
bench/faults/run.sh --smoke
bench/faults/run.sh --stress --seed 7291
scripts/build-rust.sh --test
SMARTDISK_ENGINE=rust bench/faults/run.sh --stress --seed 7291
~~~

The runner compiles the public ImageStore API against the selected archive, Apple Compression and SQLite. It accepts no image path. Every run creates private temporary files and every crash uses a new database in its own disposable subdirectory. No mount, privileged operation or existing volume is involved.

| Option | Smoke default | Stress default | Meaning |
| --- | ---: | ---: | --- |
| `--seed` | 7291 | 7291 | Unsigned decimal 64-bit seed |
| `--steps` | 48 | 2048 | Random operations per configuration |
| `--threads` | 1 | 4 | Concurrent writers, from 1 to 4 |
| `--crashes` | 4 | 192 | Separate SIGKILL and recovery trials, 0 skips this phase |

Place the mode first, then supply any overrides. The default mode is smoke. For example, the following command runs all configurations, two concurrent writers and all four crash stages for each configuration.

~~~sh
bench/faults/run.sh --smoke --seed 42 --steps 256 --threads 2 --crashes 192
~~~

## What a pass means

Each run exercises 48 configurations across four codecs, six block sizes from 4 KiB to 128 KiB, and sharing enabled or disabled. The expected bytes live in a separate flat array. Cases cover empty images, repeated content, changes to one shared copy, full zero writes, random entropy, partial writes crossing a block boundary, one-byte operations at both ends, and invalid ranges including integer overflow. Every valid write gets a read-back check. Full comparisons run after rejected operations, periodically during edits, and before and after each reopen. The runner checks the stored configuration and calls the public integrity verifier after reopening.

The threaded phase starts all writers together. Each owns separate bytes of the same image and the corresponding reference array. Adjacent ranges meet inside a physical block, so competing partial writes must preserve each other's bytes. Workers interleave sync calls and reads. After all workers finish, the runner compares every byte, compacts the offline database, reopens it, verifies it and compares the whole image again. Use at least two threads to exercise simultaneous callers.

## Crash trials

The parent writes a raw pair of expected images to a separate file and calls F_FULLFSYNC. A fresh child process creates and commits the initial image, then writes the second image in two unaligned pieces below the automatic commit threshold. The parent only signals that child, confirms SIGKILL with waitpid, then reopens the database and compares all bytes against the saved pair.

| Kill point | Required recovered state |
| --- | --- |
| partial, after staging the first piece | Entire initial image |
| before, after staging both pieces but before sync | Entire initial image |
| race, as the child begins sync | Entire initial or entire new image. A received success acknowledgement requires the new image. |
| after, paused after successful sync | Entire new image |

The race varies the delay and checks the pipe for a queued acknowledgement after the child dies. Timing and thread scheduling can vary between runs with identical data. Every set of 192 consecutive trials from the default start covers all four kill points in every configuration. These tests exercise process termination and SQLite recovery. Power loss, drive firmware failures, kernel panics and mounted filesystem recovery require separate tests.

## Reading the output

Each line on stdout is a JSON object. Require both a zero exit status and a final event of type pass. The start event records the inputs. Failures on stderr include the seed, configuration ID, phase, writer ID and step or crash trial.

The summary counts verified read calls, valid model writes, rejected API calls, reopens, compared bytes and observed crash outcomes. The writes counter includes lane_writes and excludes setup writes in killed processes. The race_ack counter is a subset of race_post. Compared bytes include repeated checks of the same regions. Use the mounted benchmarks for disk capacity and throughput.
