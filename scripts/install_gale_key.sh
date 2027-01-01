#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Install gale-key, the station's one keying service, on the station host itself (docs/gale-tx.md,
# "gale-key: install procedure"). Run it on the station as the station user, who has sudo -n.
#
#   scripts/install_gale_key.sh --ptt-line rts|dtr --audio-card NAME --audio-group GROUP --scu17-serial SER [options]
#   scripts/install_gale_key.sh --dry-run ...
#   scripts/install_gale_key.sh --help
#
# Installer settings:
#   --ptt-line rts|dtr   the PTT line on the SCU-17's Standard COM port. It must match switch S1001
#                        inside the SCU-17. Required: there is no default
#   --cat-ptt on|off     CAT PTT (08/88 on the CAT port) in place of the line. Off by default: CAT
#                        PTT gets past a kill switch on the PTT line
#   --cat-port PATH      the CAT port (the Enhanced COM port, USB interface 00): /dev/scu17-cat, the
#                        rule's fixed name (default), or a /dev/serial/by-id/...-if00-... path
#   --audio-card NAME    the ALSA card name of the radio's audio interface (CODEC), never an index
#   --user USER          the station user: the service runs as it, and the CAT port's ACL names it
#                        (default: who runs this)
#   --scu17-serial SER   the SCU-17's CP2105 USB serial number (ID_SERIAL_SHORT). Required: the
#                        CP2105 (10c4:ea70) is a generic chip, and without the serial any CP2105
#                        device would get /dev/scu17-ptt, root:gale-ptt, and start gale-key
#   --audio-group GROUP  the group that has the radio's audio card (CODEC), scu17-audio on the
#                        station; the service gets it as a supplementary group. Required: there is no
#                        default. Align it with the card's udev rule
#   --channel-plan PATH, and any other --*-plan PATH: retired, taken and ignored for one release
#                        with a NOTE, and never written into the host file: the channels come from
#                        the station controller (docs/gale-tx.md; docs/station-controller.md)
#   --outbox DIR         the outbox gale-key keys from. Default: /var/lib/gale-rx/outbox, the station
#                        controller's spool, where gale-rx writes every burst it orders keyed
#                        (docs/station-controller.md, "The burst"). Always written into the host file,
#                        in one spelling (no slash at its end, no //, . or ..). A reinstall that
#                        changes the outbox an installed host file names says so (NOTE the outbox
#                        CHANGES): a rerun with no --outbox moves an older station's outbox to the
#                        spool, and a core from before the controller's link then cannot send
#
# Before anything is changed it refuses when python3-serial, python3-numpy or python3-scipy is not
# installed, and prints the apt-get line as a root step. It never installs a package.
# The PTT line and CAT PTT go into the host file as the installer's values. The operator's kiosk
# settings, which the core writes to the station settings file, take their place once written.
#
# What it does (with sudo -n); a file it replaces goes first to /var/backups/gale-key/<UTC>-<pid>/:
#   1. the system group gale-ptt (groupadd --system). It refuses when the station user, or any
#      user, is in it, as a member or by its primary group: only the service's processes may open
#      the PTT port;
#   2. /usr/local/lib/greybeard-ale/gale_key.py from this checkout, with cat_guard.py, radio_mode.py, gale_msg.py
#      and services.py (the service tables' one loader) beside it (it imports them), and
#      /usr/local/bin/gale-key linked to it; the controller's spool /var/lib/gale-rx/outbox, the
#      station user's, 0700, in /var/lib/gale-rx (root's, 0755): gale-rx and gale-key both run as
#      that user (a spool there already keeps what it holds; an --outbox elsewhere is not made); and the state
#      directory /var/lib/gale-key, root:gale-ptt 3770 (setgid, and sticky so a gale-ptt writer cannot
#      rename or remove root's markers), for the markers and the key log. The station
#      user cannot reach it; the service writes the key log through gale-ptt; only root's CLI steps
#      write markers;
#   3. /etc/udev/rules.d/99-greybeard-scu17.rules (ModemManager off the SCU-17) and
#      99-greybeard-scu17-ports.rules, rendered from tools/udev/ with the user and the serial:
#      /dev/scu17-cat (interface 00, an ACL for the station user) and /dev/scu17-ptt (interface 01,
#      root:gale-ptt 0660, gale-key.service wanted when it is added). Then udevadm control --reload.
#      Never udevadm trigger: a trigger re-runs the add events with the radio connected.
#      The older 99-greybeard-scu17-cat.rules (a fixed user and serial) is not installed; one
#      found on the host is left in place and named in the output;
#   4. /etc/greybeard-ale/gale-key.conf, the host file (root, 0644);
#   5. /etc/systemd/system/gale-key.service: User=the station user, SupplementaryGroups=gale-ptt
#      dialout and the audio group (systemd gives these groups to the service's processes alone;
#      the station user is in none of them because of this), Restart=always with a backoff (2 s,
#      rising to 60 s; it never gives up), WantedBy=multi-user.target;
#   6. /etc/systemd/system/gale-key-approver.service: the root approver (gale-key --approver,
#      docs/gale-tx.md, "The approver"), User=root, Group=gale-ptt, its socket in its runtime
#      directory (0750), After=gale-key.service. It writes the markers on a step made on the kiosk,
#      asked only by gale-key's unit. Then daemon-reload and enable both.
# It never starts or restarts the service and never opens a port. The rule and the service take
# effect at the next plug-in of the SCU-17's USB cable, or the next boot: do that with the radio
# on the dummy load, as docs/gale-tx.md's procedure says. The installer itself never writes a marker
# (DUMMY_LOAD_CONFIRMED, PTT_CONFIRMED, ON_AIR_ENABLED) and never touches the station's data.
#
# Test options:
#   --root DIR       prefix every path with DIR and write without sudo
#   --home DIR       the station user's home (with --root; else read from getent)
#   --no-systemctl   run no systemctl, udevadm, groupadd, getent or id (needs --root)
#   With --root and without --no-systemctl, GALE_KEY_FAKE_BIN must be a directory of stand-ins that
#   systemctl, udevadm, groupadd, getent and id all resolve into, or it refuses.
set -euo pipefail

