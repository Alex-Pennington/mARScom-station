#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# install_rx_sched.sh: build gale-rx's decoders and install gale-rx with its systemd user unit on
# the host that holds the FT-897D (Gangleri: --profile gangleri). It NEVER enables or starts the
# unit: the first start opens the radio's CAT port, which needs the first-open safety check in
# docs/rx-scheduler.md. The station's system unit (--profile gangleri) is enabled, to start at boot,
# by scripts/install_rx_root_gangleri.sh; a user unit is never enabled.
#
#   scripts/install_rx_sched.sh [--no-build] [--source DIR] [--modem-source DIR]
#                               [--scu17-serial SER] [--profile gangleri] [HOST OPTIONS]
#   scripts/install_rx_sched.sh [--profile gangleri] [HOST OPTIONS] --render DIR
#
# Builds, out of tree under $GALE_RX_BUILD (default $CLAUDE_JOB_DIR/tmp/rx-sched-build, else
# .tmp/rx-sched-build in this checkout), at nice 19:
#   ale-rx, appc_rx, appc_tx from this repo at $GALE_RX_REF (default HEAD), by git archive
#   m110a_rx, m110d_rx   from the modem source in this repo, third_party/m110-modem (imported
#                        from pennington_m110a_demod; third_party/m110-modem/IMPORTED.md), in
#                        the same archive or tree as the rest: nothing is fetched and no modem
#                        repo is read. BUILD.json's modem_commit is the git tree hash of
#                        third_party/m110-modem at $GALE_RX_REF (12 hex digits; with a plain
#                        tree and no git, this repo's commit as DEPLOYED_COMMIT names it).
#   m110a_tx_file        gale-tx's 110A backend: tools/m110a_tx/m110a_tx_file.cpp of this repo,
#                        linked with the modem's library (m110a_modem) of that same modem source
# Installs into ~/.local/lib/greybeard-ale/rx-sched: gale_rx.py, gale_flac.py, m110a_check.py,
# content_check.py, rx_events.py, daylog.py, cat_guard.py (gale-key's 0xBE guard), radio_mode.py
# (the radio's DIG mode, shared with gale-key) and radio_drivers.py (the radio drivers: protocol
# families, D16); and, for the station controller
# (docs/station-controller.md), services.py (the service tables' one loader), sis.py (the SIS
# codec and server) and gale_tx.py (gale-tx, which builds every burst)
# (from the same archive), bin/, BUILD.json (the two commits, and where each tree came from).
# Before anything is built or installed it refuses when "python3 -I" cannot import numpy and
# scipy (gale_tx.py needs them for every burst), and names the apt-get line as a root step.
# Writes ~/.config/systemd/user/gale-rx.service and runs daemon-reload. With --wireplumber it also installs one WirePlumber rule (below). Nothing else.
# The unit always names gale-tx's backend, GALE_M110A_TX_FILE=.../rx-sched/bin/m110a_tx_file: gale-tx
# runs as gale-rx's child and reads it from the environment.
#
# A tree with no .git (issue 21). scripts/deploy_gangleri.sh ships this repo as a plain tree,
# third_party/m110-modem included, and a station need not hold a clone of anything:
#   --source DIR         install from the greybeard-ale tree DIR as it is, read in place: no git
#                        archive. When the checkout this script is in has no .git, that is the
#                        default, with no option. Its commit is DIR/DEPLOYED_COMMIT (as
#                        deploy_gangleri.sh writes it), else "unknown", and then nothing built
#                        before is reused.
#   --modem-source DIR   build the modem from the tree DIR, in place of third_party/m110-modem.
#                        --modem-commit names the commit DIR is said to be, and BUILD.json says
#                        so ("tree, commit as stated"). When DIR/DEPLOYED_COMMIT is there it must
#                        be that commit, or the install is refused.
#   --scu17-serial SER   the SCU-17's CP2105 USB serial number (ID_SERIAL_SHORT, the one given to
#                        gale-key's installer), written as "scu17-serial" into the private
#                        gale-rx.conf (0600), its other lines kept. "gale_rx.py preflight" and
#                        the CAT port's check refuse without it. With --preflight (the Gangleri
#                        profile sets it) the install is refused unless the file has a serial or
#                        this option gives one. No profile carries a serial: it is the station's.
#                        The file is changed under a lock: flock on the directory that holds it,
#                        waited for up to GALE_CTL_LOCK_WAIT_S (10) s. scripts/install_core.sh
#                        takes the same lock to set core-unit in the same file, so the two at
#                        once do not lose a line. A lock not had in time stops the run before
#                        anything is written, built or installed.
#
# HOST OPTIONS go into the unit as Environment= lines, which win over the private gale-rx.conf
# (gale_rx.py HOST_ENV), so the unit itself names the devices:
#   --cat-port PATH          /dev/scu17-cat (the udev rule's name for interface 00), or a
#                            /dev/serial/by-id/usb-Silicon_Labs_CP2105_...-if00-port0 link. A
#                            ttyUSB/ttyS/ttyACM path, scu17-ptt or interface 01 is refused.
#   --audio-card ID          the SCU-17's ALSA card id (a letter, then letters, digits, _);
#                            never a card index
#   --terminal NAME          the store folder greybeard-ale/NAME
#   --schedule-local DIR     read the schedule by file from DIR (relative to ~), not by scp
#   --decode-cpu-quota P%    the decode unit's CPUQuota
#   --defer-load L           no decode starts while the 1-minute load average is over L
#   --defer-lag-s S --scanner-lag-file F   nor while the scanner's decode lag in F is over S
#   --unit-cpu-quota P%      gale-rx.service's own CPUQuota (recorder, probes; the mover and
#                            the decoder run in their own user units, outside it: issue #14)
#   --wireplumber            install tools/wireplumber/51-greybeard-scu17-off.lua for this user:
#                            the SCU-17's CODEC disabled in PipeWire, the internal card the
#                            default sink (install_rx_root_gangleri.sh installs it system-wide
#                            and for the kiosk user)
#   --core-port N            after each scheduled tune, tell the message core on 127.0.0.1:N the
#                            channel (tuner_channel {channel}: core ask C)
#   --modem-commit SHA       the commit a --modem-source tree is said to be; with no
#                            --modem-source it selects nothing (the modem is third_party/m110-modem)
#   --fetch-modem            nothing to fetch (the modem is in this repo); refused with --modem-source
#   --system-unit GROUP      render a system unit (User= this user, SupplementaryGroups=GROUP)
#                            instead of a user unit, and stage it at
#                            ~/.local/share/greybeard-ale/rx-sched/gale-rx.service for
#                            scripts/install_rx_root_gangleri.sh to install. A user unit cannot
#                            take SupplementaryGroups=, and the CODEC is that group's alone.
#                            Only the system unit is given the control socket
#                            (/run/gale-rx/control.sock, with the SIS sockets beside it): a user
#                            unit serves no SIS and takes no send, and the install says so.
#   --preflight              gale-rx runs the preflight first at every start (GALE_RX_PREFLIGHT=yes,
#                            in the main process, so its exit 2 is not restarted): no start unless ModemManager is
#                            masked or ignores the SCU-17, the SCU-17's interface 01 is not openable
#                            by this user, and the CAT port is interface 00 with the pinned serial
# --profile gangleri sets --cat-port /dev/scu17-cat --audio-card CODEC --terminal gangleri
#   --schedule-local greybeard-ale/local --decode-cpu-quota 150% --defer-load 5.5
#   --wireplumber --preflight --core-port 4100
#   --system-unit scu17-audio. An option after it overrides it. CODEC and 08bb:29b3 are the
#   SCU-17's card id and USB ids as read on Gangleri 2026-11-26. Then run
#   scripts/install_rx_root_gangleri.sh (its root steps, the unit among them).
# --render DIR writes gale-rx.service and the WirePlumber rule into DIR. It builds and installs
# nothing and touches no unit.
set -euo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
LIB=${GALE_RX_LIB:-$HOME/.local/lib/greybeard-ale/rx-sched}
PRIV=$HOME/.local/share/greybeard-ale/private/rx-sched
UNIT_DIR=$HOME/.config/systemd/user
UNIT=gale-rx.service
REF=${GALE_RX_REF:-HEAD}
if [ -n "${GALE_RX_BUILD:-}" ]; then BUILD=$GALE_RX_BUILD
elif [ -n "${CLAUDE_JOB_DIR:-}" ]; then BUILD=$CLAUDE_JOB_DIR/tmp/rx-sched-build
else BUILD=$REPO/.tmp/rx-sched-build; fi
# The live unit outlives the session that installs it, so its work dir is never a session's job dir:
# GALE_RX_WORK when given, else none in the unit (gale-rx then uses work/ in its private store).
WORK=${GALE_RX_WORK:-}
# How long the lock on gale-rx.conf's directory is waited for: the lock, and the setting, of
# scripts/install_core.sh (its ctl_fns), which changes the same file.
CTL_LOCK_WAIT_S=${GALE_CTL_LOCK_WAIT_S:-10}
NO_BUILD= FETCH= RENDER= SOURCE= MODEM_SOURCE= SCU17_SERIAL=
CAT_PORT= AUDIO_CARD= TERMINAL= SCHED_LOCAL= DECODE_QUOTA= DEFER_LOAD= DEFER_LAG= LAG_FILE= UNIT_QUOTA= WP=
PREFLIGHT= CORE_PORT= SYS_GROUP= MODEM_COMMIT=
say() { echo "install_rx_sched: $*" >&2; }
die() { say "$*"; exit 2; }
need() { [ $# -ge 2 ] && [ -n "$2" ] || die "$1 needs a value"; }
while [ $# -gt 0 ]; do
  case $1 in
    --no-build) NO_BUILD=1; shift ;;
    --fetch-modem) FETCH=1; shift ;;
    --render) need "$@"; RENDER=$2; shift 2 ;;
    --source) need "$@"; SOURCE=$2; shift 2 ;;
    --modem-source) need "$@"; MODEM_SOURCE=$2; shift 2 ;;
    --scu17-serial) need "$@"; SCU17_SERIAL=$2; shift 2 ;;
    --profile)
      need "$@"
      [ "$2" = gangleri ] || die "unknown profile $2 (the one profile is gangleri)"
      CAT_PORT=/dev/scu17-cat AUDIO_CARD=CODEC TERMINAL=$2 SCHED_LOCAL=greybeard-ale/local
      DECODE_QUOTA=150% DEFER_LOAD=5.5 WP=1 PREFLIGHT=1 CORE_PORT=4100
      SYS_GROUP=scu17-audio
      shift 2 ;;
    --cat-port) need "$@"; CAT_PORT=$2; shift 2 ;;
    --audio-card) need "$@"; AUDIO_CARD=$2; shift 2 ;;
    --terminal) need "$@"; TERMINAL=$2; shift 2 ;;
    --schedule-local) need "$@"; SCHED_LOCAL=$2; shift 2 ;;
    --decode-cpu-quota) need "$@"; DECODE_QUOTA=$2; shift 2 ;;
    --defer-load) need "$@"; DEFER_LOAD=$2; shift 2 ;;
    --defer-lag-s) need "$@"; DEFER_LAG=$2; shift 2 ;;
    --scanner-lag-file) need "$@"; LAG_FILE=$2; shift 2 ;;
    --unit-cpu-quota) need "$@"; UNIT_QUOTA=$2; shift 2 ;;
    --wireplumber) WP=1; shift ;;
    --preflight) PREFLIGHT=1; shift ;;
    --core-port) need "$@"; CORE_PORT=$2; shift 2 ;;
    --modem-commit) need "$@"; MODEM_COMMIT=$2; shift 2 ;;
    --system-unit) need "$@"; SYS_GROUP=$2; shift 2 ;;
    *) die "unknown option $1 (see the head of $0)" ;;
  esac
