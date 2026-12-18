#!/usr/bin/env python3
"""Run one MELPe streaming codec per process because it owns global state."""
import argparse
import ctypes as c
from pathlib import Path
import sys


def codec(path, role, rate, chunk):
    lib = c.CDLL(str(path))
    encoder = role == "encoder"
    sample = c.c_int16 if encoder else c.c_uint8
    result = c.c_uint8 if encoder else c.c_int16
    create = getattr(lib, f"melpe_{role}_create")
    create.argtypes = [c.c_int, c.c_bool]
    create.restype = c.c_void_p
    destroy = getattr(lib, f"melpe_{role}_destroy")
    destroy.argtypes = [c.c_void_p]
    destroy.restype = None
    process = getattr(lib, f"melpe_{role}_process")
    process.argtypes = [c.c_void_p, c.POINTER(sample), c.c_int, c.POINTER(result), c.c_int]
    process.restype = c.c_int
    handle = create(rate, False)
    if not handle:
        raise RuntimeError(f"{role} refused rate {rate}")
    try:
        while data := sys.stdin.buffer.read(chunk * c.sizeof(sample)):
            count = len(data) // c.sizeof(sample)
            source = (sample * count).from_buffer_copy(data)
            output = (result * (count * 720 + 720 if not encoder else count + 11))()
            n = process(handle, source, count, output, len(output))
            if not 0 <= n <= len(output):
                raise RuntimeError(f"{role} failed at rate {rate}")
            sys.stdout.buffer.write(c.string_at(output, n * c.sizeof(result)))
    finally:
        destroy(handle)



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("library", type=Path)
    parser.add_argument("role", choices=("encoder", "decoder"))
    parser.add_argument("rate", type=int, choices=(600, 1200, 2400))
    parser.add_argument("chunk", type=int)
    args = parser.parse_args()
    if not 1 <= args.chunk <= 4096:
        parser.error("chunk must be between 1 and 4096")
    codec(args.library.resolve(), args.role, args.rate, args.chunk)


if __name__ == "__main__":
    main()
