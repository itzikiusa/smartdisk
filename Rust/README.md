# SmartDisk Rust block engine

The Rust and [Blood](../Blood/README.md) libraries implement the same [C interface](../Sources/ImageStore/SmartBlocksABI.h). Either library can read the same stored records. The Swift app and C host provide the volume, transport, stored-record checksums, transactions, block sharing and recovery.

## Build on macOS

The paired build uses Rust 1.100.0 and the macOS SDK. Select an installed compiler with `RUSTUP_TOOLCHAIN` or `PATH`. The script checks its version and keeps Cargo output in this checkout. The engine uses the standard library, Apple Compression and CommonCrypto, with no third-party crates.

From the repository root run

```sh
scripts/build-rust.sh --test
```

This checks formatting and Clippy, runs unit tests, builds the release archive at `.build/rust/libsmartblocks.a`, and links the same [C ABI probe](../Blood/tests/abi.c) used by Blood. That probe checks the actual callbacks, thread entry, random transfers, sparse holes, corrupt records, and injected decode errors. Omit `--test` for a release archive only. Link one engine at a time.

## Request contract

The host supplies `int32_t sd_policy_available(uint32_t policy)`. The engine calls it only for LZMESH (policy 4) and LZRAVEN (policy 5), which require macOS 27 or later. Only a return value of 1 enables the requested codec. Every entry point rejects an unavailable or unknown policy before accessing storage, even for an empty request. Raw (0), LZ4 (1), LZFSE (2) and LZBITMAP (3) use their existing paths.

Standalone Rust tests simulate both availability results without sending new codec identifiers to an older OS. The C ABI probe uses the host runtime check for real codec operations.

The host owns a nonzero context, serializes its requests, keeps each input immutable and each output exclusive, and releases no buffer before a call finishes. The callbacks borrow pointers for the duration of one call. A return value of 1 denotes success. After a failure, discard the entire read destination or roll back the entire write transaction, including any already processed prefix. The Rust boundary catches unwinding panics and returns 0. Process termination and invalid native pointers cannot be recovered this way.

SmartDisk/3 supports block sizes from 4 to 128 KiB in powers of two. A compressed record contains the encoded stream followed by 32 bytes of SHA-256 over the full original block. The engine stores it only when this complete record is shorter than the block. Full-length records are raw and empty records denote holes.

On a compressed write, the engine decodes the stream, compares every byte with the original and appends the digest. Reads and partial writes decode only the stream, require exactly one block of output, and verify the result against the saved digest before using it. A spare output byte detects oversized streams. The digest uses a fixed stack buffer in both modes. These checks detect accidental corruption and codec errors. They do not protect against intentional replacement of both the data and its checksum.

Both memory modes share a transfer loop. The original `sd_image_read` and `sd_image_write` allocate temporary vectors once per nonempty call. The `_reuse` variants borrow initialized, mutually disjoint buffers from the host. A successful reuse request allocates no Rust vectors. The calling host, transport and database have their own memory costs.

| Borrowed buffer | Required bytes |
| --- | --- |
| Workspace | At least 16 bytes for raw or 32 for compression, aligned to 16 bytes. Cover Apple’s decoder requirement on reads and the larger encoder or decoder requirement on writes. |
| Packed | Exactly one block |
| Plain | One block plus one byte |
| Check, writes only | One block plus one byte |
