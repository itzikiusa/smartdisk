# SmartDisk block engine

Blood processes virtual image reads and writes in memory. The native host supplies storage and transaction callbacks. The engine has no filesystem permissions and calls Apple's Compression library and CommonCrypto through an explicit FFI allowlist. The pre-alpha compiler is pinned to [Blood 0.0.26](https://github.com/anomalyco/blood/releases/tag/v0.0.26) for reproducibility.

From the repository root, point `BLOOD` to the compiler executable if the script cannot locate it. The compiler and its standard library must stay together.

```sh
scripts/build-blood.sh --test
Blood/tests/throughput.sh .build/blood/libsmartblocks.a
```

The build script emits `.build/blood/libsmartblocks.a` and the compiler-generated header `.build/blood/smartblocks.h`. The host links this archive with `-lcompression`. The test command checks the package, runs unit tests, then links a standalone C model. It exercises the original four policies at all six block sizes from native worker threads, including unaligned edits, end-of-image bounds, invalid records and failing callbacks. On macOS 27 or later it also covers LZMesh and LZRaven at all six sizes with the same edit and fault counts. Every OS runs the simulated unavailable-codec checks. The Rust build script also runs this C model with its own archive when invoked with `--test`. Both engines are checked with request-owned and reusable buffers. They check scratch alignment, inject incorrect bytes and decoder failures, and alter each checksum byte. Rejected reads must leave the destination unchanged for that block. Failed partial writes must preserve the stored block. Run [the offline integrity and crash tests](../bench/faults/README.md) to check the persistent store.

## SmartDisk/3 record format

Each volume fixes its block size and codec at creation. Block size must be a power of two between 4 KiB and 128 KiB. Capacity must be a positive multiple of the block size.

| Policy | Encoding for shorter records |
| --- | --- |
| 0 | Raw control. Short nonempty records are invalid. |
| 1 | Apple framed LZ4 |
| 2 | LZFSE |
| 3 | LZBITMAP |
| 4 | LZMESH, macOS 27 or later |
| 5 | LZRAVEN, macOS 27 or later |

An image created with either new codec needs a compatible Mac to read it, including during recovery. The engine rejects requests when the host lacks the selected codec. It never substitutes another codec for stored data.

A missing block reads as zero. A record exactly one block long holds the original bytes. A compressed record contains the encoded stream followed by exactly 32 binary bytes from CommonCrypto's SHA-256 of the complete original block. Compressed records must be longer than 32 bytes and shorter than the block size. The host selects the format version and checks stored payload integrity before decoding.

The encoder gets a full block of output capacity. If the stream and checksum together would be as large as the input or larger, Blood stores the original bytes. Otherwise it decodes the stream into a separate buffer and compares every byte with the source before appending the checksum directly to the packed record. A spare byte of output space catches streams that would have been clipped to fit.

On reads and partial overwrites, Blood decodes the stream prefix, requires exactly one block of output, hashes that block and compares the result with the trailing checksum. It verifies the entire block before using even one byte. The checksum detects accidental changes to decoded data, including a decoder returning the correct length with incorrect content. The previous format lacks this trailer and must be handled separately by the host.

## Native interface

All four image entry points return 1 on success and 0 on failure. A failed operation may have processed a prefix. Discard failed read output and roll back failed writes. The host serializes calls, supplies a nonzero context, and owns flush and recovery. Each callback must finish before returning and must never retain a pointer into a borrowed buffer.

The mounted path uses `sd_image_read_reuse` and `sd_image_write_reuse`. It borrows a 16-byte aligned codec workspace, one packed block, a plain block with a spare byte and, for writes, a separate verification block with a spare byte. The host allocates this memory once per open image. For compressed policies, the workspace must hold at least 32 bytes and meet Apple's encoder and decoder scratch requirements. After decoding, Blood reuses its first 32 bytes to calculate the checksum. The original allocating APIs remain available for measuring how buffer lifetime affects performance. Both use the same loops. See the [common ABI](../Sources/ImageStore/SmartBlocksABI.h) and [host buffers](../Sources/ImageStore/EngineBuffers.h).

- `sd_policy_available(policy)` returns 1 when the running OS supports that codec and 0 otherwise. The engine only queries it for LZMESH and LZRAVEN, before any codec operations or block callbacks.
- `sd_fetch_block(context, slot, dst, size)` returns the number of stored bytes, zero for a hole, or a negative value for an error.
- `sd_store_block(context, slot, src, length)` returns 1 on success. A zero length requests removal of a block. All other return values mean failure.
- `sd_store_original(context, slot, src, length)` accepts only a full block when a **new** encoding fails verification. It records the fallback and uses the same checksummed raw storage as an incompressible block. It returns 1 on success. Failing to store these bytes fails the write. A rejected read of a prior record cannot enter this path.

The macOS static library generated by Blood 0.0.26 attaches a native thread on its first arena allocation and registers a thread-exit hook. The ABI tests start fresh pthreads and exercise that automatic path. If a call returns zero, the host may inspect `blood_last_trap_code()` immediately on the calling thread to distinguish a runtime trap from an ordinary rejected request.

## Measuring codec cost

The throughput harness reads up to the first 4 MiB of the supplied file, rounded down to a multiple of 128 KiB. It needs at least one full chunk. Each JSON line records one measured round. The standalone timing matrix keeps the four original policies for comparability. For each block size and codec it warms up, then runs three rounds of 128 KiB sequential requests and 64 scattered 4 KiB edits. It validates reconstructed bytes and checks the stored record format outside the timed sections. The `payload_bytes` count already includes `digest_bytes`.

These timings include Blood dispatch, codec processing, the checksum of the uncompressed data and in-memory backing callbacks. They exclude disk persistence, host storage checksums and metadata, transport and filesystem costs. Use [the paired harness](../bench/engines/README.md) for Rust comparisons and the mounted benchmarks for end-to-end performance and disk space.
