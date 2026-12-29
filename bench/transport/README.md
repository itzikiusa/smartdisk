# macOS image transport checks

These tests use the macOS SDK and local `clang`. The disk image test also needs Python 3 and a version of `diskutil` that supports `image create blank` and `image attach`. Run from the repository root as your ordinary login user.

```sh
bench/transport/protocol.sh -fsanitize=address,undefined
bench/transport/protocol.sh -fsanitize=thread
bench/transport/lifecycle.sh -fsanitize=address,undefined
bench/transport/run.sh -fsanitize=address,undefined
bench/transport/image.sh
SD_TRANSPORT_BENCH=1 bench/transport/run.sh
```

- **Protocol** runs two suites against in-memory images. The first passes [NFS v3](https://datatracker.ietf.org/doc/html/rfc1813) requests to the dispatcher. It checks permissions, mount reuse, request sizes, large offsets, read boundaries, errors, write barriers and delayed WRITE retries after overlapping writes.
- **Large records** runs automatically as part of `protocol.sh`. It checks FSINFO, unaligned I/O around 256 KiB and the configured `SD_PAYLOAD` limit, rejection above that limit, and immediate reuse of the input buffer after write and sync errors. It also runs the real TCP worker on an ephemeral loopback port. The test splits record markers, limits individual transfers, injects a temporary send failure, delays reading one reply while a second client completes a request, and checks fragment and record limits. It uses no mount or disk image.
- **Lifecycle** injects mount-helper, mount-table and polling outcomes at the OS call boundary without mounting. It checks the requested transfer sizes and nominal 1 MiB read-ahead budget, owner retention during uncertainty, conflicting export identities, non-forced busy unmount, listener admission and worker recovery.
- **Mount** creates a private, disposable backing file. It tests file locking, unaligned operations, a flush that reaches the backing file, EOF, detaching and reading after a new transport starts.
- **Image** creates a fresh, sparse 2 GiB APFS image and exposes it as the single `disk.raw` file. It attaches with Disk Utility, writes just over 4 MiB of random bytes, ejects, restarts the service and verifies every byte on a second attachment. It prints the callback counters around `fsync` and macOS `F_FULLFSYNC` when available. Clean remount verifies normal persistence. It does not simulate a sudden power failure.
- **Throughput** adds 56 MiB of sequential 128 KiB writes plus a flush and reads the data after a fresh mount. The OS may cache backing file data. This measures the transport and an ordinary file callback. It excludes SmartDisk compression and the inner APFS image.

Both mount checks create their own user-only directory under `/private/tmp` and use a new ephemeral IPv4 loopback port. Only the private helper mount exposes `disk.raw`. Never place the backend database or its temporary files inside either mount. That would create a recursive dependency.

The helper uses a one-use random export path plus fresh opaque file handles. Darwin uses UID 0 on the MOUNT call even for a user mount. File operations require the user's AUTH_SYS UID. AUTH_SYS is a claimed identity. Keep the service local and use a private mount directory. The implementation neither listens on an external interface nor registers a portmapper service.

The lifecycle is start, mount once, attach the image, eject the image, unmount the transport, stop. A failed unmount keeps the server running so callers can retry. Unstable writes require a subsequent COMMIT. Stable writes and COMMIT wait for the backend synchronization callback. The application must handle low physical space because the virtual image advertises its logical size.

## Delayed WRITE retries

Each running transport keeps the last 1,024 successful nonempty WRITE replies in memory, in insertion order. It records the result before sending the reply, so a lost reply can be replayed on another connection to the same live transport. A match requires the same transaction ID and SHA-256 digest of the validated offset, count, stability, data length and bytes. The server checks access and the file handle on every request. A matching retry leaves newer bytes untouched. Stable retries repeat the synchronization callback and report any new error. Unstable retries remain unstable. Every COMMIT calls the backend again.

The small protocol test models a new connection by resetting its verification flag and checks the precise eviction boundary. The TCP test closes one client after reading the reply marker, writes newer bytes on a second connection, retries the first WRITE and verifies every byte of the newer data. Once a result is evicted, the same request can execute again. Restarting the transport discards all replies. This cache cannot guarantee exactly-once writes, successful reconnection or crash recovery.

## Limits after abrupt termination

The controller queries the cached kernel mount table with `MNT_NOWAIT` and verifies the loopback export, mount point, filesystem type and recorded filesystem ID. It keeps the transport alive on conflicting or missing observations until it confirms the mount is gone. The atomic health indicator reports worker failure without probing a mounted path.

A forcibly killed process loses its ephemeral listener and file handles. A kernel mount can remain blocked, as described by [Apple's NFS manual](https://raw.githubusercontent.com/apple-oss-distributions/NFS/main/mount_nfs/mount_nfs.8). Do not start a second writer against an image with live mounts. A clean remount test cannot establish recovery of in-flight writes after a crash. Any future live handoff must preserve the endpoint and handle identity while changing the [write verifier](https://datatracker.ietf.org/doc/html/rfc1813#section-3.3.21) whenever acknowledged unstable data may be lost.
