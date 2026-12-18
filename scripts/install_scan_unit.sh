#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Run the on-air scanner on Gangleri as an enabled user unit, so it starts again
# after a reboot (lingering is on there), with the station's own engine and the link to
# munin's (the overflow engine) as two more (docs/decode-routing.md).
#
#   scripts/install_scan_unit.sh [STORE OPTIONS] --host HOST
#   scripts/install_scan_unit.sh [STORE OPTIONS] --render DIR
#   STORE OPTIONS: [--scan-log FILE] [--rsp2-trace FILE] [--wwv-dir DIR] [--lag-file FILE] [--lqa DIR] [--health DIR]
#                  [--terminal-dir DIR]
#   [--no-overflow]
#
# --no-overflow: no overflow engine (munin is out of the station chain, Alex's ruling).
#   The ale-scan unit sets Environment="GALE_OVERFLOW=" (scripts/ale_scan_gangleri.sh: no
#   overflow engine) and no longer Wants ale-engine-link; ale-engine-link is not enabled or
#   started, and one that is there is disabled and stopped (its unit file is still written,
#   so a later install without the option brings it back).
#
# Services (docs/station-controller.md, "The scanner"): what is scanned, and each service's
# words, captures and spool, come from the service tables (scripts/ale_scan_gangleri.sh reads
# them through tools/scan_set.py). --terminal-dir DIR sets GALE_TERMINAL_DIR, the tables'
# <terminal>, in the scanner, engine and catch-up units (default in the launchers:
# /srv/greybeard-store/greybeard-ale/HOST). The PLAN argument, --world, a service's own store
# option (--<service>-store), --own-call, --words, --captures and --spool are retired and refused,
# named. ale-world.path and
# ale-world-restart.service are retired: a run disables and stops them and writes them no more.
# The scanner unit's reload (systemctl --user reload ale-scan) sends reload-identity to its
# control socket: the identity is read again without a restart.
#
# Run scripts/deploy_gangleri.sh first. sdrplay.service stays disabled: the launcher starts it while it runs and
# stops it on exit.
#
# Six units and two timers, all enabled; everything of record stays on Gangleri, munin is only extra compute (Alex,
# 2026-11-26):
#   ale-engine       scripts/ale_engine_station.sh: the station's own engine on
#                    127.0.0.1:7373, every visit decoded here first; restarted 10 s after
#                    any exit
#   ale-engine-link  ssh -L 127.0.0.1:7374 to munin's ale-engine (Host munin-ale), the
#                    overflow engine; restarted 10 s after any exit, never given up on
#   ale-scan         scripts/ale_scan_gangleri.sh; Wants and After the other two;
#                    TimeoutStopSec=120: a stop waits for a lagging engine (ale-scan, 80 s)
#   ale-lqa          scripts/ale_records_station.sh lqa: the word log into the LQA database
#   ale-health       scripts/ale_records_station.sh health, every 5 min (ale-health.timer)
#   ale-catchup      scripts/ale_catchup_station.sh, every 10 min (ale-catchup.timer): the
#                    fallback's words and captures into the store while everything runs
# The engine is a unit of its own so that a scanner stop reaches it only after the
# scanner has waited for it: one unit would signal both at once.
# Install order (docs/decode-routing.md): stop ale-scan here, deploy munin's engine
# (scripts/deploy_engine.sh) and this host (scripts/deploy_gangleri.sh), then run this,
# which starts the scanner last. Scanner and engines change together: an older scanner
# misreads a newer engine's ACK_REFUSED, and an older engine takes one front end at a time.
# A transient ale-engine-link (systemd-run --unit=ale-engine-link) already running
# is stopped and replaced by the permanent one; the link is down for about a second.
# --render DIR writes the unit files into DIR and touches no host.
#
# The store options set, in the ale-scan unit, where the launcher's outputs go:
#   --scan-log FILE    GALE_SCAN_LOG    ale-scan.log (default local/ale-scan.log)
#   --rsp2-trace FILE  GALE_RSP2_TRACE  the RSP2 trace (default local/rsp2_trace.log)
#   --wwv-dir DIR      GALE_WWV_DIR     ale-scan's WWV clock directory (default local/wwv)
#   --lag-file FILE    GALE_SCAN_LAG_FILE  the scanner's decode lag for gale-rx (ale-scan --lag-file; give
#                                       gale-rx the same path with install_rx_sched.sh --scanner-lag-file)
#   --lqa DIR          GALE_LQA         the LQA database lqa.sqlite (default local)
#   --health DIR       GALE_HEALTH      health.json and health.log (default local)
#   --no-scanner       GALE_NO_SCANNER  ale-health on a host with no scanner: it skips the front end and
#                                       engine checks, so it records ok and exits 0 (tools/ale_health.py)
# Without one the unit does not set it and the launcher keeps its local/ default in the
# repo. They are part of the unit, so run the install again with the same options to
# keep them. While the store is not mounted the launcher writes the local/ defaults
# instead (scripts/ale_scan_gangleri.sh). On Gangleri's data store:
#   --scan-log /srv/greybeard-store/greybeard-ale/gangleri/scan-log/ale-scan.log
#   --rsp2-trace /srv/greybeard-store/greybeard-ale/gangleri/rsp2-trace/rsp2_trace.log
#   --wwv-dir /srv/greybeard-store/greybeard-ale/gangleri/wwv
#   --lqa /srv/greybeard-store/greybeard-ale/gangleri/lqa
#   --health /srv/greybeard-store/greybeard-ale/gangleri/health
set -euo pipefail