done

# The station user installs; never root, never under sudo (the unit and the paths are that user's).
if [ "$(id -u)" = 0 ] || [ -n "${SUDO_USER:-}" ]; then
  die "run as the station user, not as root or under sudo (scripts/install_rx_root_gangleri.sh does the root steps)"
fi

# The devices by fixed name only: never a ttyUSB number, never interface 01, never a card index.
if [ -n "$CAT_PORT" ]; then
  case $CAT_PORT in
    *[Pp][Tt][Tt]* | *-if01-* | *ttyUSB* | *ttyS* | *ttyACM*) BAD=1 ;;
    /dev/scu17-cat | /dev/serial/by-id/usb-Silicon_Labs_CP2105_*-if00-port0) BAD= ;;
    *) BAD=1 ;;
  esac
  [ -z "$BAD" ] || die "--cat-port $CAT_PORT refused: only /dev/scu17-cat or a by-id ...-if00-port0 link (interface 00, CAT)"
fi
[ -z "$AUDIO_CARD" ] || [[ $AUDIO_CARD =~ ^[A-Za-z][A-Za-z0-9_]{0,31}$ ]] \
  || die "--audio-card $AUDIO_CARD refused: the card id by name (a letter, then letters, digits, _), never an index"
[ -z "$TERMINAL" ] || [[ $TERMINAL =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]] || die "--terminal $TERMINAL refused"
[ -z "$SCHED_LOCAL" ] || [[ $SCHED_LOCAL =~ ^[A-Za-z0-9_./-]+$ && $SCHED_LOCAL != *..* ]] \
  || die "--schedule-local $SCHED_LOCAL refused"
