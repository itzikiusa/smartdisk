# SmartDisk Rust block engine

The Rust and [Blood](../Blood/README.md) libraries implement the same [C interface](../Sources/ImageStore/SmartBlocksABI.h). Either library can read the same stored records. The Swift app and C host provide the volume, transport, checksums, transactions, block sharing and recovery.

## Build on macOS

The paired build uses Rust 1.100.0 and the macOS SDK. Select an installed compiler with `RUSTUP_TOOLCHAIN` or `PATH`. The script checks its version and keeps Cargo output in this checkout. The engine uses the standard library and Apple Compression, with no third-party crates.

From the repository root run

```sh
scripts/build-rust.sh --test
```

This checks formatting and Clippy, runs unit tests, builds the release archive at `.build/rust/libsmartblocks.a`, and links the same [C ABI probe](../Blood/tests/abi.c) used by Blood. That probe checks the actual callbacks, thread entry, random transfers, sparse holes, corrupt records, and injected decode errors. Omit `--test` for a release archive only. Link one engine at a time.

## Request contract

The host owns a nonzero context, serializes its requests, keeps each input immutable and each output exclusive, and releases no buffer before a call finishes. The callbacks borrow pointers for the duration of one call. A return value of 1 denotes success. After a failure, discard the entire read destination or roll back the entire write transaction, including any already processed prefix. The Rust boundary catches unwinding panics and returns 0. Process termination and invalid native pointers cannot be recovered this way.

Block sizes range from 4 to 128 KiB in powers of two. Shorter records use the volume’s codec. Full records are raw, and empty records denote holes. Compressed writes decode and compare every byte before handing the payload to storage. A spare output byte catches truncated expansion.

Both memory modes share a transfer loop. The original `sd_image_read` and `sd_image_write` allocate temporary vectors once per nonempty call. The `_reuse` variants borrow initialized, mutually disjoint buffers from the host. A successful reuse request allocates no Rust vectors. The calling host, transport and database have their own memory costs.

| Borrowed buffer | Required bytes |
| --- | --- |
| Workspace | At least 16, aligned to 16 bytes. Cover Apple’s decoder requirement on reads and the larger encoder or decoder requirement on writes. |
| Packed | Exactly one block |
| Plain | One block plus one byte |
| Check, writes only | One block plus one byte |
