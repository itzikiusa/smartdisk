# Interpreting the storage experiments

The [comparison](../report/) separates the application, test-only helpers and the native control. The large-file tests isolate time spent replacing a file. They cannot predict an edit's total time in Cargo. An edit can compile in parallel with I/O, create several files and read unrelated dependencies.

## Controls

The original build timings use the project and storage revision in the report. The rewrite experiments instead rebuild the controls from the host at `814e879` with the same Rust archive as the other rewrite candidates. This gives every candidate the new-encoding fallback and the same integrity checks. The archive digest identifies the engine library. Two helpers with different transport or scheduling options can therefore share that digest.

The transfer experiments change the maximum NFS request size, read-ahead count, number of codec workers and SQLite write-ahead log settings. Unless a row says otherwise, the experiment specifies 4,096 frames for automatic checkpointing, a 16 MiB journal size limit and the original durability barriers. The journal size setting controls space retained after a reset. An active journal can grow past it. A setting of one read ahead means one transfer, so its byte budget depends on the requested read size.

Each group starts from a fixed artifact. Its first trial runs in table order and its second in reverse order. The native control uses the same driver on APFS. Each entry gets a fresh volume per trial. Time ranges include every measured replacement, including temporary changes in host load. The first write and subsequent replacements are reported separately. A few fast or slow runs can move the median. Compare alternatives inside the same group and confirm a choice on a full compiler workload.

## What changed in each experiment

| Label | Work tried in the private helper | Cost to watch |
| --- | --- | --- |
| Lanes | One compression workspace per worker. The caller stores blocks in slot order after joining the workers. | More scratch memory and competition with the compiler |
| Edges | The owner reads and validates the first and last partial blocks, merges the input and submits them with whole blocks. The original path handles partial blocks serially. | Staging space and extra work on small I/O |
| Hash worker | On a fresh transaction ID with at least 256 KiB of data, one extra worker computes the transport retry digest while the store processes the write. A reused ID still requires a full digest comparison first. | One extra worker beyond the indicated codec lanes |
| Dynamic | Workers claim successive blocks from the current request as they finish. A temporary payload area keeps their compressed results until the owner saves them in order. | Around 1 MiB of additional buffers and coordination between workers |
| Shared hash | The transport digest becomes one job on the same workers as compression. A synchronous path completes it when no work is dispatched. | A long checksum can delay part of a request |
| Index | A 2 MiB lookup table suggests a previous block using a sample every 512 bytes. A match requires reading the current record, checking its integrity and comparing every original byte with the new input. | Extra lookups when a duplicate is absent or unaligned |

The work distribution groups use 1 MiB transfers and one read ahead, except for the 256 KiB control. Each variant uses the same compiler-independent input. Test-only alternatives can have up to eight workers in isolation. The installed helper leaves room for compiler jobs. A successful response requires completed verification, SQLite saves and any barrier requested by the client. A transport retry digest covers the request. Payload integrity checks protect the stored and decoded data independently.

## Reading a file while it stays compressed

The [live read test](../live_read/) reopens a mapped file and touches 4,096 scattered 16 KiB regions. The initial mixed run then scans all the bytes twice. The confirmation group adds a separate fresh mount for a full scan before any scattered access. Native APFS uses a fresh open. The OS can still cache data across opens. None of the tests purge system memory.

Read transfer changes are also checked with the same artifact rewrite. A smaller read request can change how the OS splits unrelated writes. The read settings groups keep 1 MiB writes and compare each read setting with six timed replacements. The application requests 512 KiB reads, one read ahead and 1 MiB writes. The numbers in the [whole-command experiment](../real/COMMANDS.md) include the compiler's own work and the launcher's automatic checks.

## What the application uses

The application uses four workers with dynamic scheduling, staged partial blocks and a shared checksum job. Images using deduplication also get the optional in-memory index. The owner validates the slot seal and allocation first. A worker checks the current stored digest and invokes the selected engine's regular decoder, including its decoded checksum. Reuse requires a byte comparison with the entire new block. Damage aborts the request. A legitimate mismatch goes through the normal encoder. The SQLite savepoint and synchronization rules stay the same on either path.

The application comparison uses a four-decoder control with matching transfer sizes. Each new helper counts candidates checked and exact matches. These are rates of work avoided during a write, including attempts rolled back later. A volume's offline verification separately measures deduplication savings on disk.
