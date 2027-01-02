#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Run Gangleri's GPS PPS reader (tools/gps_pps.py, deployed as ~/gps-pps/gps_pps.py)
# as an enabled user unit, so it starts again after a reboot (lingering is on there).
#
#   scripts/install_gps_unit.sh --host HOST
#   scripts/install_gps_unit.sh --render DIR
#
# One unit, enabled:
#   gps-pps   python3 -I ~/gps-pps/gps_pps.py --out-dir ~/gps-pps/out --quiet,
#             at Nice=19, output appended to ~/gps-pps/out/log.txt,
#             restarted 30 s after a failure
# It is the command scripts/gps-pps-start.sh runs by hand. A hand-started reader
# named by ~/gps-pps/out/pid is stopped first, so two readers never hold ttyACM0.
# The user manager must carry the dialout group; the installer checks and stops if not.
# --render DIR writes the unit file into DIR and touches no host.
set -euo pipefail

HOST= RENDER=
while [ $# -gt 0 ]; do
  case $1 in
    --host) HOST=$2; shift 2 ;;
    --render) RENDER=$2; shift 2 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done

gps_unit() {
  cat <<'EOF'
[Unit]
Description=greybeard-ale GPS PPS clock check (tools/gps_pps.py, Arduino on ttyACM0)

[Service]
ExecStart=/usr/bin/python3 -I %h/gps-pps/gps_pps.py --out-dir %h/gps-pps/out --quiet
Nice=19
StandardOutput=append:%h/gps-pps/out/log.txt
StandardError=inherit
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
EOF
}

if [ -n "$RENDER" ]; then
  mkdir -p "$RENDER"
  gps_unit > "$RENDER/gps-pps.service"
  echo "$RENDER/gps-pps.service"
  exit 0
fi

[ -n "$HOST" ] || { echo "--host HOST is required" >&2; exit 2; }
R=(ssh -o BatchMode=yes "$HOST")
"${R[@]}" "test -f ~/gps-pps/gps_pps.py" || { echo "no ~/gps-pps/gps_pps.py on $HOST" >&2; exit 1; }

# The unit inherits the user manager's groups, not the login's. A manager started
# before the user joined dialout cannot open the port.
"${R[@]}" bash -s <<'EOF'
set -u
gid=$(getent group dialout | cut -d: -f3)
mgr=$(pgrep -u "$(id -u)" -x systemd | head -1)
[ -n "$gid" ] && [ -n "$mgr" ] || { echo "no dialout group or no user manager" >&2; exit 1; }
if ! grep '^Groups:' "/proc/$mgr/status" | tr -s ' \t' '\n' | grep -qx "$gid"; then
  echo "user manager (pid $mgr) lacks dialout; gps-pps.service could not open the port" >&2
  exit 1
fi
EOF

"${R[@]}" "mkdir -p ~/.config/systemd/user ~/gps-pps/out"
gps_unit | "${R[@]}" "cat > ~/.config/systemd/user/gps-pps.service"

# Stop a hand-started reader (gps-pps-start.sh) and any earlier run of the unit,
# then make sure no other gps_pps.py of this user is left holding the port.
"${R[@]}" bash -s <<'EOF'
set -u
u=gps-pps.service
pidf=~/gps-pps/out/pid
systemctl --user stop $u 2>/dev/null; systemctl --user reset-failed $u 2>/dev/null
if [ -f "$pidf" ]; then
  p=$(cat "$pidf")
  if kill -0 "$p" 2>/dev/null && tr '\0' ' ' <"/proc/$p/cmdline" | grep -q gps_pps.py; then
    kill "$p"
    for _ in $(seq 40); do kill -0 "$p" 2>/dev/null || break; sleep 0.25; done
    if kill -0 "$p" 2>/dev/null; then
      echo "hand-started reader pid $p did not exit; unit not started" >&2; exit 1
    fi
    echo "stopped hand-started reader pid $p"
  fi
  rm -f "$pidf"
fi
left=$(pgrep -u "$(id -u)" -f 'python3 .*gps_pps\.py' || true)
if [ -n "$left" ]; then
  echo "another gps_pps.py still runs (pid $left); unit not started" >&2; exit 1
fi
systemctl --user daemon-reload && systemctl --user enable -q --now $u && sleep 5 || exit 1
p=$(systemctl --user show -p MainPID --value $u)
echo "$u $(systemctl --user is-enabled $u) $(systemctl --user is-active $u) pid=$p nice=$(ps -o ni= -p "$p" | tr -d ' ')"
EOF
