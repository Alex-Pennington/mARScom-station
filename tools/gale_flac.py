# SPDX-License-Identifier: GPL-3.0-or-later
"""Lossless FLAC, 16-bit, through the system libsndfile (ctypes). munin has libsndfile and
libFLAC but no flac program, so gale-rx encodes in process: no package to install.

  FlacWriter(path, rate, channels).write(pcm_bytes) ... .close()
  read_flac(path) -> (rate, numpy int16 array, frames x channels)

The writer creates the file with mode 600 and flushes every few seconds, so a killed process
leaves a readable stream up to the last flush.
"""
import ctypes
import ctypes.util
import os

SFM_READ, SFM_WRITE = 0x10, 0x20
SF_FORMAT_FLAC, SF_FORMAT_PCM_16 = 0x170000, 0x0002
SFC_SET_COMPRESSION_LEVEL = 0x1301


class SF_INFO(ctypes.Structure):
    _fields_ = [("frames", ctypes.c_int64), ("samplerate", ctypes.c_int), ("channels", ctypes.c_int),
                ("format", ctypes.c_int), ("sections", ctypes.c_int), ("seekable", ctypes.c_int)]


_lib = None


def lib():
    global _lib
    if _lib is None:
        name = ctypes.util.find_library("sndfile") or "libsndfile.so.1"
        L = ctypes.CDLL(name)
        L.sf_open_fd.restype = ctypes.c_void_p
        L.sf_open_fd.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.POINTER(SF_INFO), ctypes.c_int]
        L.sf_writef_short.restype = ctypes.c_int64
        L.sf_writef_short.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int64]
        L.sf_readf_short.restype = ctypes.c_int64
        L.sf_readf_short.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int64]
        L.sf_write_sync.argtypes = [ctypes.c_void_p]
        L.sf_close.argtypes = [ctypes.c_void_p]
        L.sf_error.argtypes = [ctypes.c_void_p]
        L.sf_error.restype = ctypes.c_int
        L.sf_strerror.restype = ctypes.c_char_p
        L.sf_strerror.argtypes = [ctypes.c_void_p]
        L.sf_command.restype = ctypes.c_int
        L.sf_command.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        _lib = L
    return _lib


def available():
    try:
        lib()
        return True
    except OSError:
        return False


class FlacWriter:
    def __init__(self, path, rate, channels, level=0.5):
        L = lib()
        self.channels = channels
        info = SF_INFO(0, rate, channels, SF_FORMAT_FLAC | SF_FORMAT_PCM_16, 0, 0)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        self.sf = L.sf_open_fd(fd, SFM_WRITE, ctypes.byref(info), 1)
        if not self.sf:
            os.close(fd)
            raise OSError("libsndfile: " + (L.sf_strerror(None) or b"?").decode())
        lv = ctypes.c_double(level)
        L.sf_command(self.sf, SFC_SET_COMPRESSION_LEVEL, ctypes.byref(lv), ctypes.sizeof(lv))
        self.frames = 0

    def write(self, pcm):
        """pcm: little-endian S16 bytes, whole frames."""
        n = len(pcm) // (2 * self.channels)
        if n:
            got = lib().sf_writef_short(self.sf, pcm, n)
            if got != n:
                raise OSError("libsndfile short write")
            self.frames += n

    def sync(self):
        lib().sf_write_sync(self.sf)

    def close(self):
        if self.sf:
            lib().sf_close(self.sf)
            self.sf = None


def _streaminfo(path):
    """Read the recorder's FLAC STREAMINFO before libsndfile normalizes it."""
    with open(path, "rb") as f:
        header = f.read(42)
    if (len(header) != 42 or header[:4] != b"fLaC" or header[4] & 0x7f or
            int.from_bytes(header[5:8], "big") != 34):
        raise ValueError("missing FLAC STREAMINFO")
    audio = int.from_bytes(header[18:26], "big")
    if (audio >> 36) & 31 != 15:
        raise ValueError("expected a signed 16-bit FLAC")
    return audio & ((1 << 36) - 1), header[26:42]


def read_flac(path, *, strict=False, expected_frames=None):
    import numpy as np
    if strict:
        import hashlib
        declared, checksum = _streaminfo(path)
        # A zero total in STREAMINFO means unknown. It cannot establish
        # that a recording with no decodable frames was originally empty.
        if not declared and not expected_frames:
            raise ValueError("FLAC has no verifiable frame count")
        if declared and expected_frames is not None and declared != expected_frames:
            raise ValueError("FLAC and sidecar frame counts disagree")
        total = declared or expected_frames
        # FLAC stores the MD5 of the original interleaved, little-endian PCM.
        pcm = hashlib.md5(usedforsecurity=False) if any(checksum) else None
    L = lib()
    info = SF_INFO()
    fd = os.open(path, os.O_RDONLY)
    sf = L.sf_open_fd(fd, SFM_READ, ctypes.byref(info), 1)
    if not sf:
        os.close(fd)
        raise OSError("libsndfile: " + (L.sf_strerror(None) or b"?").decode())
    try:
        chunks, block, count = [], 1 << 16, 0
        if strict and declared and info.frames != declared:
            raise ValueError("FLAC decoder and STREAMINFO frame counts disagree")
        while True:
            buf = np.empty((block, info.channels), dtype="<i2")
            got = L.sf_readf_short(sf, buf.ctypes.data, block)
            if strict and (got < 0 or L.sf_error(sf)):
                raise ValueError("FLAC decoder error")
            if got <= 0:
                break
            count += got
            if strict:
                if count > total:
                    raise ValueError("too many FLAC frames")
                if pcm is not None:
                    pcm.update(buf[:got])
            chunks.append(buf[:got].copy())
            if got < block:
                break
        if strict and count != total:
            raise ValueError("incomplete FLAC recording")
        if strict and pcm is not None and pcm.digest() != checksum:
            raise ValueError("FLAC PCM checksum mismatch")
    finally:
        close_error = L.sf_close(sf)
    if strict and close_error:
        raise ValueError("FLAC decoder close failed")
    x = np.concatenate(chunks) if chunks else np.zeros((0, max(1, info.channels)), dtype="<i2")
    return info.samplerate, x
