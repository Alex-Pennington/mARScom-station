#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# station-setup: bring a fresh station terminal into service, one guided stage at a
# time, at its console. docs/station-build-voror.md section 11, Finding 5.
#
#   sudo station-setup                    after --install
#   sudo bash /media/<user>/Ventoy/greybeard/station-setup.sh
#   sudo bash .../station-setup.sh --dry-run
#   sudo bash .../station-setup.sh --install
#
# Each stage checks the live state first and says DONE, TODO or BLOCKED, with the reason.
# Before a stage changes anything it asks one plain question, [Y/n]. The store erase asks
# [y/N] and then for the word ERASE. It says what it did. A second run skips what is done.
# Everything it prints goes to /var/log/station-setup.log as well (root only, mode 600).
#
# Stages:
#   1 station    SAFETY first: ModemManager must be masked (its serial probe can key the
#                radio through the SCU-17's PTT port); if not, one [Y/n] masks it.
#                Then become the station: scripts/become_alpha.sh from the stick, on a fresh
#                install only. Once the station exists (hostname, wg0.conf, the station user,
#                or become's marker) it is DONE and become is never run again, not even its
#                dry run: the station's files belong to their lanes. Then a health summary (hostname,
#                wg0 and the hub, ssh on the wg and LAN addresses only, appliance-core on
#                127.0.0.1:4100, the decode chain on the station (ale-scan, ale-engine on
#                127.0.0.1:7373, ale-lqa, ale-health.timer, ale-catchup.timer enabled and
#                active; ale-engine-link not running; compute never checked), gps-pps, the
#                RSP2 and the UNO R4 on USB). Then the LAN: the connection lan.conf names
#                must be manual at its lan-addr (never a DHCP lease), with its gateway and
#                DNS, and hold exactly that address live; if not, one [Y/n] sets it so
#                (nmcli connection modify, then reapply). lan.conf is /etc/greybeard-ale/
#                lan.conf (deploy_station.sh --fresh writes it from the station's bare
#                network/lan.conf), else lan.conf beside this script on the stick
#   2 store      the data store: scripts/store_first_run.sh (detection, refusals, the erase
#                confirmation, the mount unit, the folders)
#   3 share      the store share to the big brain, over the station LAN, firewalled: the
#                store exported to BIG_BRAIN_ADDRS only (NFSv4, TCP), and ufw letting 2049
#                in from those alone, on the LAN uplink (the default route's port). The old
#                private link is retired: its two ufw rules removed exactly, its DHCP never
#                enabled, its store-link profile never autoconnecting (deleted on a yes).
#                ufw lets ssh in on wg0 and, on the LAN uplink, from lan.conf's ssh-from-lan
#                (saga's LAN address) alone.
#                DONE: nfs-server active, exportfs lists exactly BIG_BRAIN_ADDRS, the ufw
#                rules present and no other rule letting 2049 or 22 in, and no DHCP server
#                listening on 67
#   4 layout     checks only, changes nothing: the station's folders on the store,
#                /srv/greybeard-store/greybeard-ale/<host>/{words,scan-log,captures,wwv-runs},
#                exist, are the station user's, take a write from that user, sit on the store
#                mount, and the store is mounted noexec. For each app it says whether its
#                live config already points there (information only; each app points its
#                own writes there). Recordings and decoded data are stored on the station
#                first (docs/station-build-voror.md section 11, Finding 6)
#   5 summary    every stage, and the one thing to do next
#
# Guards. It refuses, and changes nothing, on a live session and on any machine but the
# installed terminal: become_alpha.sh --check-host, with the serial and DMI name from the
# block below. It runs as root. It never reboots, and it is receive only: it enables
# nothing that transmits, installs no m110a_tx, and writes no CAT or Hamlib setting. It
# prints no secret: no key, no profile's secrets, no file contents from /etc/wireguard.
#
# Where it finds its companions. On the stick: greybeard/station-setup.sh beside
# become-alpha.sh, store-first-run.sh and store/ (docs/station-build-voror/store). In
# the repo: scripts/station_setup.sh beside become_alpha.sh and store_first_run.sh. After
# --install: /usr/local/lib/station-setup/, the same names as on the stick.
#
# Options:
#   --dry-run    every check, and every action printed, nothing changed. Stages 1 and 2
#                run their scripts with --dry-run. No log is written
#   --install    copy this script and its companions to /usr/local/lib/station-setup/ and
#                write the launcher /usr/local/sbin/station-setup. With --dry-run, printed
set -uo pipefail
umask 022

# ---- this station: change these for another box ---------------------------------------
NVME_SERIAL=EXAMPLE-DISK        # the system disk: lsblk -dno SERIAL /dev/nvme0n1
DMI_PRODUCT='Example Workstation'     # cat /sys/class/dmi/id/product_name
STATION_HOSTNAME=alpha       # the station's hostname; also <host> on the store
STATION_USER=operatora               # the station user, who runs the scanner's user units
WG_ADDR=192.0.2.23             # the station's mesh address on wg0
# The LAN (the station's fixed address, its gateway and DNS, and saga's LAN address, from which
# alone ufw lets ssh in on the LAN; Alex 2026-12-03: "USE THE LAN") is in LAN_CONF, never here.
HUB_ADDR=192.0.2.1             # hub, on the mesh
BIG_BRAIN_ADDRS=(198.51.100.238) # the big brain(s) that mount the store over the station LAN,
                                # IPv4, one each (compute, as extra compute only). Stage 3
                                # exports the store to these and lets 2049 in from these alone
# ----------------------------------------------------------------------------------------

# The retired private store link (docs/station-build-voror.md, Finding 11): its two ufw rules
# are removed, its DHCP is never enabled, and its NM profile never autoconnects.
OLD_LINK_IF=eno1
OLD_LINK_NET=10.77.0.0/24
OLD_LINK_ADDR=10.77.0.1
STORE_MNT=/srv/greybeard-store
STORE_UNIT='srv-greybeard\x2dstore.mount'
STORE_DIRS=(jobs/pending jobs/running jobs/done jobs/failed results greybeard-ale)
HOST_DIRS=(words scan-log captures wwv-runs)   # under greybeard-ale/$STATION_HOSTNAME/
# The SDRplay receivers the scanner drives (src/sdr_model.h), by the SDRplay API 3.15 installer's ids
# (install_lib.sh): 3010 RSP2/RSP2pro, 3030 RSPdx, 3060 RSPdxR2.
SDR_USB=(1df7:3010 1df7:3030 1df7:3060)
UNO_USB=2341:0069
ALPM_RULE_NAME=60-greybeard-sata-alpm-off.rules
ALPM_RULE_DST=/etc/udev/rules.d/$ALPM_RULE_NAME
SCSI_HOSTS=/sys/class/scsi_host
LOG=/var/log/station-setup.log
LAN_CONF=/etc/greybeard-ale/lan.conf   # the bare network/lan.conf, landed by deploy_station.sh --fresh
LIB_DIR=/usr/local/lib/station-setup
LAUNCHER=/usr/local/sbin/station-setup

usage() { sed -n '3,/^set -uo/{/^set -uo/d;s/^# \{0,1\}//;p}' "${BASH_SOURCE[0]}"; }
say() { printf '[station-setup] %s\n' "$*"; }
refuse() { printf '[station-setup] REFUSED, nothing changed: %s\n' "$*" >&2; exit 1; }

# ---- pure helpers (tests/test_station_setup.py sources this file and calls these) -------

# answer_yes DEFAULT REPLY: 0 yes, 1 no, 2 not an answer. DEFAULT is Y or N.
answer_yes() {
  local r
  r=$(printf '%s' "$2" | tr '[:upper:]' '[:lower:]' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
  case $r in
    '') [ "$1" = Y ] && return 0 || return 1 ;;
    y|yes) return 0 ;;
    n|no) return 1 ;;
    *) return 2 ;;
  esac
}

# route_on IF < `ip route show default` (v4 and v6): 0 when a default route leaves by IF.
route_on() {
  awk -v d="$1" '{ for (i = 1; i < NF; i++) if ($i == "dev" && $(i + 1) == d) f = 1 } END { exit !f }'
}

# listen_only ADDR:PORT < `ss -Hltn`: 0 when something listens and every listener is ADDR:PORT.
listen_only() {
  awk -v want="$1" 'NF >= 4 { n++; if ($4 != want) bad = 1 } END { exit !(n > 0 && !bad) }'
}

# listen_set ADDR:PORT... < `ss -Hltn`: 0 when the listeners are exactly these: each one
# listens, and nothing else does.
listen_set() {
  awk -v want="$*" '
    BEGIN { n = split(want, w, " "); for (i = 1; i <= n; i++) ok[w[i]] = 1 }
    NF >= 4 { if (!($4 in ok)) bad = 1; seen[$4] = 1 }
    END { for (i = 1; i <= n; i++) if (!(w[i] in seen)) bad = 1; exit !(n > 0 && !bad) }'
}

# path_under PATH ROOT: 0 when PATH is ROOT or below it (both absolute, already resolved).
path_under() {
  local p=${1%/} r=${2%/}
  [ -n "$p" ] || p=/
  [ "$p" = "$r" ] || [ "${p#"$r"/}" != "$p" ]
}

# run_root < alpha.conf: ALPHA_RUN_ROOT as alpha-prune-runs reads it (the last one).
run_root() { sed -n 's/^ALPHA_RUN_ROOT=//p' | tail -n1; }

# alpm_bad_hosts DIR: each SCSI host under DIR (/sys/class/scsi_host) whose SATA link power
# policy is not max_performance, as "hostN=policy". Hosts with no such file (USB, NVMe) are
# not SATA ports and are skipped.
alpm_bad_hosts() {
  local f p
  for f in "$1"/host*/link_power_management_policy; do
    [ -f "$f" ] || continue
    p=$(cat "$f" 2>/dev/null)
    [ "$p" = max_performance ] || printf '%s=%s\n' "$(basename "$(dirname "$f")")" "${p:-unreadable}"
  done
}

# ata_port_of SYSFS_PATH: the ataN port in a block device's resolved /sys path.
ata_port_of() { printf '%s\n' "$1" | grep -o '/ata[0-9][0-9]*/' | head -n1 | tr -d /; }