case ${1:-} in --* | "") ;; *) echo "a PLAN argument is retired: the scan set comes from the service tables" >&2; exit 2 ;; esac
HOST= RENDER= SCAN_LOG= RSP2_TRACE= WWV_DIR= LAG_FILE= LQA= HEALTH= TERMINAL_DIR= NO_OVERFLOW= NO_SCANNER=
while [ $# -gt 0 ]; do
  case $1 in
    --host) HOST=$2; shift 2 ;;
    --render) RENDER=$2; shift 2 ;;
    --words | --captures | --spool | --world | --*-store | --own-call)
      echo "$1 is retired: each service's folders and identity come from its table (docs/services.md)" >&2; exit 2 ;;
    --terminal-dir) TERMINAL_DIR=$2; shift 2 ;;
    --scan-log) SCAN_LOG=$2; shift 2 ;;
    --rsp2-trace) RSP2_TRACE=$2; shift 2 ;;
    --wwv-dir) WWV_DIR=$2; shift 2 ;;
    --lag-file) LAG_FILE=$2; shift 2 ;;
    --lqa) LQA=$2; shift 2 ;;
    --health) HEALTH=$2; shift 2 ;;
    --no-overflow) NO_OVERFLOW=1; shift ;;
    --no-scanner) NO_SCANNER=1; shift ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