usage() { sed -n '3,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; }
REPO=$(cd "$(dirname "$0")/.." && pwd)
SPOOL=/var/lib/gale-rx/outbox  # the station controller's spool (docs/station-controller.md, "The burst")
AGROUP= OUTBOX=$SPOOL PTT_LINE= RETIRED_PLANS= CAT_PTT=off CAT_PORT=/dev/scu17-cat CARD= SUSER= SERIAL= DRY= ROOT= SHOME= NO_SYSTEMCTL=
while [ $# -gt 0 ]; do
  case $1 in
    -h|--help) usage; exit 0 ;;
    --ptt-line) PTT_LINE=${2-}; shift 2 ;;
    --cat-ptt) CAT_PTT=${2-}; shift 2 ;;
    --cat-port) CAT_PORT=${2-}; shift 2 ;;
    --audio-card) CARD=${2-}; shift 2 ;;
    --user) SUSER=${2-}; shift 2 ;;
    --scu17-serial) SERIAL=${2-}; shift 2 ;;
    --audio-group) AGROUP=${2-}; shift 2 ;;
    --outbox) OUTBOX=${2-}; shift 2 ;;
    --*-plan) RETIRED_PLANS+=" $1"; shift 2 ;;  # --channel-plan and the rest: retired, ignored
    --dry-run) DRY=1; shift ;;
    --root) ROOT=${2-}; shift 2 ;;
    --home) SHOME=${2-}; shift 2 ;;
    --no-systemctl) NO_SYSTEMCTL=1; shift ;;
    *) echo "install_gale_key: unknown argument $1 (see --help)" >&2; exit 2 ;;
  esac
done
die() { echo "install_gale_key: $*" >&2; exit 2; }

case $PTT_LINE in rts|dtr) ;; '') die "--ptt-line rts or dtr is required (it must match switch S1001 in the SCU-17)" ;;
  *) die "--ptt-line is rts or dtr, not '$PTT_LINE'" ;; esac
