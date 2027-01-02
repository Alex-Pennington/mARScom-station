#!/bin/sh
# Start tools/gps_pps.py detached from the login, at nice 19.
# Output and PID under ~/gps-pps/out/. Run from a fresh ssh login
# (the dialout group must be in the login's groups).
D="$HOME/gps-pps"
mkdir -p "$D/out"
if [ -f "$D/out/pid" ] && kill -0 "$(cat "$D/out/pid")" 2>/dev/null; then
    echo "already running: pid $(cat "$D/out/pid")"
    exit 1
fi
nohup setsid nice -n 19 python3 -I "$D/gps_pps.py" --out-dir "$D/out" --quiet \
    >>"$D/out/log.txt" 2>&1 </dev/null &
echo $! >"$D/out/pid"
echo "started: pid $(cat "$D/out/pid")"
