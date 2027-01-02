#!/bin/sh
# Stop the gps_pps.py started by gps-pps-start.sh.
D="$HOME/gps-pps"
if [ -f "$D/out/pid" ] && kill -0 "$(cat "$D/out/pid")" 2>/dev/null; then
    kill "$(cat "$D/out/pid")" && echo "stopped: pid $(cat "$D/out/pid")"
    rm -f "$D/out/pid"
else
    echo "not running"
fi