# kern_counts DEV ATA < the kernel log: "IO_ERRORS LINK_RESETS" for disk DEV (sda) and its
# port ATA (ata1). ata1 does not count ata10's lines.
kern_counts() {
  awk -v dev="$1" -v ata="$2" '
    $0 ~ ("I/O error, dev " dev "[0-9]*, ") || $0 ~ ("Buffer I/O error on dev " dev "[0-9]*, ") { io++ }
    ata != "" && ($0 ~ (ata "(\\.[0-9]+)?: (hard |soft )?resetting link") || $0 ~ (ata "(\\.[0-9]+)?: reset failed")) { rs++ }
    END { printf "%d %d\n", io, rs }'
}

# arg_of NAME < one argument per line: the value given for NAME (--x VALUE, or --x=VALUE).
arg_of() {
  awk -v n="$1" 'want { print; exit } $0 == n { want = 1; next } index($0, n "=") == 1 { print substr($0, length(n) + 2); exit }'
}

# launcher_arg NAME < appliance-core-launch: the value the launcher passes for NAME, with every
# simple VAR=value assignment in the file expanded. The current launcher form is install_core.sh's
# (install_gale_term.sh is frozen, and its launcher form is read as well):
#   install_core.sh           L=... DB=... CAPS=... OUTBOX=...  FIXED=(--db-dir "$DB" ...)
#   install_gale_term.sh      L=...  FIXED=(--db-dir "$L/core" --captures "$L/captures" ...)
# A value naming a variable the file does not set simply is printed with its $ left in;
# the caller reads that as unknown. Arrays and $(...) are not assignments it follows.
launcher_arg() {
  awk -v n="$1" '
    function unq(v) {
      if (v ~ /^".*"$/ || v ~ /^\047.*\047$/) v = substr(v, 2, length(v) - 2)
      return v
    }
    function expand(v,   out, m, name) {
      out = ""
      while (match(v, /\$(\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)/)) {
        name = substr(v, RSTART + 1, RLENGTH - 1); gsub(/[{}]/, "", name)
        out = out substr(v, 1, RSTART - 1) ((name in var) ? var[name] : substr(v, RSTART, RLENGTH))
        v = substr(v, RSTART + RLENGTH)
      }
      return out v
    }
    /^[[:space:]]*#/ { next }
    /^[A-Za-z_][A-Za-z0-9_]*=[^(]/ && !/^[A-Za-z_][A-Za-z0-9_]*=\$\(/ {
      k = substr($0, 1, index($0, "=") - 1); v = substr($0, index($0, "=") + 1)
      sub(/[[:space:]]+#.*$/, "", v)
      if (v !~ /[[:space:]]/ || v ~ /^".*"$/ || v ~ /^\047.*\047$/) {
        q = (v ~ /^\047/); v = unq(v); if (!q) v = expand(v); var[k] = v
      }
      next
    }
    { sub(/^[[:space:]]*[A-Za-z_][A-Za-z0-9_]*=\(/, "")
      for (i = 1; i < NF; i++) if ($i == n) {
        v = $(i + 1); sub(/\)$/, "", v); print expand(unq(v)); exit } }'
}

# kiosk_on ROOT: 0 when the gale-web kiosk owns tty1 at ROOT. One implementation: it asks
# become_alpha.sh's kiosk_present, sourced in a subshell.
kiosk_on() {
  local r=$1
  ( set --; source "$BECOME" >/dev/null 2>&1 || exit 2; kiosk_present "$r" )
}

# identity_present: 0 when this machine already is the station: become-alpha.sh's own test
# (its marker, or hostname alpha with wg0.conf and operatora), or the variable block's hostname
# with wg0.conf and the station user. Then become-alpha.sh is never run again, not even
# its dry run: it is a one-time bootstrap, and the station's files belong to their lanes.
identity_present() {  # [ROOT], / by default
  local r=${1:-/}
  r=${r%/}
  ( set --; source "$BECOME" >/dev/null 2>&1 || exit 2; already_setup "$r" ) && return 0
  [ "$(cat "$r/etc/hostname" 2>/dev/null)" = "$STATION_HOSTNAME" ] && [ -f "$r/etc/wireguard/wg0.conf" ] \
    && grep -q "^$STATION_USER:" "$r/etc/passwd" 2>/dev/null
}

# core_args_from PROC PID...: the arguments, one per line, of the first of PIDs that is the
# core: its cmdline has --db-dir, or its comm is appliance-core. PROC is /proc (a fixture
# tree in the tests). The unit's MainPID is the launcher (bash), which runs the core as its
# child, so the launcher itself is passed over.
core_args_from() {
  local proc=$1 p args; shift
  for p in "$@"; do
    [[ $p =~ ^[1-9][0-9]*$ ]] && [ -r "$proc/$p/cmdline" ] || continue
    args=$(tr '\0' '\n' < "$proc/$p/cmdline" 2>/dev/null)
    if printf '%s\n' "$args" | grep -qx -- '--db-dir' || [ "$(cat "$proc/$p/comm" 2>/dev/null)" = appliance-core ]; then
      printf '%s\n' "$args"; return 0
    fi
  done
  return 1
}

# scu17_ttys SYS: the tty names of the SCU-17 (Silicon Labs CP2105, USB 10c4:ea70), from
# SYS/class/tty (SYS is /sys; a fixture tree in the tests). Reads sysfs links and attribute
# files only; never the tty.
SCU17_USB=10c4:ea70
scu17_ttys() {
  local t d n
  for t in "$1"/class/tty/*; do
    [ -e "$t/device" ] || continue
    d=$(readlink -f "$t/device") || continue
    for n in 1 2 3 4 5 6; do
      [ -f "$d/idVendor" ] && break
      d=${d%/*}
    done
    [ "$(cat "$d/idVendor" 2>/dev/null):$(cat "$d/idProduct" 2>/dev/null)" = "$SCU17_USB" ] && printf '%s\n' "${t##*/}"
  done
  return 0
}

# scu17_holders PROC DEV NAME...: "NAME COMM PID" for each process holding DEV/NAME open, from
# PROC/*/fd links (readlink only: no tty is ever opened).
scu17_holders() {
  local proc=$1 dev=$2 pid fd tgt n comm; shift 2
  for pid in "$proc"/[0-9]*; do
    for fd in "$pid"/fd/*; do
      [ -L "$fd" ] || continue
      tgt=$(readlink "$fd" 2>/dev/null) || continue
      for n in "$@"; do
        if [ "$tgt" = "$dev/$n" ]; then
          comm=$(cat "$pid/comm" 2>/dev/null)
          printf '%s %s %s\n' "$n" "${comm:-?}" "${pid##*/}"
        fi
      done
    done
  done | sort -u
}

# scu17_report SYS PROC DEV: the health lines, "ok|note TEXT".
scu17_report() {
  local names n c p
  names=$(scu17_ttys "$1" | xargs)
  if [ -z "$names" ]; then echo "note no SCU-17 attached"; return 0; fi
  local held
  # shellcheck disable=SC2086
  held=$(scu17_holders "$2" "$3" $names)
  if [ -z "$held" ]; then echo "ok SCU-17 serial ports not held ($names)"; return 0; fi
  while read -r n c p; do echo "note SCU-17 port $n held by $c($p)"; done <<< "$held"
}

# mm_ok ENABLED ACTIVE: 0 when ModemManager is masked and not running (systemctl is-enabled,
# is-active). A station never runs it: its probe opens serial ports, and opening the SCU-17's
# PTT port raises RTS/DTR, which can key the radio (docs/station-build-voror.md, Finding 10).
mm_ok() { [ "$1" = masked ] && [ "$2" != active ] && [ "$2" != activating ]; }

# DECODE_UNITS: the station's own decode chain, the station user's units, each to be enabled
# and active. ale-engine decodes on the station, on 127.0.0.1:7373; compute is not in the chain
# (optional overflow compute only, never checked). ale-engine-link, the old forward to compute's
# engine, should be disabled and inactive.
DECODE_UNITS=(ale-scan ale-engine ale-lqa ale-health.timer ale-catchup.timer)
# decode_chain LISTENING < lines "UNIT ENABLED ACTIVE" (systemctl --user is-enabled, is-active):
# report lines "ok|check|note TEXT". LISTENING is 1 when 127.0.0.1:7373 is the only listener.
# The old chain (ale-engine-link active, no local ale-engine) is a note, not a failure.
decode_chain() {
  local listen=$1 u en ac
  declare -A E A
  while read -r u en ac; do [ -n "$u" ] && E[$u]=$en A[$u]=$ac; done
  if [ "${A[ale-engine-link]:-}" = active ] && [ "${A[ale-engine]:-}" != active ]; then
    echo "note decode chain still goes through compute (ale-engine-link active, no local ale-engine)"
    if [ "${A[ale-scan]:-}" = active ]; then echo "ok ale-scan active"
    else echo "check ale-scan is ${A[ale-scan]:-unknown}"; fi
    return 0
  fi
  for u in "${DECODE_UNITS[@]}"; do
    if [ "${E[$u]:-}" = enabled ] && [ "${A[$u]:-}" = active ]; then echo "ok $u enabled and active"
    else echo "check $u is ${E[$u]:-unknown} and ${A[$u]:-unknown} (want enabled and active)"; fi
  done
  if [ "$listen" = 1 ]; then echo "ok ale-engine listening on 127.0.0.1:7373"
  else echo "check nothing listens on 127.0.0.1:7373 alone (ale-engine)"; fi
  case ${A[ale-engine-link]:-inactive} in
    active|activating|reloading) echo "note ale-engine-link is running: the decode chain no longer needs it" ;;
    *) if [ "${E[ale-engine-link]:-}" = enabled ]; then echo "note ale-engine-link is enabled (want disabled); not running"
       else echo "ok ale-engine-link not active"; fi ;;
  esac
}

# default_devs < `ip route show default` (v4 and v6): each device a default route leaves by.
default_devs() {
  awk '{ for (i = 1; i < NF; i++) if ($i == "dev") print $(i + 1) }' | sort -u
}

