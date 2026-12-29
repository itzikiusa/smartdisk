"""Measure APFS data forks shared by multiple regular files in one inventory."""
import ctypes
import os
import stat
import struct
import sys


# Darwin sys/attr.h. The extended common attributes occupy the fork bitmap
# field. getattrlist packs these attributes in order with four-byte alignment.
NOFOLLOW_EXTENDED = 0x01 | 0x20
RETURNED_AND_FILE_ID = 0x80000000 | 0x02000000
DATA_ALLOCATION = 0x400
CLONE_ID = 0x100
BITMAP = (RETURNED_AND_FILE_ID, 0, 0, DATA_ALLOCATION, CLONE_ID)
REQUEST = struct.pack("=HH5I", 5, 0, *BITMAP)
RESPONSE = struct.Struct("=I5IQqQ")
if sys.platform == "darwin":
    _attributes = ctypes.CDLL(None, use_errno=True).getattrlist
    _attributes.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong)
    _attributes.restype = ctypes.c_int


def data_fork(path, info):
    buf = ctypes.create_string_buffer(RESPONSE.size)
    if _attributes(os.fsencode(path), REQUEST, buf, len(buf), NOFOLLOW_EXTENDED) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), path)
    length, *bits, inode, data, clone = RESPONSE.unpack(buf.raw)
    if length != RESPONSE.size or tuple(bits) != BITMAP or inode != info.st_ino or data < 0:
        raise ValueError("missing APFS clone attributes or changed output")
    return clone, data


class Allocation:
    """Caller visits each inode only once. Only subtract shared data, never other forks."""
    def __init__(self):
        self.inodes = self.shared = self.copies = 0
        self.streams = {}

    def visit(self, path, info):
        total = info.st_blocks * 512
        self.inodes += total
        if not (stat.S_ISREG(info.st_mode) and info.st_size and total and sys.platform == "darwin"):
            return
        clone, data = data_fork(path, info)
        if not clone or not data:
            return
        key = info.st_dev, clone
        charge = min(data, total)
        if key in self.streams:
            length, largest = self.streams[key]
            if length != info.st_size:
                raise ValueError("inconsistent APFS clone sizes")
            # The linker can reserve blocks beyond EOF. A pure clone can
            # have the very same data stream and fewer allocated blocks.
            # Keep the largest allocation regardless of traversal order,
            # and keep each file's non-data allocation separately.
            self.copies += 1
            self.shared += min(largest, charge)
            charge = max(largest, charge)
        self.streams[key] = info.st_size, charge

    def fields(self):
        return dict(apfs_unique_bytes=self.inodes - self.shared, stat_allocated_bytes=self.inodes,
                    full_clone_count=self.copies, full_clone_bytes=self.shared,
                    apfs_clone_tracking=sys.platform == "darwin")