case $CAT_PTT in on|off) ;; *) die "--cat-ptt is on or off" ;; esac
case $CAT_PORT in /dev/scu17-cat) ;; /dev/serial/by-id/*-if00-*)
    [[ $CAT_PORT =~ ^/dev/serial/by-id/[A-Za-z0-9._:+-]+$ ]] || die "--cat-port holds characters a by-id name never has" ;;
  *) die "--cat-port is /dev/scu17-cat or a /dev/serial/by-id/ path of USB interface 00 (the Enhanced COM port, CAT)" ;; esac
[[ $CARD =~ ^[A-Za-z][A-Za-z0-9_]{0,31}$ ]] || die "--audio-card is the ALSA card name (CODEC), never an index"
[ -n "$AGROUP" ] || die "--audio-group is required: the group of the radio's audio card (scu17-audio on the station)"
[[ $AGROUP =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || die "--audio-group is a group name"
[ -z "$OUTBOX" ] || [[ $OUTBOX =~ ^/[A-Za-z0-9._/@+-]+$ ]] || die "--outbox is an absolute path of plain characters"
[ -z "$RETIRED_PLANS" ] || echo "install_gale_key: NOTE$RETIRED_PLANS retired: ignored and not written (the channels come from the station controller)."
[ -n "$OUTBOX" ] || die "--outbox needs a directory (default $SPOOL, the controller's spool)"
# One spelling of the path, before it is compared with the spool and written: no slash at its
# end, no //, . or .. in it. By its text alone: no link is followed, nothing need exist.
OUTBOX=$(realpath -m -s -- "$OUTBOX")
[ "$AGROUP" != gale-ptt ] || die "--audio-group is the audio card's group, not gale-ptt"
[ -n "$SERIAL" ] || die "--scu17-serial is required: the SCU-17's CP2105 serial (ID_SERIAL_SHORT); without it any CP2105 device would match"
[[ $SERIAL =~ ^[A-Za-z0-9]{1,32}$ ]] || die "--scu17-serial is letters and digits only"
[ -z "$NO_SYSTEMCTL" ] || [ -n "$ROOT" ] || die "--no-systemctl needs --root (it is a test option)"
[ -z "$SHOME" ] || [ -n "$ROOT" ] || die "--home needs --root (it is a test option)"
if [ -n "$ROOT" ]; then
  [ -d "$ROOT" ] || die "--root $ROOT is not a directory"
  ROOT=$(cd "$ROOT" && pwd)
  [ "$ROOT" != / ] || die "--root / is not a test root"
  if [ -z "$NO_SYSTEMCTL" ]; then
    [ -n "${GALE_KEY_FAKE_BIN:-}" ] && [ -d "$GALE_KEY_FAKE_BIN" ] || die "--root without --no-systemctl needs GALE_KEY_FAKE_BIN"
    PATH=$GALE_KEY_FAKE_BIN:$PATH
    for c in systemctl udevadm groupadd getent id dpkg-query; do
      [ "$(command -v "$c")" = "$GALE_KEY_FAKE_BIN/$c" ] || die "$c does not resolve into GALE_KEY_FAKE_BIN; refused"
    done
  fi
fi
SUSER=${SUSER:-${SUDO_USER:-$(id -un)}}
[[ $SUSER =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || die "--user '$SUSER' is not a user name"
[ "$SUSER" != root ] || die "the service never runs as root: give --user, the station user"
if [ -z "$SHOME" ]; then
  if [ -n "$NO_SYSTEMCTL" ]; then die "--no-systemctl needs --home"; fi
  SHOME=$(getent passwd "$SUSER" | cut -d: -f6) || true
  [ -n "$SHOME" ] || die "no user $SUSER"
fi
[[ $SHOME = /* ]] || die "the station user's home is not an absolute path"

SUDO=
if [ -z "$ROOT" ]; then
  sudo -n true 2>/dev/null || die "sudo -n does not work"
  SUDO="sudo -n"
fi
if [ -z "$NO_SYSTEMCTL" ]; then
  missing=
  for pkg in python3-serial python3-numpy python3-scipy; do
    [ "$(dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null || true)" = "install ok installed" ] || missing="$missing $pkg"
  done
  if [ -n "$missing" ]; then
    echo "install_gale_key: not installed:$missing. A root step, for whoever routes them:" >&2
    echo "  sudo apt-get install --no-upgrade$missing" >&2
    exit 2
  fi
  getent group "$AGROUP" >/dev/null || die "no group $AGROUP (--audio-group): the audio card's group must exist first"
  members=$(getent group gale-ptt | cut -d: -f4) || true
  [ -z "$members" ] || die "the group gale-ptt has members ($members): no user may be in it; only the service opens the PTT port"
  if id -nG "$SUSER" 2>/dev/null | tr ' ' '\n' | grep -qx gale-ptt; then
    die "$SUSER is in the group gale-ptt: remove it first; only the service opens the PTT port"
  fi
  # A primary group is not listed among a group's members: check every user's own.
  if gid=$(getent group gale-ptt | cut -d: -f3) && [ -n "$gid" ]; then
    prim=$(getent passwd | awk -F: -v g="$gid" '$4 == g { printf "%s ", $1 }')
    [ -z "$prim" ] || die "gale-ptt is the primary group of: $prim(no user may be in it; only the service opens the PTT port)"
  fi
fi

LIB=/usr/local/lib/greybeard-ale
STATE=/var/lib/gale-key
CONF=/etc/greybeard-ale/gale-key.conf
UNIT=/etc/systemd/system/gale-key.service
AUNIT=/etc/systemd/system/gale-key-approver.service
RULES=/etc/udev/rules.d
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
BACKUP=/var/backups/gale-key/$STAMP-$$  # two installs in one second keep separate backups
WORKBASE=${TMPDIR:-$REPO/.tmp}
mkdir -p "$WORKBASE"
WORK=$(mktemp -d "$WORKBASE/install-gale-key.XXXXXX")
trap '/bin/rm -rf "$WORK"' EXIT

# ---- render ---------------------------------------------------------------------------------------
cat > "$WORK/gale-key.conf" <<EOF
# gale-key host file: host plumbing, and the installer's PTT line and CAT PTT
# (scripts/install_gale_key.sh, $STAMP). The kiosk's settings, in the station settings file the
# core writes, take the place of ptt-line and cat-ptt once written. docs/gale-tx.md.
ptt-port = /dev/scu17-ptt
ptt-line = $PTT_LINE
cat-ptt = $CAT_PTT
cat-port = $CAT_PORT
audio-card = $CARD
station-dir = $SHOME/greybeard-ale
state-dir = $STATE
socket = /run/gale-key/key.sock
unkey-socket = /run/gale-key/unkey.sock
rx-socket = /run/gale-rx/control.sock
EOF
echo "outbox = $OUTBOX" >> "$WORK/gale-key.conf"
MATCH="ENV{ID_SERIAL_SHORT}!=\"$SERIAL\", GOTO=\"greybeard_scu17_ports_end\""
sed -e "s|^# @SERIAL_MATCH@\$|$MATCH|" -e "s|@STATION_USER@|$SUSER|g" \
  "$REPO/tools/udev/99-greybeard-scu17-ports.rules" > "$WORK/99-greybeard-scu17-ports.rules"
if grep -q '@[A-Z_]*@' "$WORK/99-greybeard-scu17-ports.rules" \
   || ! grep -qF "setfacl -m u:$SUSER:rw" "$WORK/99-greybeard-scu17-ports.rules" \
   || ! grep -qxF "$MATCH" "$WORK/99-greybeard-scu17-ports.rules"; then
  die "the port rule did not render"
fi
cat > "$WORK/gale-key.service" <<EOF
# gale-key: the station's one keying service (scripts/install_gale_key.sh, $STAMP).
# It holds the PTT port open with both lines low from boot; docs/gale-tx.md.
[Unit]
Description=gale-key, the station's keying service
After=local-fs.target gale-rx.service
# Ordered after gale-rx so that, at boot, gale-key finds the controller's control group: it asks
# systemd for that once, at its own start (docs/gale-tx.md). No Wants= or PartOf= (nor Requires=
# or BindsTo=): gale-key must keep holding the PTT port low whatever gale-rx does, and must never
# start a controller that was stopped. Known limit: if gale-rx is not running when gale-key starts
# (it failed at boot and was started by hand later, or the udev rule started gale-key alone),
# gale-key refuses orders until it is restarted. That fails closed.
# Never give up restarting: the backoff below bounds the rate instead.
StartLimitIntervalSec=0

[Service]
Type=simple
User=$SUSER
SupplementaryGroups=gale-ptt dialout $AGROUP
RuntimeDirectory=gale-key
RuntimeDirectoryMode=0700
ExecStart=/usr/bin/python3 -I $LIB/gale_key.py --serve --conf $CONF
Restart=always
RestartSec=2
# Backoff: 2 s rising to 60 s over 10 restarts in a row (systemd 254 and later; an older systemd
# ignores these two lines and restarts every 2 s).
RestartSteps=10
RestartMaxDelaySec=60
KillMode=mixed
TimeoutStopSec=15
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
EOF

cat > "$WORK/gale-key-approver.service" <<EOF
# gale-key's root approver (scripts/install_gale_key.sh, $STAMP): it writes DUMMY_LOAD_CONFIRMED,
# PTT_CONFIRMED and ON_AIR_ENABLED on a step made on the kiosk's screen, asked only by
# gale-key.service; docs/gale-tx.md, "The approver". It opens no port and keys nothing.
[Unit]
Description=gale-key's root approver, the steps' markers
After=local-fs.target gale-key.service
StartLimitIntervalSec=0

[Service]
Type=simple
User=root
Group=gale-ptt
RuntimeDirectory=gale-key-approver
RuntimeDirectoryMode=0750
ExecStart=/usr/bin/python3 -I $LIB/gale_key.py --approver --conf $CONF
Restart=always
RestartSec=2
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=/var/lib/gale-key
ProtectHome=read-only
PrivateTmp=yes
RestrictAddressFamilies=AF_UNIX

[Install]
WantedBy=multi-user.target
EOF

echo "install_gale_key: user $SUSER, home $SHOME, PTT line $PTT_LINE, CAT PTT $CAT_PTT, card $CARD, audio group $AGROUP"
# A reinstall that moves the outbox says so: gale-key keys only bursts in the outbox its host file
# names, from its next start, and whatever still writes to the old one cannot send after that.
if [ -f "$ROOT$CONF" ]; then
  WAS=$(sed -n 's/^[[:space:]]*outbox[[:space:]]*=[[:space:]]*\(.*[^[:space:]]\)[[:space:]]*$/\1/p' "$ROOT$CONF" | tail -1)
  [ -z "$WAS" ] || [[ $WAS != /* ]] || WAS=$(realpath -m -s -- "$WAS")
  if [ "$WAS" != "$OUTBOX" ]; then
    echo "install_gale_key: NOTE the outbox CHANGES: it was ${WAS:-not set} and is now $OUTBOX, from gale-key's next start."
    echo "  gale-key then keys no burst written anywhere else. A core from before the station controller's link"
    echo "  writes its bursts to its own outbox and could not send: install the core with its link first"
    echo "  (scripts/install_core.sh)${WAS:+, or keep the old outbox with --outbox $WAS}."
  fi
fi
if [ -n "$DRY" ]; then
  echo "install_gale_key: dry run: would install $LIB/gale_key.py, cat_guard.py, radio_mode.py, gale_msg.py, services.py,"
  echo "  /usr/local/bin/gale-key, the outbox $OUTBOX$([ "$OUTBOX" != "$SPOOL" ] || echo " (the controller's spool, $SUSER's, 0700)"),"
  echo "  $STATE (root:gale-ptt 3770), $RULES/99-greybeard-scu17.rules, $RULES/99-greybeard-scu17-ports.rules,"
  echo "  $CONF and $UNIT; then udevadm control --reload, daemon-reload, enable"
  echo "install_gale_key: dry run: nothing changed"
  exit 0
fi

# ---- install --------------------------------------------------------------------------------------
put() {  # put SRC DEST MODE: back up a DEST that differs, then install SRC
  local src=$1 dest=$ROOT$2 mode=$3
  if [ -e "$dest" ] && ! cmp -s "$src" "$dest"; then
    $SUDO mkdir -p "$ROOT$BACKUP"
    $SUDO cp -p "$dest" "$ROOT$BACKUP/$(basename "$dest")"
    echo "install_gale_key: backed up $2 to $BACKUP/"
  fi
  $SUDO install -D -m "$mode" "$src" "$dest"
  [ -n "$ROOT" ] || $SUDO chown root:root "$dest"
}
if [ -z "$NO_SYSTEMCTL" ]; then
  getent group gale-ptt >/dev/null || $SUDO groupadd --system gale-ptt
fi
put "$REPO/tools/gale_key.py" "$LIB/gale_key.py" 755
put "$REPO/tools/cat_guard.py" "$LIB/cat_guard.py" 644
put "$REPO/tools/radio_mode.py" "$LIB/radio_mode.py" 644
put "$REPO/tools/gale_msg.py" "$LIB/gale_msg.py" 644
put "$REPO/tools/services.py" "$LIB/services.py" 644
if [ -n "$ROOT" ]; then
  mkdir -p "$ROOT$STATE"
  chmod 3770 "$ROOT$STATE"
else
  $SUDO install -d -o root -g gale-ptt -m 3770 "$STATE"
fi
# The controller's spool: gale-rx writes each burst there, gale-key keys it and writes its result
# beside it. Both run as the station user; no one else gets in. Made only when it is the outbox.
if [ "$OUTBOX" = "$SPOOL" ]; then
  if [ -n "$ROOT" ]; then
    mkdir -p "$ROOT$SPOOL"
    chmod 700 "$ROOT$SPOOL"
  else
    SGROUP=$(id -gn "$SUSER")
    $SUDO install -d -o root -g root -m 0755 "$(dirname "$SPOOL")"
    $SUDO install -d -o "$SUSER" -g "$SGROUP" -m 0700 "$SPOOL"
  fi
fi
$SUDO mkdir -p "$ROOT/usr/local/bin"
$SUDO ln -sfn "$LIB/gale_key.py" "$ROOT/usr/local/bin/gale-key"
put "$REPO/tools/udev/99-greybeard-scu17.rules" "$RULES/99-greybeard-scu17.rules" 644
put "$WORK/99-greybeard-scu17-ports.rules" "$RULES/99-greybeard-scu17-ports.rules" 644
if [ -e "$ROOT$RULES/99-greybeard-scu17-cat.rules" ]; then
  echo "install_gale_key: NOTE $RULES/99-greybeard-scu17-cat.rules is here (the older CAT rule: a fixed user and serial)."
  echo "  Left in place; 99-greybeard-scu17-ports.rules now gives $SUSER the CAT port's ACL."
fi
put "$WORK/gale-key.conf" "$CONF" 644
put "$WORK/gale-key.service" "$UNIT" 644
put "$WORK/gale-key-approver.service" "$AUNIT" 644
if [ -z "$NO_SYSTEMCTL" ]; then
  $SUDO udevadm control --reload
  $SUDO systemctl daemon-reload
  $SUDO systemctl enable gale-key.service
  $SUDO systemctl enable gale-key-approver.service
fi
echo "install_gale_key: installed and enabled. Not started now: the service starts at the next plug-in of the SCU-17's USB"
echo "  cable or the next boot (after gale-rx.service, which install_rx_root_gangleri.sh enables). Do that with the radio on the dummy load, then follow docs/gale-tx.md"
echo "  (the dummy-load step on the STEPS screen; the bench key and the PTT line step in mARScom Station Setup)."
echo "  The first on-air key is the first on-air step, on the STEPS screen."