# valid_ipv4 ADDR: 0 for a dotted-quad IPv4 address, each part 0-255.
valid_ipv4() {
  local IFS=. p n=0
  [[ $1 =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || return 1
  for p in $1; do [ "$((10#$p))" -le 255 ] || return 1; n=$((n + 1)); done
  [ "$n" = 4 ]
}

# store_exports UID GID ADDR...: /etc/exports.d/greybeard-store.exports, the store to exactly
# these addresses, one entry each. NFSv4 over TCP only comes from nfs.conf.d.
store_exports() {
  local uid=$1 gid=$2 a line; shift 2
  [[ $uid =~ ^[0-9]+$ ]] && [[ $gid =~ ^[0-9]+$ ]] && [ $# -gt 0 ] || return 1
  line=$STORE_MNT
  for a in "$@"; do
    valid_ipv4 "$a" || return 1
    line+=" $a(rw,sync,no_subtree_check,all_squash,anonuid=$uid,anongid=$gid,sec=sys)"
  done
  printf '%s\n' "# /etc/exports.d/greybeard-store.exports, written by station-setup (stage 3)." \
    "# The store, over the station LAN, to the big brain(s) in BIG_BRAIN_ADDRS only. Every" \
    "# client user maps to the station user (all_squash). ufw lets 2049 in from these alone." \
    "$line"
}

# export_clients PATH < `exportfs -v` (or -s): each client PATH is exported to, one a line.
export_clients() {
  tr -s ' \t\n' '\n\n\n' | awk -v p="$1" 'prev == p { c = $0; sub(/\(.*/, "", c); print c } { prev = $0 }' | sort -u
}

# uplink_if < `ip -4 route show default`: the device of the first (lowest metric) default route.
uplink_if() { awk '{ for (i = 1; i < NF; i++) if ($i == "dev") { print $(i + 1); exit } }'; }

# ufw_store_audit UPLINK ADDR... < /etc/ufw/user.rules: what is not as stage 3 wants, one a line:
#   missing ADDR   no "allow in on UPLINK proto tcp from ADDR to any port 2049"
#   old nfs        the retired link's 2049 rule (10.77.0.0/24 to 10.77.0.1 on eno1)
#   old dhcp       the retired link's DHCP rule (udp 68 to 67 on eno1)
#   extra TUPLE    any other rule that lets 2049 in
# It reads ufw's own tuples: "### tuple ### ACTION PROTO DPORT DST SPORT SRC DIR_IFACE"
# (ufw 0.36.2 backend_iptables.py:878-883).
ufw_store_audit() {
  local up=$1; shift
  awk -v up="$up" -v addrs="$*" -v oif="$OLD_LINK_IF" -v onet="$OLD_LINK_NET" -v oaddr="$OLD_LINK_ADDR" '
    BEGIN { n = split(addrs, a, " "); for (i = 1; i <= n; i++) want[a[i]] = 1 }
    /^### tuple ### / {
      act = $4; proto = $5; dport = $6; dst = $7; sport = $8; src = $9; dir = $10
      if (act == "allow" && proto == "tcp" && dport == "2049" && dst == oaddr && sport == "any" && src == onet && dir == "in_" oif) { oldnfs = 1; next }
      if (act == "allow" && proto == "udp" && dport == "67" && dst == "0.0.0.0/0" && sport == "68" && src == "0.0.0.0/0" && dir == "in_" oif) { olddhcp = 1; next }
      if (act == "allow" && proto == "tcp" && dport == "2049" && dst == "0.0.0.0/0" && sport == "any" && (src in want) && dir == "in_" up) { have[src] = 1; next }
      if (act ~ /^allow/ && (dport == "2049" || dport == "any")) { t = $0; sub(/^### tuple ### /, "", t); sub(/ comment=.*/, "", t); if (dport == "2049") print "extra " t }
    }
    END {
      for (i = 1; i <= n; i++) if (!(a[i] in have)) print "missing " a[i]
      if (oldnfs) print "old nfs"
      if (olddhcp) print "old dhcp"
    }'
}

# ufw_ssh_audit UPLINK SAGA < user.rules and user6.rules: what lets ssh (22/tcp) in. Wanted:
# 22 in on wg0 from anywhere ("missing wg0" when absent; the v6 twin is accepted), and 22 in
# on UPLINK from SAGA alone ("missing saga"). Any other allow or limit rule whose port takes
# in 22 (22, a list or range holding it, or any port) prints "extra TUPLE".
ufw_ssh_audit() {
  awk -v up="$1" -v saga="$2" '
    function has22(p,   n, a, i, r) {
      if (p == "any") return 1
      n = split(p, a, ",")
      for (i = 1; i <= n; i++) {
        if (split(a[i], r, ":") == 2) { if (r[1] + 0 <= 22 && r[2] + 0 >= 22) return 1 }
        else if (a[i] == "22") return 1
      }
      return 0
    }
    /^### tuple ### / {
      act = $4; proto = $5; dport = $6; dst = $7; sport = $8; src = $9; dir = $10
      if (act == "allow" && proto == "tcp" && dport == "22" && sport == "any" && dir == "in_wg0" && NF <= 11 \
          && ((dst == "0.0.0.0/0" && src == "0.0.0.0/0") || (dst == "::/0" && src == "::/0"))) { if (src == "0.0.0.0/0") wg = 1; next }
      if (act == "allow" && proto == "tcp" && dport == "22" && dst == "0.0.0.0/0" && sport == "any" && src == saga && dir == "in_" up && NF <= 11) { lan = 1; next }
      if (act ~ /^(allow|limit)/ && has22(dport)) { t = $0; sub(/^### tuple ### /, "", t); sub(/ comment=.*/, "", t); print "extra " t }
    }
    END { if (!wg) print "missing wg0"; if (!lan) print "missing saga" }'
}
# ufw_rules: the v4 and v6 rule files, for ufw_ssh_audit.
ufw_rules() { cat /etc/ufw/user.rules /etc/ufw/user6.rules 2>/dev/null; }

# opts_have OPT... < a findmnt OPTIONS line: 0 when every OPT is among them.
opts_have() {
  local line o
  IFS= read -r line || return 1
  for o in "$@"; do case ",$line," in *",$o,"*) ;; *) return 1 ;; esac; done
}

# points_at DIR FILE...: 0 when any FILE names DIR (or a path below it) on a line that is not
# a comment. Read only; a missing FILE is skipped.
points_at() {
  local dir=${1%/} f; shift
  for f in "$@"; do
    [ -f "$f" ] || continue
    grep -v '^[[:space:]]*#' -- "$f" 2>/dev/null | grep -qF -- "$dir" && return 0
  done
  return 1
}

# from_become FN ARG...: become_alpha.sh's FN, sourced in a subshell (one implementation;
# lan_conf_get and lan_conf_check read lan.conf). Exit 2 when it cannot be sourced.
from_become() {
  local cmd=("$@")   # source runs with no arguments (set --), so the call is kept first
  [ "${#cmd[@]}" -gt 0 ] || return 2
  ( set --; source "$BECOME" >/dev/null 2>&1 || exit 2; "${cmd[@]}" )
}

# lan_audit CIDR GATEWAY DNS < `nmcli -t -f ipv4.method,ipv4.addresses,ipv4.gateway,ipv4.dns,IP4.ADDRESS
# connection show CONN`: what is not as lan.conf says, one a line. Empty: the connection is
# manual at CIDR with that gateway and those DNS servers (DNS: space or comma separated, in any
# order), and its live address is CIDR alone.
#   not manual (ipv4.method M)   a DHCP lease (auto) or anything else
#   ipv4.addresses ...  ipv4.gateway ...  ipv4.dns ...   the stored setting differs
#   live address ...    the address it holds now is not CIDR alone (or it holds none)
lan_audit() {
  awk -v cidr="$1" -v gw="$2" -v dns="$3" '
    function norm(s,   n, a, i, j, t) {
      gsub(/[ ,]+/, " ", s); sub(/^ /, "", s); sub(/ $/, "", s)
      n = split(s, a, " ")
      for (i = 2; i <= n; i++) { t = a[i]; for (j = i - 1; j >= 1 && a[j] > t; j--) a[j + 1] = a[j]; a[j + 1] = t }
      s = ""; for (i = 1; i <= n; i++) s = s (i > 1 ? " " : "") a[i]
      return s
    }
    { k = $0; sub(/:.*/, "", k); v = substr($0, length(k) + 2) }
    k == "ipv4.method" { method = v }
    k == "ipv4.addresses" { addrs = v }
    k == "ipv4.gateway" { gway = v }
    k == "ipv4.dns" { dserv = v }
    k ~ /^IP4\.ADDRESS(\[[0-9]+\])?$/ { live = live " " v }
    END {
      if (method != "manual") print "not manual (ipv4.method " (method == "" ? "unknown" : method) ")"
      if (norm(addrs) != cidr) print "ipv4.addresses is " (norm(addrs) == "" ? "empty" : norm(addrs)) ", not " cidr
      if (gway != gw) print "ipv4.gateway is " ((gway == "" || gway == "--") ? "empty" : gway) ", not " gw
      if (norm(dserv) != norm(dns)) print "ipv4.dns is " (norm(dserv) == "" ? "empty" : norm(dserv)) ", not " norm(dns)
      if (norm(live) != cidr) print "live address " (norm(live) == "" ? "none" : norm(live)) ", not " cidr
    }'
}
# lan_live CONN CIDR GATEWAY DNS: lan_audit on the live connection (read only). "no connection
# CONN" when NetworkManager has none of that name.
lan_live() {
  local out
  out=$(nmcli -t -f ipv4.method,ipv4.addresses,ipv4.gateway,ipv4.dns,IP4.ADDRESS connection show "$1" 2>/dev/null) \
    || { echo "no connection $1"; return 0; }
  printf '%s\n' "$out" | lan_audit "$2" "$3" "$4"
}

# ---- what is sourced for tests stops here --------------------------------------------------
# (return works only in a sourced file or a function, so this is true exactly when sourced.)
if (return 0 2>/dev/null); then return 0; fi

DRY=0 INSTALL=0
while [ $# -gt 0 ]; do
  case $1 in
    --dry-run) DRY=1; shift ;;
    --install) INSTALL=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option $1 (see --help)" >&2; exit 2 ;;
  esac
done

SELF=$(readlink -f "${BASH_SOURCE[0]}")
SELF_DIR=$(dirname "$SELF")
first_of() { local f; for f in "$@"; do [ -e "$f" ] && { printf '%s' "$f"; return 0; }; done; return 1; }
BECOME=$(first_of "$SELF_DIR/become-alpha.sh" "$SELF_DIR/become_alpha.sh") \
  || refuse "no become-alpha.sh beside $SELF"
STORE_FR=$(first_of "$SELF_DIR/store-first-run.sh" "$SELF_DIR/store_first_run.sh") \
  || refuse "no store-first-run.sh beside $SELF"
STAGING=$(first_of "$SELF_DIR/store" "$SELF_DIR/../docs/station-build-voror/store") \
  || refuse "no store staging (store/) beside $SELF"
STAGING=$(cd "$STAGING" && pwd -P)

# ---- host checks: before anything is read, written or logged ------------------------------
HOSTCHECK=$(bash "$BECOME" --check-host --nvme-serial "$NVME_SERIAL" --dmi-product "$DMI_PRODUCT" 2>&1) \
  || refuse "not the installed station terminal: $(printf '%s\n' "$HOSTCHECK" | sed 's/^\[become-alpha\] //;s/^REFUSED, nothing changed: //' | tail -n1)"
[ "$(id -u)" = 0 ] || refuse "run it as root: sudo station-setup (or sudo bash $SELF)"

exec 9> /run/station-setup.lock
flock -n 9 || refuse "another station-setup is running"
WORK=$(mktemp -d /run/station-setup.XXXXXX)
trap 'rm -rf -- "$WORK"' EXIT
trap 'exit 130' INT TERM HUP

if [ "$DRY" = 0 ]; then
  ( umask 077; : >> "$LOG" )
  chmod 600 "$LOG"
  exec > >(tee -a "$LOG") 2>&1
  say "==== $(date -u +%Y-%m-%dT%H:%M:%SZ) station-setup$( [ "$INSTALL" = 1 ] && echo ' --install'), from $SELF"
else
  say "==== dry run: every check, every action printed, nothing changed, no log written"
fi
say "${HOSTCHECK#\[become-alpha\] }"

# ---- the station's LAN, from lan.conf ------------------------------------------------------
# LAN_BAD says why the LAN values are missing; then every one of them is empty.
LAN_FILE= LAN_BAD= LAN_CONN= LAN_CIDR= LAN_ADDR= LAN_GW= LAN_DNS= SAGA_LAN_ADDR=
if LAN_FILE=$(first_of "$LAN_CONF" "$SELF_DIR/lan.conf"); then
  LAN_BAD=$(from_become lan_conf_check < "$LAN_FILE") \
    || LAN_BAD="$LAN_FILE: $(printf '%s\n' "${LAN_BAD:-become-alpha.sh could not read it}" | paste -sd ';' - | sed 's/;/; /g')"
  if [ -z "$LAN_BAD" ]; then
    LAN_CONN=$(from_become lan_conf_get lan-connection < "$LAN_FILE")
    LAN_CIDR=$(from_become lan_conf_get lan-addr < "$LAN_FILE"); LAN_ADDR=${LAN_CIDR%/*}
    LAN_GW=$(from_become lan_conf_get lan-gateway < "$LAN_FILE")
    LAN_DNS=$(from_become lan_conf_get lan-dns < "$LAN_FILE" | tr ',' ' ' | xargs)
    SAGA_LAN_ADDR=$(from_become lan_conf_get ssh-from-lan < "$LAN_FILE")
  fi
else
  LAN_FILE= LAN_BAD="no lan.conf: not at $LAN_CONF (deploy_station.sh --fresh writes it from the station's bare network/lan.conf), nor beside $SELF"
fi

# ---- action helpers -----------------------------------------------------------------------
# act CMD...: run it (or print it, in a dry run). Returns its exit status.
act() {
  if [ "$DRY" = 1 ]; then say "  would run: $(printf '%q ' "$@")"; return 0; fi
  say "  run: $(printf '%q ' "$@")"
  "$@"; local rc=$?
  [ "$rc" = 0 ] || say "  FAILED (exit $rc): $*"
  return "$rc"
}
# same_file SRC DST MODE OWNER GROUP: DST is SRC with that mode and owner.
same_file() {
  [ -f "$2" ] && [ ! -L "$2" ] && cmp -s "$1" "$2" \
    && [ "$(stat -c '%a %U %G' "$2")" = "${3#0} $4 $5" ]
}
# put_file SRC DST MODE OWNER GROUP: install SRC as DST when they differ. 0 changed, 1 same,
# 2 failed. CHANGED counts what changed.
CHANGED=0
put_file() {
  same_file "$@" && return 1
  if [ "$DRY" = 1 ]; then say "  would install $2 (mode $3)"; CHANGED=$((CHANGED + 1)); return 0; fi
  [ ! -L "$2" ] || rm -f -- "$2"
  install -D -m "$3" -o "$4" -g "$5" "$1" "$2" || { say "  FAILED to install $2"; return 2; }
  say "  installed $2 (mode $3)"; CHANGED=$((CHANGED + 1)); return 0
}
TXT=0
put_text() { TXT=$((TXT + 1)); cat > "$WORK/text.$TXT"; put_file "$WORK/text.$TXT" "$@"; }
# ask Y|N QUESTION: 0 yes. On the terminal only; no terminal is a no.
ask() {
  local def=$1 q=$2 hint reply n
  [ "$def" = Y ] && hint='[Y/n]' || hint='[y/N]'
  if [ "$DRY" = 1 ]; then say "would ask: $q $hint  (dry run: what a yes does follows)"; return 0; fi
  if ! ( : < /dev/tty ) 2>/dev/null; then say "$q: no terminal to answer on, taken as no"; return 1; fi
  for n in 1 2 3; do
    printf '[station-setup] %s %s ' "$q" "$hint"
    IFS= read -r reply < /dev/tty || reply=
    answer_yes "$def" "$reply"
    case $? in
      0) say "answer: yes"; return 0 ;;
      1) say "answer: no"; return 1 ;;
    esac
    say "answer y or n"
  done
  say "no answer: taken as no"; return 1
}
ufw_active() { command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q '^Status: active'; }
pkg_installed() { [ "$(dpkg-query -W -f='${db:Status-Abbrev}' "$1" 2>/dev/null | tr -d ' ')" = ii ]; }
user_unit() { systemctl --user -M "$STATION_USER@" is-active "$1" 2>/dev/null || true; }
user_enabled() { systemctl --user -M "$STATION_USER@" is-enabled "$1" 2>/dev/null || true; }
usb_has() {
  local d
  for d in /sys/bus/usb/devices/*; do
    [ "$(cat "$d/idVendor" 2>/dev/null):$(cat "$d/idProduct" 2>/dev/null)" = "$1" ] && return 0
  done
  return 1
}
station_uid() { id -u "$STATION_USER" 2>/dev/null; }
station_gid() { id -g "$STATION_USER" 2>/dev/null; }
station_home() { getent passwd "$STATION_USER" | cut -d: -f6; }

declare -A ST WHY
NEXT=()
set_stage() {  # N STATUS WHY [NEXT]
  ST[$1]=$2 WHY[$1]=$3
  say "stage $1: $2 - $3"
  [ -z "${4:-}" ] || NEXT+=("stage $1: $4")
}

# ---- --install ---------------------------------------------------------------------------
if [ "$INSTALL" = 1 ]; then
  say "---- install station-setup on this machine"
  put_file "$SELF" "$LIB_DIR/station-setup.sh" 755 root root
  put_file "$BECOME" "$LIB_DIR/become-alpha.sh" 755 root root
  put_file "$STORE_FR" "$LIB_DIR/store-first-run.sh" 755 root root
  while IFS= read -r -d '' f; do
    put_file "$f" "$LIB_DIR/store/${f#"$STAGING"/}" 644 root root
  done < <(find "$STAGING" -type f -print0)
  printf '#!/bin/sh\n# station-setup launcher, written by station-setup --install.\nexec /bin/bash %s/station-setup.sh "$@"\n' "$LIB_DIR" \
    | put_text "$LAUNCHER" 755 root root
  if [ "$DRY" = 1 ]; then say "dry run: nothing was changed"
  elif [ "$CHANGED" = 0 ]; then say "already installed: nothing changed. Run: sudo station-setup"
  else say "installed ($CHANGED file(s)). Run: sudo station-setup"; fi
  exit 0
fi

# ---- stage 1: become the station -----------------------------------------------------------
find_stick_become() {
  local label mnt
  if [ -f "$SELF_DIR/../persistence.dat" ] && [ -f "$SELF_DIR/debs/Packages" ]; then printf '%s' "$BECOME"; return 0; fi
  while read -r label mnt; do
    [ "$label" = Ventoy ] && [ -n "$mnt" ] || continue
    mnt=$(printf '%b' "$mnt")
    if [ -f "$mnt/greybeard/become-alpha.sh" ] && [ -f "$mnt/persistence.dat" ]; then
      printf '%s' "$mnt/greybeard/become-alpha.sh"; return 0
    fi
  done < <(lsblk -rno LABEL,MOUNTPOINT 2>/dev/null)
  return 1
}

# core_args: the running core's arguments, from the unit's cgroup (cgroup.procs), its MainPID
# and MainPID's children. Empty when no core runs. Read only.
core_args() {
  local main cg pids=()
  main=$(systemctl show -p MainPID --value appliance-core.service 2>/dev/null)
  cg=$(systemctl show -p ControlGroup --value appliance-core.service 2>/dev/null)
  [ -n "$cg" ] && [ -r "/sys/fs/cgroup$cg/cgroup.procs" ] && mapfile -t pids < "/sys/fs/cgroup$cg/cgroup.procs"
  if [[ $main =~ ^[1-9][0-9]*$ ]]; then pids+=("$main"); mapfile -t -O "${#pids[@]}" pids < <(pgrep -P "$main" 2>/dev/null); fi
  [ "${#pids[@]}" -gt 0 ] || return 0
  core_args_from /proc "${pids[@]}"
  return 0
}
# core_path NAME: where the core writes NAME (--db-dir, --captures, --outbox): from the running
# core, else from its launcher. Prints "PATH (SOURCE)", or nothing.
core_path() {
  local v launcher
  v=$(core_args | arg_of "$1")
  if [ -n "$v" ]; then printf '%s (running core)\n' "$v"; return; fi
  launcher=$(station_home)/.local/lib/greybeard-ale/appliance-core-launch
  [ -f "$launcher" ] || return 0
  v=$(launcher_arg "$1" < "$launcher")
  [ -z "$v" ] || printf '%s (its launcher)\n' "$v"
}

REBOOT_PENDING=0
health() {
  local now etc a ok=() warn=() note=() u s line
  now=$(hostname); etc=$(cat /etc/hostname 2>/dev/null)
  if [ "$now" = "$STATION_HOSTNAME" ]; then ok+=("hostname $now")
  elif [ "$etc" = "$STATION_HOSTNAME" ]; then warn+=("hostname is still $now: $STATION_HOSTNAME takes effect at the next boot"); REBOOT_PENDING=1
  else warn+=("hostname is $now, /etc/hostname says ${etc:-nothing}, not $STATION_HOSTNAME"); fi
  a=$(ip -4 -o addr show dev wg0 2>/dev/null | awk '{print $4}' | xargs)
  if [ "${a%%/*}" = "$WG_ADDR" ]; then
    if ping -c 2 -W 2 -q "$HUB_ADDR" >/dev/null 2>&1; then ok+=("wg0 $a, hub $HUB_ADDR answers")
    else warn+=("wg0 $a, but hub $HUB_ADDR does not answer (is there a LAN uplink?)"); fi
  else warn+=("wg0 has ${a:-no address}, not $WG_ADDR (it comes up once NetworkManager has a network)"); fi
  if [ -z "$LAN_ADDR" ]; then warn+=("ssh on the LAN: unknown, no LAN address ($LAN_BAD)")
  elif ss -Hltn 'sport = :22' 2>/dev/null | listen_set "$WG_ADDR:22" "$LAN_ADDR:22"; then ok+=("ssh on $WG_ADDR:22 and $LAN_ADDR:22 only")
  else warn+=("ssh listens on '$(ss -Hltn 'sport = :22' 2>/dev/null | awk '{print $4}' | xargs)', not exactly $WG_ADDR:22 and $LAN_ADDR:22"); fi
  # tty1: the gale-web kiosk when it is there, else gale-term. Read only: tty1 is never touched.
  if kiosk_on /; then
    s=$(systemctl is-active gale-kiosk.service 2>/dev/null)
    if [ "$s" = active ]; then ok+=("gale-kiosk active on tty1 (tty1 is the kiosk's; left alone)")
    else warn+=("gale-kiosk.service is ${s:-unknown} (tty1 is the kiosk's; left alone)"); fi
  elif [ -f /etc/systemd/system/getty@tty1.service.d/gale-term.conf ]; then
    s=$(systemctl is-active getty@tty1.service 2>/dev/null)
    if [ "$s" = active ]; then ok+=("gale-term on tty1"); else warn+=("getty@tty1 (gale-term) is ${s:-unknown}"); fi
  else
    warn+=("nothing set up on tty1: no gale-term drop-in and no gale-web kiosk")
  fi
  a=$(core_path --db-dir)
  case ${a% (*} in
    '') note+=("appliance-core's --db-dir: unknown (no running core and no launcher to read)") ;;
    *'$'*) note+=("appliance-core's --db-dir: unknown (its launcher's ${a% (*} could not be expanded)") ;;
    *) if path_under "$(readlink -m "${a% (*}")" "$STORE_MNT/greybeard-ale/$STATION_HOSTNAME/core"; then
         ok+=("appliance-core's --db-dir is on the store: ${a% (*} (${a##* (}")
       else
         note+=("appliance-core's --db-dir is ${a% (*} (${a##* (}, not on the store")
       fi ;;
  esac
  if ss -Hltn 'sport = :4100' 2>/dev/null | listen_only 127.0.0.1:4100; then ok+=("appliance-core on 127.0.0.1:4100")
  else warn+=("appliance-core is $(systemctl is-active appliance-core 2>/dev/null), not listening on 127.0.0.1:4100 alone"); fi
  # The LAN uplink, and the Wi-Fi fallback (note level).
  a=$( { ip -4 route show default; ip -6 route show default; } 2>/dev/null | default_devs | xargs)
  if [ -n "$a" ]; then ok+=("LAN uplink: $a (default route)")
  else warn+=("no default route: no LAN uplink"); fi
  s=$(systemctl is-enabled alpha-wifi-fallback.service 2>/dev/null)
  note+=("alpha-wifi-fallback is ${s:-not installed} (it turns Wi-Fi back on when the wired uplink has no default route after 120 s)")
  # The SCU-17's serial ports: who holds them open (read only; no tty is opened). Opening
  # its PTT port raises RTS/DTR, which can key the radio (Finding 10).
  while read -r line; do
    case $line in ok\ *) ok+=("${line#ok }") ;; note\ *) note+=("${line#note }") ;; esac
  done < <(scu17_report /sys /proc /dev)
  # The decode chain on the station itself (no compute check anywhere: compute is optional).
  local listen=0
  ss -Hltn 'sport = :7373' 2>/dev/null | listen_only 127.0.0.1:7373 && listen=1
  while read -r line; do
    case $line in
      ok\ *) ok+=("${line#ok }") ;;
      check\ *) warn+=("$STATION_USER's ${line#check }") ;;
      note\ *) note+=("${line#note }") ;;
    esac
  done < <(for u in "${DECODE_UNITS[@]}" ale-engine-link; do
             printf '%s %s %s\n' "$u" "$(user_enabled "$u")" "$(user_unit "$u")"
           done | decode_chain "$listen")
  s=$(user_unit gps-pps)
  if [ "$s" = active ]; then ok+=("gps-pps active"); else warn+=("$STATION_USER's gps-pps is ${s:-unknown}"); fi
  sdr_on=
  for id in "${SDR_USB[@]}"; do usb_has "$id" && sdr_on=$id; done
  if [ -n "$sdr_on" ]; then ok+=("SDRplay receiver ($sdr_on) on USB")
  else warn+=("no SDRplay receiver (${SDR_USB[*]}) on USB"); fi
  if usb_has "$UNO_USB"; then ok+=("UNO R4 on USB"); else warn+=("no UNO R4 ($UNO_USB) on USB"); fi
  for s in "${ok[@]}"; do say "    ok    $s"; done
  for s in "${warn[@]}"; do say "    check $s"; done
  for s in "${note[@]}"; do say "    note  $s"; done
  HEALTH_WARN=("${warn[@]}")
}
HEALTH_WARN=()

# stage1_safety: ModemManager must be masked. If it is not, a SAFETY item, and one [Y/n] that
# masks it and checks again. SAFETY holds what is still unsafe.
SAFETY=()
stage1_safety() {
  local en ac
  en=$(systemctl is-enabled ModemManager.service 2>/dev/null)
  ac=$(systemctl is-active ModemManager.service 2>/dev/null)
  if mm_ok "$en" "$ac"; then say "    ok    ModemManager masked"; return 0; fi
  say "    SAFETY ModemManager is ${en:-not masked} and ${ac:-unknown}. Its probe opens serial ports;"
  say "           opening the SCU-17's PTT port raises RTS/DTR, which can key the radio."
  if ask Y "SAFETY: mask ModemManager now (systemctl mask --now ModemManager.service)?"; then
    act systemctl mask --now ModemManager.service
    if [ "$DRY" = 1 ]; then SAFETY+=("ModemManager is not masked (dry run: not changed)"); return 1; fi
    en=$(systemctl is-enabled ModemManager.service 2>/dev/null)
    ac=$(systemctl is-active ModemManager.service 2>/dev/null)
    if mm_ok "$en" "$ac"; then say "    ok    ModemManager masked"; return 0; fi
  fi
  SAFETY+=("ModemManager is ${en:-not masked} and ${ac:-unknown}: mask it (answer yes at stage 1)")
  return 1
}

# stage1_lan: the LAN connection must be manual at lan.conf's address, gateway and DNS, and
# hold that address live (never a DHCP lease, so ssh on the LAN cannot move). If not, one
# [Y/n] sets it and checks again. Stage 1 is TODO or BLOCKED, with the reason, when it is not.
stage1_lan() {
  local todo dev
  if [ -n "$LAN_BAD" ]; then
    say "    check the LAN: $LAN_BAD"
    set_stage 1 BLOCKED "the LAN address cannot be fixed: $LAN_BAD" \
      "deploy the station's lan.conf from saga (deploy_station.sh --fresh), then run station-setup again"
    return 1
  fi
  todo=$(lan_live "$LAN_CONN" "$LAN_CIDR" "$LAN_GW" "$LAN_DNS")
  if [ -z "$todo" ]; then say "    ok    LAN $LAN_CONN manual at $LAN_CIDR, gateway $LAN_GW, DNS $LAN_DNS (lan.conf)"; return 0; fi
  say "    check LAN $LAN_CONN is not as lan.conf says:"
  printf '%s\n' "$todo" | sed 's/^/            /'
  if printf '%s\n' "$todo" | grep -q '^no connection '; then
    set_stage 1 BLOCKED "no NetworkManager connection $LAN_CONN (lan.conf's lan-connection)" \
      "check lan.conf's lan-connection against 'nmcli connection show', then run station-setup again"
    return 1
  fi
  if ! ask Y "Fix the LAN address: $LAN_CONN manual at $LAN_CIDR, gateway $LAN_GW, DNS $LAN_DNS (from lan.conf)?"; then
    set_stage 1 TODO "the LAN address is not fixed: ${todo%%$'\n'*}" "run station-setup again and answer yes to the LAN address"
    return 1
  fi
  act nmcli connection modify "$LAN_CONN" ipv4.method manual ipv4.addresses "$LAN_CIDR" \
    ipv4.gateway "$LAN_GW" ipv4.dns "${LAN_DNS// /,}" || { set_stage 1 BLOCKED "nmcli could not set $LAN_CONN (above)" "read the nmcli error above"; return 1; }
  dev=$(nmcli -g GENERAL.DEVICES connection show "$LAN_CONN" 2>/dev/null)
  if [ -n "$dev" ]; then act nmcli device reapply "$dev" || act nmcli connection up "$LAN_CONN"
  else act nmcli connection up "$LAN_CONN"; fi
  if [ "$DRY" = 1 ]; then set_stage 1 TODO "the LAN address is not fixed yet" "run station-setup without --dry-run"; return 1; fi
  todo=$(lan_live "$LAN_CONN" "$LAN_CIDR" "$LAN_GW" "$LAN_DNS")
  if [ -z "$todo" ]; then say "    ok    LAN $LAN_CONN manual at $LAN_CIDR (fixed now)"; return 0; fi
  printf '%s\n' "$todo" | sed 's/^/    still: /'
  set_stage 1 BLOCKED "the LAN address is still not fixed: ${todo%%$'\n'*}" "read the lines above, then run station-setup again"
  return 1
}

stage1() {
  say "---- stage 1: become the station"
  local stick out rc n
  stage1_safety
  if identity_present; then
    set_stage 1 DONE "this machine is the station ($STATION_HOSTNAME, wg0.conf, $STATION_USER). become-alpha.sh is a one-time bootstrap and is not run again: the station's files belong to their lanes"
    say "  health:"
    health
    stage1_lan
    return
  fi
  if ! stick=$(find_stick_become); then
    set_stage 1 BLOCKED "this machine is not the station yet, and the stick is not plugged in" \
      "plug in the station stick (Ventoy), then run sudo station-setup again"
    return
  fi
  say "the stick: $(dirname "$stick")"
  out=$(bash "$stick" --dry-run 2>&1); rc=$?
  printf '%s\n' "$out" >> "$WORK/become-dry.log"
  if [ "$rc" != 0 ]; then
    set_stage 1 BLOCKED "become-alpha.sh refuses: $(printf '%s\n' "$out" | grep -E 'REFUSED|FAILED' | tail -n1 | sed 's/^\[become-alpha\] //')" \
      "clear what become-alpha.sh refuses, then run station-setup again"
    return
  fi
  n=$(printf '%s\n' "$out" | sed -n 's/^\[become-alpha\] changes: \([0-9]*\).*/\1/p' | tail -n1)
  say "TODO: a fresh install. become-alpha.sh would make ${n:-some} change(s). What it would do:"
  printf '%s\n' "$out" | sed -n '/==== summary/,$p' | sed 's/^/    /'
  if ! ask Y "Make this machine the station $STATION_HOSTNAME (copies its setup from the stick, once)?"; then
    set_stage 1 TODO "not done: you said no" "run station-setup again and answer yes at stage 1"
    return
  fi
  if [ "$DRY" = 1 ]; then
    say "  would run: bash $stick"
    set_stage 1 TODO "a fresh install: become-alpha.sh has not run" "run station-setup without --dry-run"
    return
  fi
  say "  run: bash $stick"
  bash "$stick"; rc=$?
  if [ "$rc" != 0 ]; then
    set_stage 1 BLOCKED "become-alpha.sh stopped (exit $rc); its last lines above say why" "read become-alpha.sh's message above, fix it, run station-setup again"
    return
  fi
  set_stage 1 DONE "become-alpha.sh ran (once; it now refuses to run again)"
  REBOOT_PENDING=1
  say "  health:"
  health
  stage1_lan
}

# ---- stage 2: the data store ---------------------------------------------------------------
store_ready() {
  local d
  [ "$(findmnt -n -o FSTYPE,LABEL -M "$STORE_MNT" 2>/dev/null | xargs)" = "ext4 greybeard-store" ] || return 1
  [ "$(systemctl is-enabled "$STORE_UNIT" 2>/dev/null)" = enabled ] || return 1
  for d in "${STORE_DIRS[@]}" "${HOST_DIRS[@]/#/greybeard-ale/$STATION_HOSTNAME/}"; do
    [ -d "$STORE_MNT/$d" ] && [ ! -L "$STORE_MNT/$d" ] || return 1
  done
  for d in "greybeard-ale/$STATION_HOSTNAME" "${HOST_DIRS[@]/#/greybeard-ale/$STATION_HOSTNAME/}"; do
    [ "$(stat -c '%U %a' "$STORE_MNT/$d")" = "$STATION_USER 750" ] || return 1
  done
}

# store_alpm: 0 when the ALPM rule is installed as staged and every SATA host is max_performance.
store_alpm() {
  same_file "$STAGING/udev/$ALPM_RULE_NAME" "$ALPM_RULE_DST" 644 root root && [ -z "$(alpm_bad_hosts "$SCSI_HOSTS")" ]
}
# alpm_fix: install the rule, reload udev, and set max_performance now on every SATA host.
alpm_fix() {
  local h rc=0
  if put_file "$STAGING/udev/$ALPM_RULE_NAME" "$ALPM_RULE_DST" 644 root root; then act udevadm control --reload || rc=1; fi
  for h in $(alpm_bad_hosts "$SCSI_HOSTS" | cut -d= -f1); do
    act sh -c 'printf max_performance > "$1"' sh "$SCSI_HOSTS/$h/link_power_management_policy" || rc=1
  done
  return $rc
}
# store_health: the store disk's kernel I/O errors and link resets this boot, and whether the
# store is mounted read-only (ext4 emergency_ro). Sets STORE_RO and STORE_PART.
STORE_RO=0 STORE_PART=
store_health() {
  local disk ata counts io rs opts
  STORE_RO=0
  STORE_PART=$(findmnt -n -o SOURCE -M "$STORE_MNT" 2>/dev/null)
  [ -n "$STORE_PART" ] || STORE_PART=$(blkid -L greybeard-store 2>/dev/null)
  [ -n "$STORE_PART" ] || { say "    note  no greybeard-store partition found for the health check"; return 0; }
  disk=$(lsblk -no PKNAME "$STORE_PART" 2>/dev/null | head -n1)
  ata=$(ata_port_of "$(readlink -f "/sys/block/$disk" 2>/dev/null)")
  counts=$( { journalctl -k -b --no-pager -o cat 2>/dev/null || dmesg 2>/dev/null; } | kern_counts "$disk" "$ata")
  read -r io rs <<< "$counts"
  if [ "$io" = 0 ] && [ "$rs" = 0 ]; then say "    ok    this boot: no I/O errors on $disk, no link resets on ${ata:-its port}"
  else say "    check this boot: $io I/O error(s) on $disk, $rs link reset(s) on ${ata:-its port} (journalctl -k -b)"; fi
  opts=$(findmnt -n -o OPTIONS -M "$STORE_MNT" 2>/dev/null)
  if [ -n "$opts" ] && { printf '%s\n' "$opts" | opts_have ro || printf '%s\n' "$opts" | opts_have emergency_ro; }; then
    STORE_RO=1
  fi
}

stage2() {
  say "---- stage 2: the data store"
  local out rc kind bad
  # SATA link power saving off first, before the store is formatted or used (Finding 9).
  if store_alpm; then
    say "    ok    SATA link power saving is off: $ALPM_RULE_DST installed, every SATA host max_performance"
  else
    bad=$(alpm_bad_hosts "$SCSI_HOSTS" | xargs)
    same_file "$STAGING/udev/$ALPM_RULE_NAME" "$ALPM_RULE_DST" 644 root root || say "TODO: $ALPM_RULE_DST is missing or differs from the staged rule"
    [ -z "$bad" ] || say "TODO: SATA hosts not at max_performance: $bad"
    say "      With link power saving on, the store drive dropped off SATA twice (Finding 9)."
    if ! ask Y "Turn SATA link power saving off (max_performance), now and at every boot?"; then
      set_stage 2 TODO "SATA link power saving is still on; the store is not used until it is off" \
        "run station-setup again and answer yes at stage 2"
      return
    fi
    alpm_fix
    if [ "$DRY" = 0 ] && ! store_alpm; then
      set_stage 2 BLOCKED "SATA link power saving could not be turned off: $(alpm_bad_hosts "$SCSI_HOSTS" | xargs)" \
        "read the FAILED lines above, then run station-setup again"
      return
    fi
  fi
  store_health
  if [ "$STORE_RO" = 1 ]; then
    set_stage 2 BLOCKED "the store is mounted read-only: ext4 stopped writing after disk errors (emergency_ro)" \
      "power the machine off fully (not a reboot) and on again, run sudo fsck.ext4 -f $STORE_PART with the store unmounted, then run station-setup again"
    return
  fi
  if store_ready; then
    set_stage 2 DONE "$STORE_MNT is the store: $(df -h --output=size,avail "$STORE_MNT" | tail -n1 | awk '{print $1" ("$2" free)"}'), its folders are there"
    return
  fi
  if ! getent passwd "$STATION_USER" >/dev/null; then
    set_stage 2 BLOCKED "no station user $STATION_USER to own the store's folders (stage 1 makes it)" "finish stage 1"
    return
  fi
  out=$(bash "$STORE_FR" --dry-run 2>&1); rc=$?
  printf '%s\n' "$out" | sed 's/^/    /'
  if [ "$rc" != 0 ]; then
    set_stage 2 BLOCKED "$(printf '%s\n' "$out" | grep 'store_first_run: ' | tail -n1 | sed 's/^store_first_run: //')" \
      "fit the store disk, or clear what store-first-run refuses above, then run station-setup again"
    return
  fi
  if printf '%s\n' "$out" | grep -q 'already carries ext4'; then kind=mount; else kind=erase; fi
  if [ "$kind" = mount ]; then
    say "TODO: the disk is already the store; it needs its mount unit and folders"
    ask Y "Mount the data store at $STORE_MNT and lay out its folders?" || {
      set_stage 2 TODO "not done: you said no" "run station-setup again and answer yes at stage 2"; return; }
  else
    say "TODO: the disk above becomes the store. The next two questions are the erase."
    say "      Everything on it, listed above, is destroyed."
  fi
  if [ "$DRY" = 1 ]; then
    say "  would run: bash $STORE_FR --user $STATION_USER --host $STATION_HOSTNAME$( [ "$kind" = erase ] && echo '   (it asks [y/N], then for ERASE)')"
    set_stage 2 TODO "the store is not set up yet" "run station-setup without --dry-run"
    return
  fi
  say "  run: bash $STORE_FR --user $STATION_USER --host $STATION_HOSTNAME"
  out=$(bash "$STORE_FR" --user "$STATION_USER" --host "$STATION_HOSTNAME" 2>&1 | tee /dev/stderr); rc=$?
  if [ "$rc" = 0 ] && store_ready; then
    set_stage 2 DONE "$STORE_MNT is the store"
  elif printf '%s\n' "$out" | grep -q 'not confirmed'; then
    set_stage 2 TODO "the erase was not confirmed; nothing was changed" "run station-setup again when the disk may be erased"
  else
    set_stage 2 BLOCKED "store-first-run stopped: $(printf '%s\n' "$out" | tail -n1 | sed 's/^store_first_run: //')" \
      "read store-first-run's message above, then run station-setup again"
  fi
}

# ---- stage 3: the store share to the big brain ------------------------------------------
# On Alex's ruling, "Over the LAN, firewalled" (docs/station-build-voror.md, Finding 11): the
# big brain mounts the store over the station LAN. No private link, no second port, no DHCP
# from the station. The store is exported to BIG_BRAIN_ADDRS only, and ufw lets 2049 in from
# those alone, on the LAN uplink. ufw lets ssh in on wg0, and on the LAN uplink from saga
# (lan.conf's ssh-from-lan, SAGA_LAN_ADDR here) alone (Alex 2026-12-03: "USE THE LAN").
# journal_reason UNIT: the unit's last lines in this boot's journal, on one line.
journal_reason() {
  journalctl -u "$1" -b --no-pager -o cat -n 3 2>/dev/null | tail -n 3 | paste -sd ';' - | cut -c1-300
}
S3_DHCP=greybeard-store-dhcp.service
S3_EXPORTS=/etc/exports.d/greybeard-store.exports
s3_files() {  # "SRC|DST|MODE" for the files stage 3 installs
  printf '%s\n' "$WORK/s3-exports|$S3_EXPORTS|644" \
    "$STAGING/nfs/nfs.conf.d-greybeard-store.conf|/etc/nfs.conf.d/greybeard-store.conf|644" \
    "$STAGING/systemd/nfs-server-requires-store.conf|/etc/systemd/system/nfs-server.service.d/greybeard-store.conf|644"
}
s3_missing_pkgs() { local p; for p in nfs-kernel-server ufw; do pkg_installed "$p" || echo "$p"; done; }
s3_link_autoconnect() { nmcli -g connection.autoconnect con show store-link 2>/dev/null; }
# s3_todo UPLINK: one line per thing not as it should be. Empty: DONE.
s3_todo() {
  local up=$1 src dst mode l want have st
  s3_missing_pkgs | sed 's/^/package /'
  while IFS='|' read -r src dst mode; do
    same_file "$src" "$dst" "$mode" root root || echo "file $dst"
  done < <(s3_files)
  [ "$(systemctl is-enabled nfs-server.service 2>/dev/null)" = enabled ] || echo "nfs-server not enabled"
  st=$(systemctl is-active nfs-server.service 2>/dev/null)
  [ "$st" = active ] || echo "nfs-server is ${st:-unknown}: $(journal_reason nfs-server.service)"
  want=$(printf '%s\n' "${BIG_BRAIN_ADDRS[@]}" | sort -u | xargs)
  have=$(exportfs -v 2>/dev/null | export_clients "$STORE_MNT" | xargs)
  [ "$have" = "$want" ] || echo "exportfs lists '${have:-nothing}' for $STORE_MNT, not exactly '$want'"
  if command -v ufw >/dev/null; then
    ufw status 2>/dev/null | grep -q '^Status: active' || echo "ufw not active"
    ufw status verbose 2>/dev/null | grep -q '^Default: deny (incoming)' || echo "ufw does not deny incoming by default"
    ufw_store_audit "$up" "${BIG_BRAIN_ADDRS[@]}" < /etc/ufw/user.rules | sed 's/^/ufw /'
    ufw_rules | ufw_ssh_audit "$up" "$SAGA_LAN_ADDR" | sed 's/^/ufw ssh /'
  fi
  case $(systemctl is-enabled "$S3_DHCP" 2>/dev/null) in enabled|enabled-runtime|static|alias|linked) echo "$S3_DHCP is enabled (the retired link's DHCP)" ;; esac
  [ "$(systemctl is-active "$S3_DHCP" 2>/dev/null)" != active ] || echo "$S3_DHCP is running"
  l=$(ss -Hlun 'sport = :67' 2>/dev/null | awk '{print $4}' | xargs)
  [ -z "$l" ] || echo "a DHCP server listens on $l"
  [ "$(s3_link_autoconnect)" != yes ] || echo "the old store-link profile autoconnects"
}

stage3() {
  say "---- stage 3: the store share to the big brain"
  local routes up todo a pkgs stick src dst mode rc l s
  [ -z "$LAN_BAD" ] && valid_ipv4 "$SAGA_LAN_ADDR" || { set_stage 3 BLOCKED "saga's LAN address (lan.conf's ssh-from-lan) is unknown: ${LAN_BAD:-not an IPv4 address}" "deploy the station's lan.conf from saga (deploy_station.sh --fresh), then run station-setup again"; return; }
  for a in "${BIG_BRAIN_ADDRS[@]}"; do
    valid_ipv4 "$a" || { set_stage 3 BLOCKED "BIG_BRAIN_ADDRS holds '$a', not an IPv4 address" "set BIG_BRAIN_ADDRS at the top of station-setup"; return; }
  done
  [ "${#BIG_BRAIN_ADDRS[@]}" -gt 0 ] || { set_stage 3 BLOCKED "BIG_BRAIN_ADDRS is empty" "set BIG_BRAIN_ADDRS at the top of station-setup"; return; }
  up=$(ip -4 route show default 2>/dev/null | uplink_if)
  if ! [[ $up =~ ^[A-Za-z0-9._-]+$ ]]; then
    set_stage 3 BLOCKED "no IPv4 default route: no LAN uplink for the big brain to reach" "connect the station to the LAN, then run station-setup again"; return
  fi
  if [ "${ST[2]:-}" != DONE ]; then
    set_stage 3 BLOCKED "the store is not set up (stage 2): the export and its drop-in need $STORE_MNT" "finish stage 2"; return
  fi
  store_exports "$(station_uid)" "$(station_gid)" "${BIG_BRAIN_ADDRS[@]}" > "$WORK/s3-exports" \
    || { set_stage 3 BLOCKED "cannot write the export for $STATION_USER" "finish stage 1"; return; }
  say "  the LAN uplink: $up; the big brain(s): ${BIG_BRAIN_ADDRS[*]}"
  todo=$(s3_todo "$up")
  if [ -z "$todo" ]; then
    set_stage 3 DONE "$STORE_MNT is exported to ${BIG_BRAIN_ADDRS[*]} only, nfs-server is active, ufw lets 2049 in from them alone on $up and ssh in on wg0 and from saga ($SAGA_LAN_ADDR) alone on $up, and no DHCP server runs"
    s3_profile_delete; return
  fi
  say "TODO:"; printf '%s\n' "$todo" | sed 's/^/    /'
  if printf '%s\n' "$todo" | grep -q '^ufw \(ssh \)\{0,1\}extra '; then
    say "  Other ufw rules let 2049 or 22 in (the extra lines above). They are not touched; remove"
    say "  them by hand if they are not wanted, then run station-setup again."
  fi
  if ! ask Y "Share the store with ${BIG_BRAIN_ADDRS[*]} over the LAN ($up), firewalled, and retire the old private link?"; then
    set_stage 3 TODO "not done: you said no" "run station-setup again and answer yes at stage 3"; return
  fi
  rc=0
  # The retired link first: its DHCP is never enabled, and its profile never autoconnects.
  case $(systemctl is-enabled "$S3_DHCP" 2>/dev/null) in
    enabled|enabled-runtime|linked) act systemctl disable --now "$S3_DHCP" || rc=1 ;;
    *) [ "$(systemctl is-active "$S3_DHCP" 2>/dev/null)" != active ] || act systemctl stop "$S3_DHCP" || rc=1 ;;
  esac
  [ "$(s3_link_autoconnect)" != yes ] || act nmcli con mod store-link connection.autoconnect no || rc=1
  pkgs=$(s3_missing_pkgs | paste -sd, -)
  if [ -n "$pkgs" ]; then
    stick=$(find_stick_become) || stick=$BECOME
    if [ "$DRY" = 1 ]; then
      say "  would run: bash $stick --packages $pkgs ...; its own dry run says:"
      bash "$stick" --packages "$pkgs" --nvme-serial "$NVME_SERIAL" --dmi-product "$DMI_PRODUCT" --dry-run 2>&1 | sed 's/^/      /'
    else
      act bash "$stick" --packages "$pkgs" --nvme-serial "$NVME_SERIAL" --dmi-product "$DMI_PRODUCT" || rc=1
      if [ -n "$(s3_missing_pkgs)" ]; then
        set_stage 3 BLOCKED "packages not installed: $(s3_missing_pkgs | xargs)" "connect the network, then run station-setup again"; return
      fi
    fi
  fi
  while IFS='|' read -r src dst mode; do put_file "$src" "$dst" "$mode" root root; done < <(s3_files)
  act systemctl daemon-reload || rc=1
  [ "$(systemctl is-enabled nfs-server.service 2>/dev/null)" = enabled ] || act systemctl enable nfs-server.service || rc=1
  act systemctl reset-failed nfs-server.service 2>/dev/null
  act systemctl restart nfs-server.service || rc=1
  act exportfs -ra || rc=1
  if ! ufw_active; then
    say "  ufw is not active yet: its base policy first (deny in, deny routed; ssh on wg0, and from saga on $up)"
    act ufw default deny incoming; act ufw default allow outgoing; act ufw default deny routed
  fi
  # ssh: in on wg0 from the mesh, and on the LAN uplink from saga alone. Added when missing,
  # before ufw comes on; any other rule letting 22 in is reported above and left alone.
  s=$(ufw_rules | ufw_ssh_audit "$up" "$SAGA_LAN_ADDR")
  if printf '%s\n' "$s" | grep -qx 'missing wg0'; then
    act ufw allow in on wg0 to any port 22 proto tcp comment 'ssh from the mesh only' || rc=1
  fi
  if printf '%s\n' "$s" | grep -qx 'missing saga'; then
    act ufw allow in on "$up" proto tcp from "$SAGA_LAN_ADDR" to any port 22 comment 'ssh from saga on the LAN (Alex 2026-12-03: use the LAN)' || rc=1
  fi
  # The retired link's two rules, exactly: ufw deletes only the rule equal in every field but
  # the comment (ufw 0.36.2 backend_iptables.py:1049). No other rule is touched.
  l=$(ufw_store_audit "$up" "${BIG_BRAIN_ADDRS[@]}" < /etc/ufw/user.rules 2>/dev/null)
  if printf '%s\n' "$l" | grep -qx 'old nfs'; then
    act ufw delete allow in on "$OLD_LINK_IF" proto tcp from "$OLD_LINK_NET" to "$OLD_LINK_ADDR" port 2049 || rc=1
  fi
  if printf '%s\n' "$l" | grep -qx 'old dhcp'; then
    act ufw delete allow in on "$OLD_LINK_IF" proto udp from any port 68 to any port 67 || rc=1
  fi
  for a in "${BIG_BRAIN_ADDRS[@]}"; do
    printf '%s\n' "$l" | grep -qx "missing $a" || continue
    act ufw allow in on "$up" proto tcp from "$a" to any port 2049 comment 'store NFSv4 to the big brain' || rc=1
  done
  ufw_active || act ufw --force enable || rc=1
  ufw status verbose 2>/dev/null | grep -q '^Default: deny (incoming)' || act ufw default deny incoming || rc=1
  if [ "$DRY" = 1 ]; then set_stage 3 TODO "the store share is not set up yet" "run station-setup without --dry-run"; return; fi
  todo=$(s3_todo "$up")
  if [ -z "$todo" ] && [ "$rc" = 0 ]; then
    set_stage 3 DONE "$STORE_MNT is exported to ${BIG_BRAIN_ADDRS[*]} only, over $up, firewalled; ssh in on wg0 and from saga alone on $up"
  else
    set_stage 3 BLOCKED "still not done: $(printf '%s\n' "$todo" | head -n1)$( [ "$rc" = 0 ] || echo '; a command failed')" \
      "read the lines above, then run station-setup again"
    printf '%s\n' "$todo" | sed 's/^/    still: /'
  fi
  s3_profile_delete
}
# s3_profile_delete: the retired store-link profile, deleted only on a yes ([y/N]).
s3_profile_delete() {
  nmcli -t -f NAME con show 2>/dev/null | grep -qx store-link || return 0
  say "  the retired private link's NetworkManager profile store-link is still there (autoconnect $(s3_link_autoconnect))"
  if [ "$DRY" = 1 ]; then say "  would ask: Delete the old store-link profile? [y/N]"; return 0; fi
  ask N "Delete the old store-link profile (the private store link is retired)?" \
    && act nmcli con delete store-link
  return 0
}

