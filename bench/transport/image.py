"""Exercise the macOS disk image stack against our loopback NFS image.

Use a fresh user-owned sparse file. No calls operate on existing disks.
"""
import ctypes as c
import os
import fcntl
from pathlib import Path
import subprocess as sp
import sys
import tempfile

lib = c.CDLL(sys.argv[1])
ptr = c.c_void_p
IO = c.CFUNCTYPE(c.c_int, ptr, c.c_uint64, ptr, c.c_size_t)
SYNC = c.CFUNCTYPE(c.c_int, ptr)
lib.sd_transport_start.argtypes = (c.c_uint64, ptr, IO, IO, SYNC)
lib.sd_transport_start.restype = ptr
lib.sd_transport_mount.argtypes = (ptr, c.c_char_p)
lib.sd_transport_unmount.argtypes = (ptr,)
lib.sd_transport_stop.argtypes = (ptr,)


def diskutil(*args):
    print("diskutil", *args, flush=True)
    sp.run(["/usr/sbin/diskutil", *args], check=True)


def check(code):
    if code:
        raise OSError(code, os.strerror(code))


work = Path(tempfile.mkdtemp(prefix="smartdisk-attach-", dir="/private/tmp"))
private = work / "transport"
private.mkdir(mode=0o700)
public = work / "volume"
seed = work / "seed.raw"
test_file = public / "test.bin"
diskutil("image", "create", "blank", "--format", "RAW", "--fs", "APFS", "--size",
         "2GiB", "--volumeName", "SmartDiskTest", seed)
fd = os.open(seed, os.O_RDWR)
size = os.fstat(fd).st_size
print("logical", size, "allocated", os.fstat(fd).st_blocks * 512, flush=True)
reads = writes = syncs = 0


@IO
def read(_, offset, data, n):
    global reads
    try:
        result = os.pread(fd, n, offset)
        if len(result) != n:
            return 5
        c.memmove(data, result, n)
        reads += n
        return 0
    except OSError as error:
        return error.errno


@IO
def write(_, offset, data, n):
    global writes
    try:
        writes += n
        return 0 if os.pwrite(fd, c.string_at(data, n), offset) == n else 5
    except OSError as error:
        return error.errno


@SYNC
def sync(_):
    global syncs
    try:
        syncs += 1
        os.fsync(fd)
        return 0
    except OSError as error:
        return error.errno


content = os.urandom(4 * 1024 * 1024 + 127)
try:
    for i in range(2):
        server = lib.sd_transport_start(size, None, read, write, sync)
        assert server
        try:
            check(lib.sd_transport_mount(server, bytes(private)))
            diskutil("image", "attach", "--nobrowse", "--mountPoint", public, private / "disk.raw")
            assert os.path.ismount(public)
            if not i:
                with test_file.open("xb") as handle:
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
                    print("post-fsync", reads, writes, syncs)
                    if hasattr(fcntl, "F_FULLFSYNC"):
                        try:
                            fcntl.fcntl(handle.fileno(), fcntl.F_FULLFSYNC)
                            print("full-fsync", reads, writes, syncs)
                        except OSError as err:
                            print("full-fsync unavailable", err)
            assert test_file.read_bytes() == content
            print("read", reads, "written", writes, "fsync", syncs, flush=True)
        finally:
            if os.path.ismount(public):
                diskutil("eject", public)
            check(lib.sd_transport_unmount(server))
            check(lib.sd_transport_stop(server))
    print("PASS attach, write, flush, eject, restart, read, eject")
finally:
    os.close(fd)
    if not os.path.ismount(private) and not os.path.ismount(public):
        seed.unlink()
        private.rmdir()
        if public.exists():
            public.rmdir()
        work.rmdir()
