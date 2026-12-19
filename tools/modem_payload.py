# SPDX-License-Identifier: GPL-3.0-or-later
"""Payload helpers extracted from the Greybeard station controller."""
import os


def unescape_110d(text):
    out, i = bytearray(), 0
    while i < len(text):
        if text[i] == "\\" and text[i + 1:i + 2] == "x":
            try:
                out.append(int(text[i + 2:i + 4], 16))
                i += 4
                continue
            except ValueError:
                pass
        out.extend(text[i].encode("utf-8", "replace"))
        i += 1
    return bytes(out)


def write_bytes_private(path, data):
    """data to path (mode 600): a temporary file beside it, fsynced, then renamed into place."""
    tmp = f"{path}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
