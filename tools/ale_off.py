"""Revoke ALE answers once and verify the controller's per-service grants."""

import json
import socket
import sys
import time


def verify(ask):
    """Return (exit code, message): off, unconfirmed, or still granted."""
    r = ask({"cmd": "standing_off", "mode": "ale"})
    if not (r.get("ok") is True and r.get("on") is False):
        return 1, f"not turned off: {r.get('error')}"

    # gale_rx.poll_grants refreshes the snapshot every two seconds. A status
    # reply in flight at revoke can put an older snapshot back in the row.
    deadline = time.monotonic() + 5
    while True:
        s = ask({"cmd": "steps"})
        steps = s.get("steps") if s.get("ok") is True else None
        row = steps.get("ale_answer") if isinstance(steps, dict) else None
        if not isinstance(row, dict):
            return 1, "not read back: steps gave no ALE ANSWER row"
        # ok means ALL services are granted. Even one remaining grant matters.
        granted = row.get("granted", [] if row.get("applies") is False else None)
        if not isinstance(granted, list) or not isinstance(row.get("ok"), bool):
            return 1, "not read back: incomplete ALE ANSWER row"
        if not granted and not row["ok"]:
            return 0, "ALE answers OFF"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 2, "ALE answers still granted after standing_off"
        time.sleep(min(0.25, remaining))


if __name__ == "__main__":
    port = int(sys.argv[2])

    def ask(req):
        with socket.create_connection(("127.0.0.1", port), 15) as sock, sock.makefile("rwb") as f:
            f.write(json.dumps(req).encode() + b"\n")
            f.flush()
            line = f.readline()
            return json.loads(line) if line else {"ok": False, "error": "the core closed the connection"}

    code, words = verify(ask)
    print(words)
    sys.exit(code)
