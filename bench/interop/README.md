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
Use `--matrix` to add eight more pairs across the four codecs and six block
sizes. Each codec runs at least once with block sharing and once without it.
This is representative coverage of the geometry options.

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
3. The other version verifies the ejected image, mounts it, and repeats the
   checks before any new writes. The test checks the engine name, its archive
   checksum and the volume layout on every response, plus the actual mount table.
   A swapped binary or two identical engine archives will fail the run.
4. The new writer makes the next revision and repeats the exchange, this time
   using the eject barrier alone. The original engine checks the result.

The final pass compares the full reference histories of the two creation
orders. With the example flags, a successful run covers 22 disks and 88
handoffs. Counts of compared bytes include repeated reads at successive
checkpoints and linked names. Backing allocations reflect APFS activity
and can differ even when the file histories match.

Standard output is JSON without paths or file payloads. Progress and any
preserved fixture location are on standard error. Success removes only the
verified, detached test tree. Failure retains the directory for diagnosis and
attempts only a normal eject. This suite exercises clean handoffs. It does
not simulate power failure or abrupt termination of a live volume service.