# ---- stage 4: the station's folders on the store (checks only) -------------------------------
# It changes nothing. Each app points its own writes at these folders; stage 4 says whether
# its live config already does, and is never BLOCKED on that.
s4_app_info() {
  local base=$1 home f conf root
  home=$(station_home)
  local scan=("$home/greybeard-ale/scripts/ale_scan_alpha.sh" "$home/.config/systemd/user/ale-scan.service"
              "$home"/.config/systemd/user/ale-scan.service.d/*.conf)
  local term=(/etc/systemd/system/getty@tty1.service.d/gale-term.conf)
  say "  where the apps write now (information only; nothing is changed):"
  info() {  # WHAT DIR FILES...
    local what=$1 dir=$2; shift 2
    if points_at "$dir" "$@"; then say "    yes   $what points at $dir"
    else say "    not yet  $what does not point at $dir"; fi
  }
  info "the scanner's words (ale-scan launcher and unit)" "$base/words" "${scan[@]}"
  info "the scanner's log (ale-scan launcher and unit)" "$base/scan-log" "${scan[@]}"
  if kiosk_on /; then
    say "    note  tty1 is the gale-web kiosk's: gale-term's tty1 drop-in is not checked"
  else
    info "gale-term's words (tty1 drop-in)" "$base/words" "${term[@]}"
    info "gale-term's scan log (tty1 drop-in)" "$base/scan-log" "${term[@]}"
  fi
  core_info() {  # WHAT NAME WANT
    local v; v=$(core_path "$2")
    case ${v% (*} in
      '') say "    unknown  $1: no running core and no launcher to read (want $3)" ;;
      *'$'*) say "    unknown  $1: its launcher's ${v% (*} could not be expanded (want $3)" ;;
      *) if [ "$(readlink -m "${v% (*}")" = "$(readlink -m "$3")" ]; then say "    yes   $1 is $3 (${v##* (}"
         else say "    not yet  $1 is ${v% (*} (${v##* (} (want $3)"; fi ;;
    esac
  }
  core_info "the message core's captures (--captures)" --captures "$base/captures"
  core_info "the message core's database (--db-dir)" --db-dir "$base/core"
  core_info "the message core's outbox (--outbox)" --outbox "$base/core/outbox"
  if [ -e "$base/core.lock" ]; then say "    yes   core.lock is in $base"
  else say "    not yet  no core.lock in $base"; fi
  conf=/etc/alpha/alpha.conf
  root=$(sed -n 's/^ALPHA_RUN_ROOT=//p' "$conf" 2>/dev/null | tail -n1)
  if [ -n "$root" ] && path_under "$(readlink -m "$root")" "$base/wwv-runs"; then
    say "    yes   the WWV runs (ALPHA_RUN_ROOT) point at $base/wwv-runs"
  else
    say "    not yet  the WWV runs (ALPHA_RUN_ROOT=${root:-unset}) do not point at $base/wwv-runs"
  fi
}

stage4() {
  say "---- stage 4: the station's folders on the store (checks only)"
  local base d bad=() opts tgt
  base=$STORE_MNT/greybeard-ale/$STATION_HOSTNAME
  if [ "${ST[2]:-}" != DONE ]; then
    set_stage 4 BLOCKED "the store is not set up (stage 2)" "finish stage 2"; return
  fi
  getent passwd "$STATION_USER" >/dev/null || { set_stage 4 BLOCKED "no station user $STATION_USER" "finish stage 1"; return; }
  opts=$(findmnt -n -o OPTIONS -M "$STORE_MNT" 2>/dev/null)
  if printf '%s\n' "$opts" | opts_have noexec; then say "    ok    $STORE_MNT is mounted noexec"
  else bad+=("$STORE_MNT is not mounted noexec (${opts:-not mounted})"); fi
  for d in "$base" "${HOST_DIRS[@]/#/$base/}"; do
    if [ -L "$d" ] || [ ! -d "$d" ]; then bad+=("$d is missing, or a symlink"); continue; fi
    [ "$(stat -c %U "$d")" = "$STATION_USER" ] || { bad+=("$d is owned by $(stat -c %U "$d"), not $STATION_USER"); continue; }
    tgt=$(findmnt -n -o TARGET -T "$d" 2>/dev/null)
    [ "$tgt" = "$STORE_MNT" ] || { bad+=("$d is on ${tgt:-nothing}, not the store mount $STORE_MNT"); continue; }
    if [ "$DRY" = 1 ]; then
      sudo -n -u "$STATION_USER" test -w "$d" || { bad+=("$STATION_USER cannot write to $d"); continue; }
      say "    ok    $d: $STATION_USER's, on the store, writable (dry run: access check, no test file)"
    else
      # A test file made and removed as the station user; it leaves nothing behind.
      sudo -n -u "$STATION_USER" sh -c 'f=$(mktemp "$1/.station-setup-write.XXXXXX") && rm -f -- "$f"' sh "$d" 2>/dev/null \
        || { bad+=("$STATION_USER cannot write to $d"); continue; }
      say "    ok    $d: $STATION_USER's, on the store, $STATION_USER can write to it"
    fi
  done
  if [ "${#bad[@]}" -gt 0 ]; then
    for d in "${bad[@]}"; do say "    check $d"; done
    set_stage 4 TODO "the store layout is not right: ${bad[0]}" \
      "run sudo station-setup again: stage 2 (store-first-run) makes and fixes the folders"
  else
    set_stage 4 DONE "the station's folders under $base are in place on the noexec store"
  fi
  s4_app_info "$base"
}

# ---- run -----------------------------------------------------------------------------------
stage1
stage2
stage3
stage4

say "---- stage 5: summary"
NAMES=([1]="become the station" [2]="data store" [3]="store share to the big brain" [4]="folders on the store")
for n in 1 2 3 4; do say "  $n ${NAMES[$n]}: ${ST[$n]:-not run} - ${WHY[$n]:-}"; done
for s in "${SAFETY[@]}"; do say "  SAFETY: $s"; done
if [ "${#SAFETY[@]}" -gt 0 ]; then
  say "next: SAFETY first: ${SAFETY[0]}. Run sudo station-setup again and answer yes"
elif [ "${#NEXT[@]}" -gt 0 ]; then
  say "next: ${NEXT[0]#stage *: }"
elif [ "$REBOOT_PENDING" = 1 ]; then
  say "next: reboot (sudo reboot), then run sudo station-setup again. station-setup never reboots by itself"
elif [ "${#HEALTH_WARN[@]}" -gt 0 ]; then
  say "next: ${HEALTH_WARN[0]}"
else
  say "next: nothing. The station is in service"
fi
[ -x "$LAUNCHER" ] || say "note: station-setup is not installed here. From the stick: sudo bash $SELF --install"
[ "$DRY" = 1 ] && say "dry run: nothing was changed"
[ "$DRY" = 1 ] || say "log: $LOG"
exit 0
