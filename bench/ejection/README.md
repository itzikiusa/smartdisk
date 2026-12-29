# Eject failure tests

Run from the repository root with Python 3.9 or later, Swift 6 and an APFS-backed
`/private/tmp` on macOS.

```sh
python3 -B bench/ejection/run.py
```

The runner creates a temporary package, compiles with two jobs, runs each case
in its own process, and writes one JSON result to standard output. It needs no
Blood or Rust archive. Progress and build output go to standard error.

The package compiles unmodified copies of the production Swift service and
workspace. It uses the real owner lock, marker, control listener and reply
encoding. The Swift device identity check reads the test directory’s APFS
metadata. A test double records ordinary disk requests without executing
`diskutil`. The transport and image store use their production C declarations
with scripted outcomes. No disk image is created or mounted.

The tests check the exact ordering of flush, checkpoint, eject, transport
shutdown, final checkpoint, close and marker removal. They cover failure before
eject and failure first discovered inside a checkpoint, including a latched
`EBUSY` and a retryable `EBUSY`. They check a rejected OS eject, an uncertain
partial attach, a previous write error, failed close, failed marker removal and
the graceful shutdown exit status. A previous write error must remain visible with its byte range in both a public checkpoint failure and the final eject failure. The signal cases simulate the control
loop’s shutdown return value. They send no signals.

This suite tests the controller’s response to failures. The
[I/O fault suite](../iofault/) exercises actual database failures and the
[mounted lifecycle suite](../lifecycle/) checks behavior on a real volume.