# Environment= lines for the scan unit; a path must be absolute (or ~/), and holds no
# quote, backslash or % (systemd would read them as specifiers or escapes).
ENV_LINES=
env_line() {  # NAME PATH
  local v=$2
  case $v in "~/"*) v="%h/${v#\~/}" ;; /*) ;; *) echo "$1 path must be absolute: $2" >&2; exit 2 ;; esac
  case ${v#%h/} in *[\"\\%]*) echo "$1 path holds a quote, backslash or %: $2" >&2; exit 2 ;; esac
  ENV_LINES+="Environment=\"$1=$v\""$'\n'
}
TERM_ENV=
if [ -n "$TERMINAL_DIR" ]; then env_line GALE_TERMINAL_DIR "$TERMINAL_DIR"; TERM_ENV=$ENV_LINES ENV_LINES=; fi
[ -n "$SCAN_LOG" ] && env_line GALE_SCAN_LOG "$SCAN_LOG"
[ -n "$RSP2_TRACE" ] && env_line GALE_RSP2_TRACE "$RSP2_TRACE"
[ -n "$WWV_DIR" ] && env_line GALE_WWV_DIR "$WWV_DIR"
[ -n "$LAG_FILE" ] && env_line GALE_SCAN_LAG_FILE "$LAG_FILE"
ENV_LINES+=$TERM_ENV
[ -n "$NO_OVERFLOW" ] && ENV_LINES+='Environment="GALE_OVERFLOW="'$'\n'
SCAN_ENV=$ENV_LINES ENV_LINES=
ENGINE_ENV=$TERM_ENV
# The engine's --on-capture hook (tools/modem_verdict.py) is its child and reads GALE_RX_EVENTS from the
# engine's environment: with it on, each burst the hook finds is a line in the receive event log
# (docs/rx-events.md). Only this unit sets it: scripts/deploy_engine.sh (munin) runs no hook.
ENGINE_ENV+='Environment="GALE_RX_EVENTS=1"'$'\n'
[ -n "$LQA" ] && env_line GALE_LQA "$LQA"
LQA_ENV=$ENV_LINES ENV_LINES=
[ -n "$HEALTH" ] && env_line GALE_HEALTH "$HEALTH"
[ -n "$NO_SCANNER" ] && ENV_LINES+='Environment="GALE_NO_SCANNER=1"'$'\n'
HEALTH_ENV=$ENV_LINES
CATCHUP_ENV=$TERM_ENV
ENV_LINES=$SCAN_ENV

link_unit() {
  local engine=${GALE_OVERFLOW_HOST:-ale-overflow}
  [[ $engine =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]] || { echo "invalid GALE_OVERFLOW_HOST" >&2; exit 2; }
  cat <<EOF
[Unit]
Description=greybeard-ale engine link (127.0.0.1:7374 to the overflow engine over ssh: the overflow engine)
After=network-online.target
StartLimitIntervalSec=0

[Service]
ExecStart=/usr/bin/ssh -N -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -L 127.0.0.1:7374:127.0.0.1:7373 $engine
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
EOF
}

engine_unit() {
  cat <<EOF
[Unit]
Description=greybeard-ale station engine (decodes every visit here first; 127.0.0.1:7373)

[Service]
${ENGINE_ENV}ExecStart=%h/greybeard-ale/scripts/ale_engine_station.sh
Restart=always
RestartSec=10
Nice=5
# A stop closes every open capture (headers and sidecars written) before it exits.
TimeoutStopSec=60

[Install]
WantedBy=default.target
EOF
}

lqa_unit() {
  cat <<EOF
[Unit]
Description=greybeard-ale LQA database (follows the station's word log)

[Service]
${LQA_ENV}ExecStart=%h/greybeard-ale/scripts/ale_records_station.sh lqa
StandardOutput=null
Restart=on-failure
RestartSec=30
Nice=10

[Install]
WantedBy=default.target
EOF
}

health_unit() {
  cat <<EOF
[Unit]
Description=greybeard-ale health check

[Service]
Type=oneshot
${HEALTH_ENV}ExecStart=%h/greybeard-ale/scripts/ale_records_station.sh health
StandardOutput=journal
StandardError=journal
SuccessExitStatus=3
EOF
}

health_timer() {
  cat <<'EOF'
[Unit]
Description=greybeard-ale health check every 5 min

[Timer]
OnCalendar=*:0/5
AccuracySec=30s

[Install]
WantedBy=timers.target
EOF
}

catchup_unit() {
  cat <<EOF
[Unit]
Description=greybeard-ale catch-up of the fallback into the data store

[Service]
Type=oneshot
${CATCHUP_ENV}ExecStart=%h/greybeard-ale/scripts/ale_catchup_station.sh
StandardOutput=null
Nice=10
IOSchedulingClass=idle
EOF
}

catchup_timer() {
  cat <<'EOF'
[Unit]
Description=greybeard-ale catch-up of the fallback into the data store, every 10 min

[Timer]
OnCalendar=*:0/10
AccuracySec=60s

[Install]
WantedBy=timers.target
EOF
}

LINK_DEP=" ale-engine-link.service"
[ -n "$NO_OVERFLOW" ] && LINK_DEP=
scan_unit() {
  cat <<EOF
[Unit]
Description=greybeard-ale on-air scanner (RSP2, decoding here first${LINK_DEP:+, remote overflow})
Wants=ale-engine.service$LINK_DEP
After=network-online.target ale-engine.service$LINK_DEP

[Service]
${ENV_LINES}ExecStart=%h/greybeard-ale/scripts/ale_scan_gangleri.sh
# The identity read again without a restart (docs/station-controller.md, "The scanner's socket").
ExecReload=/usr/bin/python3 -I %h/greybeard-ale/tools/gale_ctl.py --control %t/ale-scan.sock reload-identity
Restart=on-failure
RestartSec=30
# On a stop ale-scan waits up to 80 s for a lagging engine to finish the visit in hand.
TimeoutStopSec=120

[Install]
WantedBy=default.target
EOF
}

if [ -n "$RENDER" ]; then
  mkdir -p "$RENDER"
  engine_unit > "$RENDER/ale-engine.service"
  link_unit > "$RENDER/ale-engine-link.service"
  scan_unit > "$RENDER/ale-scan.service"
  lqa_unit > "$RENDER/ale-lqa.service"
  health_unit > "$RENDER/ale-health.service"
  health_timer > "$RENDER/ale-health.timer"
  catchup_unit > "$RENDER/ale-catchup.service"
  catchup_timer > "$RENDER/ale-catchup.timer"
  echo "$RENDER/ale-engine.service $RENDER/ale-engine-link.service $RENDER/ale-scan.service" \
    "$RENDER/ale-lqa.service $RENDER/ale-health.service $RENDER/ale-health.timer" \
    "$RENDER/ale-catchup.service $RENDER/ale-catchup.timer"
  exit 0
fi

[ -n "$HOST" ] || { echo "--host HOST is required" >&2; exit 2; }
R=(ssh -o BatchMode=yes "$HOST")
"${R[@]}" "mkdir -p ~/.config/systemd/user"
# The world path units are retired: disabled and stopped, their files left as they are.
"${R[@]}" "systemctl --user disable -q --now ale-world.path ale-world-restart.service 2>/dev/null; true"
engine_unit | "${R[@]}" "cat > ~/.config/systemd/user/ale-engine.service"
link_unit | "${R[@]}" "cat > ~/.config/systemd/user/ale-engine-link.service"
lqa_unit | "${R[@]}" "cat > ~/.config/systemd/user/ale-lqa.service"
health_unit | "${R[@]}" "cat > ~/.config/systemd/user/ale-health.service"
health_timer | "${R[@]}" "cat > ~/.config/systemd/user/ale-health.timer"
catchup_unit | "${R[@]}" "cat > ~/.config/systemd/user/ale-catchup.service"
catchup_timer | "${R[@]}" "cat > ~/.config/systemd/user/ale-catchup.timer"
scan_unit | "${R[@]}" "cat > ~/.config/systemd/user/ale-scan.service"

# The scanner stops first: a restart of the engine under a running scanner would end its
# visit in hand on the engine's stop. Then the link, the engine, and the scanner again.
"${R[@]}" "systemctl --user stop ale-scan 2>/dev/null; systemctl --user reset-failed ale-scan 2>/dev/null; true"

# The LQA databases' rows with no service: each tagged by its dial, when the dial is in the
# scan plan of exactly one worked service, after the database is copied whole beside it; any
# other row is left untagged and counted. Run with ale-lqa stopped (restarted below).
# Idempotent: a second run changes nothing and copies nothing (tools/lqa_db.py --migrate-service).
"${R[@]}" "systemctl --user stop ale-lqa 2>/dev/null; cd ~/greybeard-ale && for db in ${LQA:+$LQA/lqa.sqlite} \
  local/lqa.sqlite local/fallback/lqa/lqa.sqlite; do [ -f \"\$db\" ] && \
  echo \"LQA service migration \$db: \$(python3 -I tools/lqa_db.py --db \"\$db\" --migrate-service --station-dir ~/greybeard-ale)\"; done; true"

# The link. With --no-overflow it is disabled and stopped (a transient one too), never
# started. Otherwise: a transient unit of the same name shadows the file just written
# (/run/user/UID/systemd/transient comes before ~/.config/systemd/user), so stop it
# and wait for systemd to unload it before the permanent one is started.
if [ -n "$NO_OVERFLOW" ]; then
"${R[@]}" "systemctl --user daemon-reload; systemctl --user disable -q --now ale-engine-link.service 2>/dev/null; \
  systemctl --user stop ale-engine-link.service 2>/dev/null; systemctl --user reset-failed ale-engine-link.service 2>/dev/null; \
  echo ale-engine-link \$(systemctl --user is-enabled ale-engine-link.service 2>/dev/null) \$(systemctl --user is-active ale-engine-link.service)"
else
"${R[@]}" bash -s <<'EOF'
set -u
u=ale-engine-link.service
transient() { [ "$(systemctl --user show -p Transient --value $u)" = yes ]; }
if transient; then
  systemctl --user stop $u; systemctl --user reset-failed $u 2>/dev/null
  for _ in $(seq 20); do transient || break; sleep 0.25; done
  if transient; then
    systemctl --user start $u
    echo "transient $u did not unload; started it again, permanent unit not installed" >&2; exit 1
  fi
fi
systemctl --user daemon-reload && systemctl --user enable -q $u && systemctl --user restart $u && sleep 3 \
  && echo "$u $(systemctl --user is-enabled $u) $(systemctl --user is-active $u) transient=$(systemctl --user show -p Transient --value $u)"
EOF
fi

# The station's engine before the scanner, so its first visits have somewhere to go.
"${R[@]}" "systemctl --user daemon-reload && systemctl --user enable -q ale-engine && \
  systemctl --user restart ale-engine && sleep 2 && echo ale-engine \$(systemctl --user is-active ale-engine)"
"${R[@]}" "systemctl --user daemon-reload && systemctl --user enable -q --now ale-scan && sleep 5 && \
  systemctl --user is-enabled ale-scan && systemctl --user is-active ale-scan"

# The station's records: the LQA follower and the health timer.
"${R[@]}" "systemctl --user daemon-reload && systemctl --user enable -q ale-lqa ale-health.timer ale-catchup.timer && \
  systemctl --user restart ale-lqa && systemctl --user start ale-health.timer ale-catchup.timer && sleep 2 && \
  echo ale-lqa \$(systemctl --user is-active ale-lqa) ale-health.timer \$(systemctl --user is-active ale-health.timer)"