for q in "$DECODE_QUOTA" "$UNIT_QUOTA"; do
  [ -z "$q" ] || [[ $q =~ ^[1-9][0-9]{0,3}%$ ]] || die "CPU quota $q refused: a percentage such as 150%"
done
for n in "$DEFER_LOAD" "$DEFER_LAG"; do
  [ -z "$n" ] || { [[ $n =~ ^[0-9]+(\.[0-9]+)?$ ]] && ! [[ $n =~ ^0+(\.0+)?$ ]]; } \
    || die "defer limit $n refused: a number over 0"
done
[ -z "$LAG_FILE" ] || [[ $LAG_FILE =~ ^/[A-Za-z0-9_./-]+$ ]] || die "--scanner-lag-file must be an absolute path"
[ -z "$MODEM_COMMIT" ] || [[ $MODEM_COMMIT =~ ^[0-9a-f]{40}$ ]] \
  || die "--modem-commit $MODEM_COMMIT refused: the full 40-character commit SHA"
[ -z "$CORE_PORT" ] || { [[ $CORE_PORT =~ ^[1-9][0-9]{0,4}$ ]] && [ "$CORE_PORT" -lt 65536 ]; } \
  || die "--core-port $CORE_PORT refused: a TCP port number"
[ -z "$SYS_GROUP" ] || { [[ $SYS_GROUP =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] && [ "$SYS_GROUP" != gale-ptt ] \
  && [ "$SYS_GROUP" != dialout ]; } || die "--system-unit $SYS_GROUP refused: a group name, never gale-ptt or dialout"
[ -z "$SCU17_SERIAL" ] || [[ $SCU17_SERIAL =~ ^[A-Za-z0-9]{1,32}$ ]] \
  || die "--scu17-serial refused: letters and digits only (the CP2105's ID_SERIAL_SHORT)"
[[ $CTL_LOCK_WAIT_S =~ ^[0-9]+$ ]] || die "GALE_CTL_LOCK_WAIT_S must be a number of seconds"
# A plain tree in place of a git checkout (issue 21). This checkout with no .git is one itself.
tree_commit() {  # DIR: the commit DIR/DEPLOYED_COMMIT names (7 to 40 hex digits), else nothing
  [ -f "$1/DEPLOYED_COMMIT" ] || return 0
  local c
  c=$(tr -d '[:space:]' < "$1/DEPLOYED_COMMIT")
  [[ $c =~ ^[0-9a-f]{7,40}$ ]] || die "$1/DEPLOYED_COMMIT does not hold a commit: refused"
  printf %s "$c"
}
if [ -z "$SOURCE" ] && [ ! -e "$REPO/.git" ]; then SOURCE=$REPO; fi
if [ -n "$SOURCE" ]; then
  [ -f "$SOURCE/CMakeLists.txt" ] && [ -f "$SOURCE/tools/gale_rx.py" ] \
    || die "--source $SOURCE refused: not a greybeard-ale tree (no CMakeLists.txt, or no tools/gale_rx.py)"
  SOURCE=$(cd "$SOURCE" && pwd)
fi
if [ -n "$MODEM_SOURCE" ]; then
  [ -z "$FETCH" ] || die "--fetch-modem has no use with --modem-source"
  [ -f "$MODEM_SOURCE/CMakeLists.txt" ] || die "--modem-source $MODEM_SOURCE refused: not a modem tree (no CMakeLists.txt)"
  MODEM_SOURCE=$(cd "$MODEM_SOURCE" && pwd)
fi

# The unit's Environment= lines (gale_rx.py HOST_ENV) and its own CPU quota.
ENV_HOST=
env_host() { [ -z "$2" ] || ENV_HOST+="Environment=$1=$2"$'\n'; }
[ -z "$WORK" ] || env_host GALE_RX_WORK "$WORK"
env_host GALE_RX_CAT_PORT "$CAT_PORT"
env_host GALE_RX_AUDIO_CARD "$AUDIO_CARD"
env_host GALE_RX_TERMINAL "$TERMINAL"
[ -z "$SCHED_LOCAL" ] || { env_host GALE_RX_SCHEDULE_HOST local; env_host GALE_RX_SCHEDULE_PATH "$SCHED_LOCAL"; }
env_host GALE_RX_DECODE_CPU_QUOTA "$DECODE_QUOTA"
env_host GALE_RX_DEFER_LOAD "$DEFER_LOAD"
env_host GALE_RX_DEFER_LAG_S "$DEFER_LAG"
env_host GALE_RX_SCANNER_LAG_FILE "$LAG_FILE"
env_host GALE_RX_CORE_PORT "$CORE_PORT"
# A system unit runs as this user, with the CODEC's group added, and reaches this user's systemd
# manager (the decode and mover units: systemd-run --user) through its runtime directory.
LIBX='%h/.local/lib/greybeard-ale/rx-sched'
SYS_LINES= TARGET=default.target
if [ -n "$SYS_GROUP" ]; then
  U_ID=$(id -u)
  SYS_LINES="User=$(id -un)"$'\n'"Group=$(id -gn)"$'\n'"SupplementaryGroups=$SYS_GROUP"$'\n'
  # The control socket's directory: /run/gale-rx, this user's, 0700; the socket in it is 0600.
  SYS_LINES+="RuntimeDirectory=gale-rx"$'\n'"RuntimeDirectoryMode=0700"$'\n'
  env_host GALE_RX_CONTROL_SOCKET /run/gale-rx/control.sock
  env_host XDG_RUNTIME_DIR "/run/user/$U_ID"
  env_host DBUS_SESSION_BUS_ADDRESS "unix:path=/run/user/$U_ID/bus"
  LIBX="$HOME/.local/lib/greybeard-ale/rx-sched"
  TARGET=multi-user.target
fi
if [ -n "$PREFLIGHT" ]; then
  # `gale_rx.py run` runs the preflight itself, first, before anything reads the port, and exits 2
  # when it refuses. In the main process, so RestartPreventExitStatus=2 holds: a refusal stops the
  # unit with no restart. Not an ExecStartPre=: systemd.service(5) says RestartPreventExitStatus=
  # "has no effect on processes configured via ExecStartPre=", so a refusing ExecStartPre= was
  # restarted every RestartSec= until the start limit failed the unit.
  env_host GALE_RX_PREFLIGHT yes
fi
# gale-rx runs gale-tx with the transmit backends this install builds into bin/.
env_host GALE_M110A_TX_FILE "$LIBX/bin/m110a_tx_file"
env_host GALE_APPC_TX "$LIBX/bin/appc_tx"
env_host GALE_M110D_TX "$LIBX/bin/m110d_tx"
QUOTA_LINE=
[ -z "$UNIT_QUOTA" ] || QUOTA_LINE="CPUQuota=$UNIT_QUOTA"

render_unit() {
  cat <<EOF
[Unit]
Description=gale-rx: the station controller, FT-897D scheduler and recorder (it keys through gale-key alone; docs/station-controller.md)
After=sound.target
# A unit that keeps crashing stops after 5 starts in 10 minutes, instead of reopening the CAT port
# (and pulsing RTS/DTR at each open) every 30 s for ever. Reset with: systemctl --user reset-failed gale-rx
StartLimitIntervalSec=600
StartLimitBurst=5

[Service]
${SYS_LINES}${ENV_HOST}ExecStart=/usr/bin/python3 -I $LIBX/gale_rx.py run
Restart=on-failure
RestartSec=30
# Exit 2 is a refusal (the preflight, wrong port identity, no card, bad setting): restarting will
# not fix it, and systemd does not restart it. A crash (exit 1, or a signal) is restarted.
RestartPreventExitStatus=2
# The capture runs at Nice=0: it is light (docs/rx-scheduler.md section 4a) and must never wait.
# Decodes run in their own unit (gale-rx-decode) at nice 19, I/O idle, CPUWeight=idle.
Nice=0
TimeoutStopSec=20
${QUOTA_LINE}

[Install]
WantedBy=$TARGET
EOF
}

# WirePlumber 0.4 reads Lua fragments, 0.5 reads .conf fragments; both disable the device.
# The WirePlumber rule is a tracked file (WirePlumber 0.4's Lua fragments: Gangleri runs 0.4.17).
WP_RULE=$REPO/tools/wireplumber/51-greybeard-scu17-off.lua

if [ -n "$RENDER" ]; then
  mkdir -p "$RENDER"
  render_unit > "$RENDER/$UNIT"
  if [ -n "$WP" ]; then cp "$WP_RULE" "$RENDER/"; fi
  say "rendered into $RENDER; nothing built, installed or reloaded"
  exit 0
fi

# gale-tx (gale_tx.py, beside gale-rx) builds every burst and imports numpy and scipy. Asked of
# the isolated interpreter, as the unit runs it (python3 -I: no user site). Checked before
# anything is built or installed; a package is a root step, never taken here.
python3 -I -c 'import numpy, scipy.io.wavfile, scipy.signal' 2>/dev/null \
  || die "python3 -I cannot import numpy and scipy, which gale-tx needs for every burst: nothing installed. A root step, for whoever routes them: sudo apt-get install python3-numpy python3-scipy"

# The SCU-17's serial, in the private gale-rx.conf: gale-rx pins its CAT port to it, and the
# preflight refuses without it. Checked before anything is built or installed.
CONF=$PRIV/gale-rx.conf
HAVE_SERIAL=
if [ -f "$CONF" ]; then
  HAVE_SERIAL=$(sed -n 's/^[[:space:]]*scu17-serial[[:space:]]*=[[:space:]]*\([A-Za-z0-9]*\).*/\1/Ip' "$CONF" | tail -1)
fi
if [ -n "$PREFLIGHT" ] && [ -z "$SCU17_SERIAL" ] && [ -z "$HAVE_SERIAL" ]; then
  die "--preflight: scu17-serial is not in $CONF, and gale_rx.py preflight refuses without it: give --scu17-serial SER (the SCU-17's CP2105 serial, ID_SERIAL_SHORT)"
fi

mkdir -p "$BUILD/tmp"
export TMPDIR=$BUILD/tmp
mkdir -p -m 700 "${PRIV%/*}"
mkdir -p -m 700 "$PRIV"
if [ -n "$SCU17_SERIAL" ] && [ "$SCU17_SERIAL" != "$HAVE_SERIAL" ]; then
  # Under the lock scripts/install_core.sh takes when it sets core-unit in this file (ctl_fns):
  # flock on the directory that holds it, held from before the file is read until the new one
  # is renamed over it. The file is replaced by rename, so a lock on the file would be on the
  # old copy; the directory stays. Without the lock nothing is written.
  exec 9< "$PRIV"
  flock -w "$CTL_LOCK_WAIT_S" 9 \
    || die "the lock on $PRIV was not had in $CTL_LOCK_WAIT_S s: another installer is changing gale-rx.conf. Nothing written, nothing installed"
  # Every other line is kept; the file is replaced whole, 0600.
  NEW=$(mktemp "$PRIV/.gale-rx.conf.XXXXXX")
  # Whatever stops the run before the rename, the half-made copy (it may hold the serial) goes.
  trap 'rm -f -- "$NEW"' EXIT
  # grep's exit 1 is "no other line"; anything else is an error, and the file is left as it was.
  { [ ! -f "$CONF" ] || grep -vi '^[[:space:]]*scu17-serial[[:space:]]*=' "$CONF" || [ $? = 1 ]
    echo "scu17-serial = $SCU17_SERIAL"; } > "$NEW"
  chmod 600 "$NEW"
  mv -f "$NEW" "$CONF"
  trap - EXIT
  exec 9<&-  # the lock is let go
  say "scu17-serial written into $CONF"
fi

# The modem commit, only for a --modem-source tree: --modem-commit, else "modem-commit" in the
# private gale-rx.conf. The default modem, third_party/m110-modem, is named by its tree below.
PIN=$MODEM_COMMIT
if [ -z "$PIN" ] && [ -n "$MODEM_SOURCE" ] && [ -f "$CONF" ]; then
  PIN=$(sed -n 's/^[[:space:]]*modem-commit[[:space:]]*=[[:space:]]*\([0-9a-fA-F]\{7,40\}\).*/\1/p' "$CONF" | tail -1)
fi
[ -z "$MODEM_COMMIT" ] || [ -n "$MODEM_SOURCE" ] || say "--modem-commit selects nothing without --modem-source: the modem is third_party/m110-modem"
[ -z "$FETCH" ] || say "--fetch-modem: nothing to fetch, the modem is in this repo"
# This repo's tree: a plain tree read in place, or git archive of the checkout at $REF.
CLEAN= MCLEAN=
if [ -n "$SOURCE" ]; then
  SRC=$SOURCE SRC_FROM=tree
  SHA=$(tree_commit "$SRC")
  # A build directory belongs to one tree at one commit. With no commit known, the build is
  # made clean, so that nothing built from another state of the tree is reused.
  AB=$BUILD/ale-build/tree-${SHA:-unknown}-$(printf %s "$SRC" | cksum | cut -d' ' -f1)
  [ -n "$SHA" ] || CLEAN=--clean-first
  SHA=${SHA:-unknown}
  say "installing from the tree $SRC as it is (commit $SHA): no git archive"
else
  SRC_FROM=git
  SHA=$(git -C "$REPO" rev-parse --short=12 "$REF")
  SRC=$BUILD/src/$SHA AB=$BUILD/ale-build/$SHA
  if [ ! -f "$SRC/CMakeLists.txt" ]; then
    mkdir -p "$SRC"
    git -C "$REPO" archive --format=tar "$SHA" | tar -x -C "$SRC"
  fi
fi
MODEM_FROM=

if [ -z "$NO_BUILD" ]; then
  if [ -n "$MODEM_SOURCE" ]; then
    # A tree named by the caller: there is no repo to check the commit against. Its own marker,
    # when it has one, must be the modem commit; otherwise BUILD.json records that the commit is
    # as stated.
    MARK=$(tree_commit "$MODEM_SOURCE")
    PIN=${PIN:-${MARK:-unknown}}
    PIN=${PIN,,}
    if [ -n "$MARK" ] && [ "${PIN#"$MARK"}" = "$PIN" ] && [ "${MARK#"$PIN"}" = "$MARK" ]; then
      die "modem tree $MODEM_SOURCE is marked as commit $MARK, not the modem commit $PIN: refused"
    fi
    # Unmarked, nothing says the tree is what it was at the last build: it is built clean.
    MODEM_FROM="tree, marked $MARK" MCLEAN=
    [ -n "$MARK" ] || MODEM_FROM="tree, commit as stated" MCLEAN=--clean-first
    PIN=${PIN:0:12}
    MSRC=$MODEM_SOURCE
    MB=$BUILD/modem-build/tree-$PIN-$(printf %s "$MSRC" | cksum | cut -d' ' -f1)
    say "the modem from the tree $MSRC as it is, said to be commit $PIN (${MODEM_FROM#tree, })"
  else
    # The modem is in this repo's own tree (the archive or plain tree above): third_party/m110-modem.
    MSRC=$SRC/third_party/m110-modem
    [ -f "$MSRC/CMakeLists.txt" ] || { say "no modem source at $MSRC (third_party/m110-modem): nothing installed"; exit 1; }
    if [ "$SRC_FROM" = git ]; then
      # Named by its git tree hash: the same modem source keeps its build across greybeard-ale commits.
      PIN=$(git -C "$REPO" rev-parse --short=12 "$SHA:third_party/m110-modem")
      MODEM_FROM=in-tree MB=$BUILD/modem-build/$PIN
    else
      # A plain tree has no git to hash with: the modem is this tree's, so it is named by this
      # tree's commit, as stated by DEPLOYED_COMMIT.
      PIN=$SHA
      MODEM_FROM="in-tree, tree" MB=$BUILD/modem-build/tree-$SHA-$(printf %s "$MSRC" | cksum | cut -d' ' -f1)
      if [ -n "$CLEAN" ]; then MCLEAN=--clean-first; fi
    fi
    say "the modem from third_party/m110-modem in this repo ($MODEM_FROM $PIN)"
  fi
  # No content check, no install: without it no 110A decode is ever verified. Checked before
  # anything is built or installed.
  [ -f "$MSRC/test/rx/reencode_check.py" ] \
    || { say "modem $PIN has no test/rx/reencode_check.py: the 110A content check is missing; nothing installed"; exit 1; }
  # nice 19: on Gangleri the build shares the CPU with the scanner, which comes first.
  say "building m110a_rx, m110d_rx, m110d_tx, modem_tx_wav and the modem library at modem $PIN"
  cmake -S "$MSRC" -B "$MB" -DCMAKE_BUILD_TYPE=Release >/dev/null
  nice -n 19 cmake --build "$MB" $MCLEAN --target m110a_rx m110d_rx m110d_tx modem_tx_wav m110a_modem -j"${GALE_JOBS:-2}" >/dev/null
  # gale-tx's 110A backend (docs/gale-tx.md, "Backends"), as tools/m110a_tx/build.sh builds it: this
  # repo's source, the modem's headers and library at the one modem commit.
  [ -f "$MB/libm110a_modem.a" ] || { say "the modem build made no libm110a_modem.a in $MB"; exit 1; }
  TB=$BUILD/tx-build/$SHA-$PIN
  mkdir -p "$TB"
  say "building m110a_tx_file at greybeard-ale $SHA, modem $PIN"
  nice -n 19 g++ -std=c++17 -O2 -D_USE_MATH_DEFINES -I"$MSRC" -I"$MSRC/src" \
    "$SRC/tools/m110a_tx/m110a_tx_file.cpp" "$MB/libm110a_modem.a" -lpthread -o "$TB/m110a_tx_file"
  say "building ale-rx, appc_rx and appc_tx at greybeard-ale $SHA"
  cmake -S "$SRC" -B "$AB" -DCMAKE_BUILD_TYPE=Release >/dev/null
  nice -n 19 cmake --build "$AB" $CLEAN --target ale-rx appc_rx appc_tx -j"${GALE_JOBS:-2}" >/dev/null
  if [ -f "$SRC/third_party/melpe/CMakeLists.txt" ]; then
    VB=$BUILD/melpe-build/$SHA
    cmake -S "$SRC/third_party/melpe" -B "$VB" -DCMAKE_BUILD_TYPE=Release >/dev/null
    nice -n 19 cmake --build "$VB" --target gale_melpe_stream -j"${GALE_JOBS:-2}" >/dev/null
    install -D -m 755 "$VB/libgale_melpe_stream.so" "$LIB/libgale_melpe_stream.so"
  fi
  mkdir -p "$LIB/bin"
  install -m 755 "$MB/bin/m110a_rx" "$MB/bin/m110d_rx" "$MB/bin/m110d_tx" "$MB/bin/modem_tx_wav" "$TB/m110a_tx_file" "$LIB/bin/"
  # The 110A content check, from the same modem commit as m110a_rx (docs/rx-scheduler.md section 4).
  install -m 644 "$MSRC/test/rx/reencode_check.py" "$LIB/bin/reencode_check.py"
  ALE=$(find "$AB" -maxdepth 2 -type f -name ale-rx -perm -u+x | head -1)
  [ -n "$ALE" ] || { say "the build made no ale-rx in $AB"; exit 1; }
  install -m 755 "$ALE" "$LIB/bin/ale-rx"
  # 110B Appendix C (third_party/m110b-appc); gale-rx runs it when it is in bin/.
  for appc_bin in appc_rx appc_tx; do
    APPC=$(find "$AB" -maxdepth 2 -type f -name "$appc_bin" -perm -u+x | head -1)
    [ -n "$APPC" ] || { say "the build made no $appc_bin in $AB"; exit 1; }
    install -m 755 "$APPC" "$LIB/bin/$appc_bin"
  done
fi

mkdir -p "$LIB"
install -m 644 "$SRC/tools/gale_rx.py" "$SRC/tools/burst_meta.py" "$SRC/tools/gale_flac.py" "$SRC/tools/m110a_check.py" \
  "$SRC/tools/content_check.py" "$SRC/tools/rx_events.py" "$SRC/tools/daylog.py" \
  "$SRC/tools/cat_guard.py" "$SRC/tools/radio_mode.py" "$SRC/tools/radio_drivers.py" "$SRC/tools/frontend_set.py" "$SRC/tools/radio_frontend.py" \
  "$SRC/tools/services.py" "$SRC/tools/sis.py" "$SRC/tools/gale_tx.py" "$LIB/"
for voice_module in gale_voice.py gale_melpe.py; do
  if [ -f "$SRC/tools/$voice_module" ]; then
    install -m 644 "$SRC/tools/$voice_module" "$LIB/"
  fi
done
# gale_cat.py was for cat-backend = hamlib, which gale-rx now refuses: an old copy is left unused.
# The scanner under the controller (docs/station-controller.md, "The scanner"): its driver side and the
# scan set it builds from the tables, with the merge and schedule tools that build reads.
install -m 644 "$SRC/tools/scan_driver.py" "$SRC/tools/scan_set.py" "$SRC/tools/merge_plan.py" "$SRC/tools/channels.py" \
  "$SRC/tools/qrg_plan.py" "$SRC/tools/ale_schedule.py" "$LIB/"
# The sound cards of the radios and their levels (issues #122, #123): the controller's audio setup and the
# mixer helper it shares with the radio head.
install -m 644 "$SRC/tools/audio_setup.py" "$SRC/tools/alsa_inventory.py" "$LIB/"
# ALE link control under the controller (docs/station-controller.md, "ALE link control").
install -m 644 "$SRC/tools/ale_ctl.py" "$SRC/tools/ale_rlsu.py" "$SRC/tools/live_110a.py" "$LIB/"
# repo_source and modem_source say where each tree came from: "git" (git archive of a commit the
# repo holds) or "tree" (a plain tree, whose commit is its marker's or as stated, never checked).
# With --no-build no modem is built: the binaries in bin/ stay, and modem_source says so.
printf '{"repo_commit": "%s", "repo_source": "%s", "modem_commit": "%s", "modem_source": "%s", "installed_utc": "%s"}\n' \
  "$SHA" "$SRC_FROM" "$PIN" "${MODEM_FROM:-not built by this install}" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$LIB/BUILD.json"

if [ -n "$SYS_GROUP" ]; then
  # Staged for install_rx_root_gangleri.sh, which installs it as /etc/systemd/system/gale-rx.service.
  STAGE=$HOME/.local/share/greybeard-ale/rx-sched
  mkdir -p "$STAGE"
  render_unit > "$STAGE/$UNIT"
  [ ! -e "$UNIT_DIR/$UNIT" ] || say "a user unit $UNIT_DIR/$UNIT is there too: remove it (two units, one radio)"
else
  mkdir -p "$UNIT_DIR"
  render_unit > "$UNIT_DIR/$UNIT"
fi
if [ -n "$WP" ]; then
  if wireplumber --version 2>/dev/null | grep -q 'libwireplumber 0\.4'; then
    install -D -m 644 "$WP_RULE" "$HOME/.config/wireplumber/main.lua.d/$(basename "$WP_RULE")"
    say "installed the WirePlumber rule for this user; it takes effect at this session's next WirePlumber start"
  else
    say "WirePlumber here is not 0.4: the rule (a 0.4 Lua fragment) is not installed; nothing else changed"
  fi
fi
if [ -n "$SYS_GROUP" ]; then
  say "installed $LIB (greybeard-ale $SHA, modem $PIN); system unit staged at $STAGE/$UNIT for"
  say "scripts/install_rx_root_gangleri.sh, which installs and enables it (starts at boot); not enabled or started here"
else
  systemctl --user daemon-reload
  say "installed $LIB (greybeard-ale $SHA, modem $PIN) and $UNIT_DIR/$UNIT; NOT enabled, NOT started"
  say "start (after the first-open safety check): systemctl --user start gale-rx"
  # Only a system unit is given the control socket (RuntimeDirectory, /run/gale-rx). A user
  # unit schedules and records, and takes no send: said here, not left to be found out.
  say "note: a user unit is given no control socket: this gale-rx serves no SIS, so no core sends through it. The station's unit is --system-unit GROUP, whose sockets are in /run/gale-rx, where scripts/install_core.sh looks for the controller (or set control-socket in gale-rx.conf)"
fi
