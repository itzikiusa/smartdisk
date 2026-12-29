"""Single-threaded buffer APIs. Inputs, outputs and workspaces stay separate."""

import ctypes as c
from contextlib import closing
from pathlib import Path

# compression.h. The last two codecs are buffer-only and require macOS 27.
APPLE = {"lz4": 0x100, "lzbitmap": 0x702, "lzfse": 0x801, "lzmesh": 0xE05, "lzraven": 0xD05}
ZSTD = {"zstd3": 3, "zstd15": 15}
ALGORITHMS = tuple(APPLE) + tuple(ZSTD)
ZSTD_PATH = Path("/opt/homebrew/lib/libzstd.dylib")
POINTER, SIZE, UINT = c.c_void_p, c.c_size_t, c.c_uint


def function(lib, name, result, *arguments):
    method = getattr(lib, name)
    method.restype = result
    method.argtypes = list(arguments)
    return method


memcmp = function(c.CDLL(None), "memcmp", c.c_int, POINTER, POINTER, SIZE)


class Apple:
    """One shared encode/decode workspace per algorithm, reused across all block sizes."""

    def __init__(self, lib, name):
        self.algorithm = APPLE[name]
        sizes = {}
        for direction in ("encode", "decode"):
            prefix = "compression_" + direction
            sizes[direction] = function(lib, prefix + "_scratch_buffer_size", SIZE, UINT)(self.algorithm)
            method = function(lib, prefix + "_buffer", SIZE, POINTER, SIZE, POINTER, SIZE, POINTER, UINT)
            setattr(self, "_" + direction, method)
        size = max(sizes.values())
        self.scratch = c.create_string_buffer(size) if size else None
        self.workspace = dict(encode_bytes=sizes["encode"], decode_bytes=sizes["decode"],
                              allocated_bytes=size, kind="shared_scratch")

    def encode(self, dst, capacity, src, length):
        return self._encode(dst, capacity, src, length, self.scratch, self.algorithm)

    def decode(self, dst, capacity, src, length):
        return self._decode(dst, capacity, src, length, self.scratch, self.algorithm)

    def scratch_stats(self):
        return self.workspace


class Zstandard:
    """Retain separate contexts per level and block size so memory figures stay comparable."""

    def __init__(self, lib, name):
        self.level = ZSTD[name]
        enc = function(lib, "ZSTD_createCCtx", POINTER)
        dec = function(lib, "ZSTD_createDCtx", POINTER)
        self._free_encoder = function(lib, "ZSTD_freeCCtx", SIZE, POINTER)
        self._free_decoder = function(lib, "ZSTD_freeDCtx", SIZE, POINTER)
        self._encoder_size = function(lib, "ZSTD_sizeof_CCtx", SIZE, POINTER)
        self._decoder_size = function(lib, "ZSTD_sizeof_DCtx", SIZE, POINTER)
        self._encode = function(lib, "ZSTD_compressCCtx", SIZE, POINTER, POINTER, SIZE, POINTER, SIZE, c.c_int)
        self._decode = function(lib, "ZSTD_decompressDCtx", SIZE, POINTER, POINTER, SIZE, POINTER, SIZE)
        self.encoder, self.decoder = enc(), dec()
        if not (self.encoder and self.decoder):
            self.close()
            raise MemoryError
        self.enc_bytes = self.dec_bytes = 0

    def close(self):
        self._free_encoder(self.encoder)
        self._free_decoder(self.decoder)
        self.encoder = self.decoder = None

    def encode(self, dst, capacity, src, length):
        return self._encode(self.encoder, dst, capacity, src, length, self.level)

    def decode(self, dst, capacity, src, length):
        return self._decode(self.decoder, dst, capacity, src, length)

    def scratch_stats(self):
        # The library allocates context memory lazily. Track observed context
        # size after each pair of calls, outside the codec timers.
        self.enc_bytes = max(self.enc_bytes, self._encoder_size(self.encoder))
        self.dec_bytes = max(self.dec_bytes, self._decoder_size(self.decoder))
        return dict(encode_bytes=self.enc_bytes, decode_bytes=self.dec_bytes,
                    allocated_bytes=self.enc_bytes + self.dec_bytes, kind="context_peaks")


class Libraries:
    def __init__(self, names, major):
        self.unavailable = {}
        self.apple = {}
        self.zstd_version = None
        if any(name in APPLE for name in names):
            lib = c.CDLL("/usr/lib/libcompression.dylib")
            for name in names:
                if name not in APPLE:
                    continue
                if name in ("lzmesh", "lzraven") and major < 27:
                    self.unavailable[name] = "requires macOS 27"
                elif name == "lzbitmap" and major < 12:
                    self.unavailable[name] = "requires macOS 12"
                else:
                    self.apple[name] = Apple(lib, name)
        if any(name in ZSTD for name in names):
            try:
                self.zstd = c.CDLL(str(ZSTD_PATH))
            except OSError:
                self.unavailable.update({name: "local libzstd unavailable" for name in names if name in ZSTD})
            else:
                self.zstd_version = function(self.zstd, "ZSTD_versionNumber", UINT)()

    def codec(self, stack, name):
        if name in APPLE:
            return self.apple[name]
        return stack.enter_context(closing(Zstandard(self.zstd, name)))
