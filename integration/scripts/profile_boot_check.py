#!/usr/bin/python3 -I
# SPDX-License-Identifier: GPL-3.0-or-later
"""Counted-boot assessment for a downstream factory image."""
import asyncio
import base64
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import urlsplit


WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def masked_frame(opcode, data):
    size = len(data)
    if size < 126:
        length = bytes([0x80 | size])
    elif size < 65536:
        length = b"\xfe" + size.to_bytes(2, "big")
    else:
        length = b"\xff" + size.to_bytes(8, "big")
    mask = os.urandom(4)
    return (bytes([0x80 | opcode]) + length + mask
            + bytes(byte ^ mask[i % 4] for i, byte in enumerate(data)))


def reject_constant(value):
    raise ValueError("invalid JSON constant in WebSocket reply")


async def websocket_status(endpoint, command):
    reader, writer = await asyncio.open_connection("127.0.0.1", endpoint.port)
    try:
        nonce = base64.b64encode(os.urandom(16))
        accept = base64.b64encode(hashlib.sha1(nonce + WS_GUID).digest()).decode()
        writer.write((f"GET {endpoint.path} HTTP/1.1\r\nHost: {endpoint.netloc}\r\n"
                      "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Key: {nonce.decode()}\r\n"
                      "Sec-WebSocket-Version: 13\r\n\r\n").encode("ascii"))
        await writer.drain()
        status = (await reader.readline()).split()
        if status[:2] != [b"HTTP/1.1", b"101"]:
            raise ValueError("WebSocket upgrade refused")
        headers = http.client.parse_headers(io.BytesIO(await reader.readuntil(b"\r\n\r\n")))
        if (headers.get("Upgrade", "").lower() != "websocket"
                or "upgrade" not in [v.strip().lower() for v in headers.get("Connection", "").split(",")]
                or headers.get_all("Sec-WebSocket-Accept") != [accept]
                or "Sec-WebSocket-Extensions" in headers or "Sec-WebSocket-Protocol" in headers):
            raise ValueError("invalid WebSocket upgrade headers")

        writer.write(masked_frame(1, command))
        await writer.drain()
        first, size = await reader.readexactly(2)
        if first != 0x81 or size & 0x80:
            raise ValueError("expected one unmasked, unfragmented WebSocket text frame")
        if size >= 126:
            width = 2 if size == 126 else 8
            size = int.from_bytes(await reader.readexactly(width), "big")
            if size < (126 if width == 2 else 65536) or size > 1024 * 1024:
                raise ValueError("invalid or oversized WebSocket reply")
        payload = await reader.readexactly(size)
        writer.write(masked_frame(8, b""))
        await writer.drain()
        reply = json.loads(payload.decode("utf-8"), parse_constant=reject_constant)
        if not isinstance(reply, dict) or reply.get("ok") is not True:
            raise ValueError("WebSocket status did not return ok: true")
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, RecursionError) as error:
        raise ValueError("invalid WebSocket response") from error
    finally:
        writer.close()


def sample(url, units):
    for target in ("emergency.target", "rescue.target"):
        if subprocess.check_output(["systemctl", "show", "-P", "ActiveState", target],
                                   text=True).strip() != "inactive":
            raise ValueError(f"{target} is not inactive")
    identities = []
    for unit in units:
        output = subprocess.check_output(
            ["systemctl", "show", "-p", "ActiveState,SubState,MainPID,NRestarts", unit], text=True)
        props = dict(line.split("=", 1) for line in output.splitlines())
        if (props["ActiveState"], props["SubState"]) != ("active", "running") or int(props["MainPID"]) <= 0:
            raise ValueError(f"{unit} is not running")
        identities.append((props["MainPID"], props["NRestarts"]))
    # Cage can remain active with a stalled backend and no browser. Match
    # the browser command itself, not its arguments on Cage's command line.
    if subprocess.run(["pgrep", "-u", "gale-kiosk", "-x", "chromium"],
                      stdout=subprocess.DEVNULL).returncode:
        raise ValueError("no chromium running as gale-kiosk")
    endpoint = urlsplit(url)
    if endpoint.scheme == "ws":
        if endpoint.hostname != "127.0.0.1" or not endpoint.port or not endpoint.path:
            raise ValueError("expected a loopback WebSocket URL with port and path")
        command = (Path(__file__).resolve().parents[1] / "share/boot-status.json").read_bytes()
        try:
            asyncio.run(asyncio.wait_for(websocket_status(endpoint, command), timeout=2))
        except asyncio.TimeoutError as error:
            raise ValueError("WebSocket status timed out") from error
        return identities
    connection = http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=2)
    try:
        connection.request("GET", endpoint.path)
        status = connection.getresponse().status
        if status != 200:
            raise ValueError(f"status returned HTTP {status}")
    finally:
        connection.close()
    return identities


def main(url, *units):
    deadline = time.monotonic() + int(os.environ.get("GALE_BOOT_CHECK_WAIT", 90))
    stable = int(os.environ.get("GALE_BOOT_CHECK_STABLE", 10))
    seen = None
    while True:
        try:
            current = sample(url, units)
            if current != seen:
                seen, since = current, time.monotonic()
            if time.monotonic() - since >= stable:
                print("GALE-BOOT-CHECK OK", *units, url)
                return 0
            reason = "waiting for stable services"
        except (OSError, ValueError, KeyError, subprocess.CalledProcessError, http.client.HTTPException) as error:
            seen, reason = None, str(error)
        if time.monotonic() >= deadline:
            print("GALE-BOOT-CHECK FAIL", reason, flush=True)
            assessment = subprocess.run(["/usr/lib/systemd/systemd-bless-boot", "status"],
                                        capture_output=True, text=True)
            if assessment.stdout.strip() == "indeterminate":
                subprocess.run(["systemctl", "--no-block", "reboot"], check=True)
            return 1
        time.sleep(1)


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
