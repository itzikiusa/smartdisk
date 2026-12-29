# Mounted Blood and Rust interchange

Run both independently linked volume helpers on macOS using Python 3.9 or later.
The test creates its own images inside a new private directory on a physical
APFS disk. It never accepts an existing store or real project as input.

```sh
python3 -B bench/interop/test_interop.py
python3 -B bench/interop/run.py --blood "$BLOOD_HELPER" --rust "$RUST_HELPER" \
  --scratch "$TMPDIR" --seed 193 --rounds 2 --matrix > interop.json
```

The first command uses native directories to check the comparison code. Its
negative controls include a changed byte in a sparse gap, a missing file, and
the same wrong content on both copies of a log, extended attribute or database.

The second command tests live images serially. Each extension gets two new
2 GiB virtual disks. Blood creates one and Rust creates the other. Each pair
receives the same seed, operations, file contents and database transactions.
Use `--matrix` to add two pairs for each supported codec, one with shared
blocks and one without sharing. All six block sizes are represented. These
are representative combinations of codec, storage layout and block size.

| Codec | Direct blocks | Shared build blocks | Minimum macOS |
| --- | --- | --- | --- |
| Raw | Development, 4 KiB | 128 KiB | 26 |
| LZFSE | Development, 16 KiB | 32 KiB | 26 |
| LZBitmap | Databases, 8 KiB | 64 KiB | 26 |
| LZ4 | Development, 128 KiB | 4 KiB | 26 |
| LZMesh | Development, 16 KiB | 128 KiB | 27 |
| LZRaven | Databases, 32 KiB | 64 KiB | 27 |

One round on a single image proceeds as follows.

1. The creator runs a full 26-operation deck from `bench/integrity/files.py`.
   It also appends a log, writes a binary attribute and eight SQLite records,
   changes a duplicate or restores its original bytes, and replaces a numbered
   output. A separate native APFS tree receives the same operations.
2. The test checks all names, contents, link groups, modes and attributes. Each
   regular file and attribute is compared byte for byte. Expected SQLite rows,
   log history and the binary log attribute also live independently in memory.
   The database must pass SQLite's integrity check. The creator checkpoints
   and ejects the disk.
3. The other version verifies the ejected image. A read-only check of the
   offline SmartDisk/3 store looks for the new generation’s nonzero test
   pattern. A compressed record must be shorter than its full block and
   contain the decoded SHA-256 checksum. Raw controls require literal bytes.
   This catches a codec silently falling back to raw for every write. The
   other engine then mounts the image and repeats the file checks before
   making any writes. The test checks the engine name, archive checksum and
   volume layout on every response, plus the actual mount table. A changed
   binary, duplicate engine archive or reported storage error fails the run.
4. The new writer makes the next revision and repeats the exchange, this time
   using the eject barrier alone. The original engine checks the result.

The final pass checks the operation counts and compares the full reference
histories of the two creation orders. With two rounds, successful runs cover
the following cases.

| Settings | Images | Handoffs | Deck operations | Full tree checks | Offline verifies |
| --- | ---: | ---: | ---: | ---: | ---: |
| Defaults | 6 | 24 | 624 | 48 | 30 |
| Matrix on macOS 26 | 22 | 88 | 2,288 | 176 | 110 |
| Matrix on macOS 27+ | 30 | 120 | 3,120 | 240 | 150 |

Half of the handoffs go in each direction. Counts of compared bytes include
repeated reads at successive checkpoints and linked names. Backing allocations
reflect APFS activity and can differ even when the file histories match.

Standard output is JSON without paths or file payloads. Progress and any
preserved fixture location are on standard error. Success removes only the
verified, detached test tree. Failure retains the directory for diagnosis and
attempts only a normal eject. This suite exercises clean handoffs. It does
not simulate power failure or abrupt termination of a live volume service.
