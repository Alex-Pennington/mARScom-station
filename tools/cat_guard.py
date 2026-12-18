# SPDX-License-Identifier: GPL-3.0-or-later
"""cat_guard: the 0xBE guard for every CAT writer on the station (design v1.9: "Never send 0xBE").

  from cat_guard import check_frame, ForbiddenFrame, FORBIDDEN_BYTE
  port.write(check_frame(frame))

check_frame is a pure function. Importing this module has no side effects: no environment change,
no thread and no file. It returns the frame as bytes, or raises ForbiddenFrame (a ValueError) when
the frame holds 0xBE in any position: first byte, opcode (last byte) or parameter. Only the
station controller writes CAT (docs/station-controller.md): its radio drivers
(tools/radio_drivers.py, guard) pass every frame through it before the port sees it. gale-key
writes no CAT.
"""

FORBIDDEN_BYTE = 0xBE


class ForbiddenFrame(ValueError):
    """A CAT frame holding 0xBE: never written."""


def check_frame(b):
    """b as bytes, or ForbiddenFrame when it holds 0xBE anywhere."""
    b = bytes(b)
    if FORBIDDEN_BYTE in b:
        raise ForbiddenFrame(f"refused: a CAT frame holding 0x{FORBIDDEN_BYTE:02X} is never sent")
    return b
