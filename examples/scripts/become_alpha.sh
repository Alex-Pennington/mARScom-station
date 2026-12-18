#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# become-alpha: turn voror's fresh Linux Mint 22.3 install into the station terminal
# Alpha, offline, from Alpha's own Ventoy stick. Receive only.
# docs/station-build-voror.md section 11, Finding 2.
#
# Run it once, at voror's console, from the stick that Operatora automounted:
#
#   sudo bash /media/<user>/Ventoy/greybeard/become-alpha.sh
#
# The stick carries greybeard/become-alpha.sh (this file), greybeard/debs/ (the
# packages Alpha added over the ISO, with SHA256SUMS) and, one level up,
# persistence.dat, Alpha's casper persistence. The script loop-mounts persistence.dat
# READ-ONLY (losetup -r, mount -o ro,noload), takes Alpha's setup from its upper/
# layer, and unmounts and detaches it on every exit path. It needs no network.
#
# It refuses, and changes nothing, unless all of these hold:
#   - root is an installed system: no boot=casper on the kernel command line, / is not
#     an overlay, no /cdrom/casper;
#   - / is on the NVMe with serial EXAMPLE-DISK;
#   - DMI names an Example Workstation;
#   - the script sits on the Ventoy partition, with persistence.dat and debs/ found;
#   - it runs as root;
#   - no user operatora exists yet, or the one that exists has a locked password (so it was
#     made by this script and is not someone's login);
#   - lan.conf (the station's bare network/lan.conf) is found and well formed: the
#     station's /etc/greybeard-ale/lan.conf, else lan.conf beside this script on the stick.
#
# What it does, in this order (each step replaces a file only when it differs and skips
# what is already done, so a second run changes nothing):
#   modemmanager  first of all: ModemManager masked (systemctl mask --now). Its probe opens
#              new serial ports, and opening the SCU-17's PTT port raises RTS/DTR, which can
#              key the radio. A station never runs it (docs/station-build-voror.md, Finding 10)
#   firewall   ufw rules and ufw.conf from Alpha (deny in, ssh on wg0), plus ssh in on
#              eno1 from saga's LAN address alone (Alex 2026-12-03: "USE THE LAN"), enabled
#   ssh        Alpha's ssh host keys, sshd_config.d/10-alpha.conf and
#              ssh.socket.d/addresses.conf (192.0.2.23:22 and the station's LAN address
#              :22, FreeBind), all BEFORE openssh-server is installed, so sshd never
#              listens on any other address
#   packages   the station's packages by name, only those not installed at all (any
#              installed version is accepted, nothing is downgraded). Online (apt-get
#              update reaches every source): from the archive, current versions. Offline:
#              from debs/ on the stick, read as a local apt repository (debs/Packages), with
#              no other source. Simulated first; a failure stops it before dpkg runs
#   sshd       ssh.socket enabled and restarted; port 22 checked
#   hostname   alpha in /etc/hostname and /etc/hosts (taken at the next boot)
#   wireguard  /etc/wireguard/wg0.conf and alpha.pub, and Alpha's NetworkManager
#              wg0 profile as NetworkManager stored it (netplan 90-NM-0de6e0da...yaml):
#              autoconnect, never-default. wg-quick@wg0 stays disabled
#   network    NetworkManager profile lan-connection on eno1 (autoconnect), manual at
#              lan.conf's lan-addr, lan-gateway and lan-dns, never a DHCP lease; and ZULU
#              (Wi-Fi; works only with a Wi-Fi adapter)
#   user       station user operatora: next free uid, locked password, groups dialout plugdev
#              users, linger, /etc/sudoers.d/alpha-operatora (NOPASSWD ALL, visudo-checked)
#   home       Alpha's /home/operatora, owned by operatora, without caches and live-session
#              junk; files already there are left alone. ~/.ssh modes 700/600. saga's key
#              in authorized_keys is let in from saga's LAN address as well as its mesh one
#   radio      SDRplay API 3.15 (/opt/sdrplay_api, /usr/local/lib, /usr/local/include),
#              the SoapySDRPlay3 module, sdrplay.service left disabled (the scanner
#              starts it on demand), 66-sdrplay.rules, the two RSP2 kernel settings
#   units      appliance-core (127.0.0.1:4100), gale-term on tty1 (not when the gale-web
#              kiosk owns tty1: then getty@tty1 is left alone), multi-user default
#              target, persistent journal, smartd, alpha-prune-runs timer,
#              alpha-wwv-live and the wwv-live user unit (not enabled, as on Alpha)
#
# Receive only. It installs no m110a_tx_file, writes no Hamlib or CAT setting, keys
# nothing and enables nothing that transmits. gale-tx is copied as Alpha had it; it
# writes WAV files and keys nothing. It never installs alpha-firstboot,
# alpha-hostname, alpha-wired or the store-link staging.
#
# Options:
#   --dry-run            every check, and every action printed, nothing changed. It still
#                        loop-mounts persistence.dat read-only to read it
#   --target-root DIR    write into DIR instead of /; package, systemctl, user and other
#                        host commands are printed, not run. The host checks still run
#   --i-am-testing       with --target-root only: skip the host checks (for a test on
#                        another machine)
#   --upper DIR          with --i-am-testing only: read Alpha's upper/ from DIR instead
#                        of mounting persistence.dat
#   --packages-only      with --i-am-testing only: run the package step alone, for real,
#                        on the running root (a test chroot), and stop
#
# Modes for scripts/station_setup.sh, which reuses these steps rather than copying them:
#   --check-host         run the host checks alone and stop: exit 0 when this is the
#                        installed terminal, 1 (REFUSED) otherwise. Reads and writes nothing
#                        else, and needs neither root nor the stick
#   --nvme-serial S      with --check-host or --packages: the system NVMe's serial, for a
#                        station that is not voror
#   --dmi-product P      with --check-host or --packages: the DMI product name, likewise
#   --packages LIST      the package step alone, for the packages named (comma-separated),
#                        after the host checks, and stop. Archive first; debs/ beside this
#                        script when it is there (the stick), else the archive only.
#                        --dry-run prints it
#
# A one-time bootstrap. Once the station exists, its files belong to the lanes that run them
# (the scanner, gale-term and the core, the kiosk...), and this script must not put Alpha's
# copies back over theirs. So it refuses, and changes nothing, with "this station is already
# set up; its files now belong to their lanes", when either holds (on ROOT, / or the
# --target-root):
#   - ROOT/var/lib/station-setup/become-done exists: written at the end of a real run, with
#     the date and the commit;
#   - the hostname is already alpha, /etc/wireguard/wg0.conf is there and user operatora exists.
# --check-host and --packages do not change the station's files and are not refused.
#   --force-rebootstrap  run anyway. DESTRUCTIVE to the lanes' changes: every file this script
#                        installs is put back to Alpha's copy where it differs (the core's
#                        launcher and unit, the tty1 drop-in, the units, the firewall...)
set -euo pipefail
umask 022

usage() { sed -n '3,/^set -euo/{/^set -euo/d;s/^# \{0,1\}//;p}' "${BASH_SOURCE[0]}"; }

# kiosk_present ROOT: 0 when the gale-web kiosk owns tty1 on the system at ROOT ("" or / for
# this one): gale-kiosk.service in any systemd unit path, or a user gale-kiosk. Then this
# script neither installs gale-term's getty@tty1 drop-in nor touches getty@tty1.
# scripts/station_setup.sh asks the same question through this function.
KIOSK_UNIT=gale-kiosk.service KIOSK_USER=gale-kiosk
kiosk_present() {
  local r=${1%/} d
  for d in etc/systemd/system run/systemd/system usr/local/lib/systemd/system usr/lib/systemd/system lib/systemd/system; do
    if [ -e "$r/$d/$KIOSK_UNIT" ] || [ -L "$r/$d/$KIOSK_UNIT" ]; then return 0; fi
  done
  grep -q "^$KIOSK_USER:" "$r/etc/passwd" 2>/dev/null
}
# already_setup ROOT: 0 when the station at ROOT already exists: the marker, or hostname
# alpha with wg0.conf and user operatora. scripts/station_setup.sh asks the same question here.
BECOME_MARKER=/var/lib/station-setup/become-done
already_setup() {
  local r=${1%/}
  [ -e "$r$BECOME_MARKER" ] && return 0
  [ "$(cat "$r/etc/hostname" 2>/dev/null)" = alpha ] && [ -f "$r/etc/wireguard/wg0.conf" ] \
    && grep -q '^operatora:' "$r/etc/passwd" 2>/dev/null
}
# write_marker ROOT COMMIT: the marker, with the date and the commit this script came from.
write_marker() {
  install -d -m 755 "${1%/}$(dirname "$BECOME_MARKER")"
  printf 'become-alpha done %s\ncommit %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$2" > "${1%/}$BECOME_MARKER.new"
  mv -f "${1%/}$BECOME_MARKER.new" "${1%/}$BECOME_MARKER"
}
# with_line LINE < FILE: FILE, then LINE when no line of FILE is exactly LINE.
with_line() { awk -v l="$1" '{ print } $0 == l { f = 1 } END { if (!f) print l }'; }
# from_add ANCHOR ADDR < authorized_keys: each key whose leading from="..." list holds ANCHOR
# gets ADDR at the end of that list, when the list lacks it. Every other line passes unchanged.
from_add() {
  awk -v anchor="$1" -v a="$2" '
    match($0, /^from="[^"]*"/) {
      list = substr($0, 7, RLENGTH - 7); n = split(list, p, ","); hit = 0; has = 0
      for (i = 1; i <= n; i++) { if (p[i] == anchor) hit = 1; if (p[i] == a) has = 1 }
      if (hit && !has) { print "from=\"" list "," a "\"" substr($0, RLENGTH + 1); next }
    }
    { print }'
}
# from_has ANCHOR ADDR < authorized_keys: 0 when a key's leading from= list holds both.
from_has() {
  awk -v anchor="$1" -v a="$2" '
    match($0, /^from="[^"]*"/) {
      n = split(substr($0, 7, RLENGTH - 7), p, ","); hit = 0; has = 0
      for (i = 1; i <= n; i++) { if (p[i] == anchor) hit = 1; if (p[i] == a) has = 1 }
      if (hit && has) f = 1
    }
    END { exit !f }'
}
# ufw_has_ssh_from ADDR IF < user.rules: 0 when ufw lets 22/tcp in on IF from ADDR.
ufw_has_ssh_from() {
  awk -v a="$1" -v d="in_$2" '$1 == "###" && $2 == "tuple" && $4 == "allow" && $5 == "tcp" && $6 == "22" \
    && $7 == "0.0.0.0/0" && $8 == "any" && $9 == a && $10 == d { f = 1 } END { exit !f }'
}
# The station's LAN: a fixed address on its uplink, never a DHCP lease, so ssh on the LAN cannot
# move. Its values are the station's own, in lan.conf: the bare file network/lan.conf (ROADMAP 4.1),
# which deploy_station.sh --fresh lands at /etc/greybeard-ale/lan.conf. "KEY = VALUE" lines, # comments:
#   lan-connection  the NetworkManager connection on the uplink (a name)
#   lan-addr        the station's address and prefix, ADDR/PREFIX (prefix 8 to 30)
#   lan-gateway     the default gateway, inside lan-addr's network
#   lan-dns         the DNS servers, one or more, space or comma separated
#   ssh-from-lan    saga's LAN address: ssh is let in on the LAN from it alone
# scripts/station_setup.sh reads lan.conf through these two functions.
LAN_CONF_KEYS="lan-connection lan-addr lan-gateway lan-dns ssh-from-lan"
# lan_conf_get KEY < lan.conf: KEY's value (its last line), trimmed; nothing when it is absent.
lan_conf_get() {
  awk -v k="$1" '{ sub(/#.*/, "") } index($0, "=") {
      key = substr($0, 1, index($0, "=") - 1); val = substr($0, index($0, "=") + 1)
      gsub(/^[ \t]+|[ \t]+$/, "", key); gsub(/^[ \t]+|[ \t]+$/, "", val)
      if (key == k) { v = val; f = 1 } }
    END { if (f) print v }'
}
# lan_ipv4 A: 0 when A is a dotted IPv4 address. lan_int A: A as a 32-bit number.
lan_ipv4() {
  local IFS=. p n=0
  [[ $1 =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || return 1
  for p in $1; do [ "$((10#$p))" -le 255 ] || return 1; n=$((n + 1)); done
  [ "$n" = 4 ]
}
lan_int() { local IFS=. a b c d; read -r a b c d <<< "$1"; echo $(( (10#$a << 24) | (10#$b << 16) | (10#$c << 8) | 10#$d )); }
# lan_conf_check < lan.conf: each problem, one a line, naming the key and never its value. 0 when
# there is none: every key in LAN_CONF_KEYS once, no other key, each value of its form.
lan_conf_check() {
  local text k n bad=() conn cidr addr pfx gw dns d ssh mask
  text=$(cat)
  while read -r n k; do
    case " $LAN_CONF_KEYS " in *" $k "*) ;; *) bad+=("unknown key $k") ;; esac
    [ "$n" = 1 ] || bad+=("$k is given $n times")
  done < <(printf '%s\n' "$text" | awk '{ sub(/#.*/, "") } index($0, "=") {
             k = substr($0, 1, index($0, "=") - 1); gsub(/^[ \t]+|[ \t]+$/, "", k); print k }' | sort | uniq -c)
  conn=$(lan_conf_get lan-connection <<< "$text"); cidr=$(lan_conf_get lan-addr <<< "$text")
  gw=$(lan_conf_get lan-gateway <<< "$text"); ssh=$(lan_conf_get ssh-from-lan <<< "$text")
  dns=$(lan_conf_get lan-dns <<< "$text" | tr ',' ' ' | xargs)
  [[ $conn =~ ^[A-Za-z0-9_.-]+$ ]] || bad+=("lan-connection is not a connection name")
  addr=${cidr%/*}; pfx=${cidr#*/}
  if [ "$addr" = "$cidr" ] || ! lan_ipv4 "$addr" || ! [[ $pfx =~ ^[0-9]{1,2}$ ]] || [ "$((10#$pfx))" -lt 8 ] || [ "$((10#$pfx))" -gt 30 ]; then
    bad+=("lan-addr is not ADDR/PREFIX (an IPv4 address, prefix 8 to 30)"); addr=
  fi
  if ! lan_ipv4 "$gw"; then bad+=("lan-gateway is not an IPv4 address")
  elif [ -n "$addr" ]; then
    mask=$(( (0xffffffff << (32 - 10#$pfx)) & 0xffffffff ))
    [ "$(( $(lan_int "$gw") & mask ))" = "$(( $(lan_int "$addr") & mask ))" ] || bad+=("lan-gateway is not in lan-addr's network")
    [ "$gw" != "$addr" ] || bad+=("lan-gateway is lan-addr itself")
  fi
  [ -n "$dns" ] || bad+=("lan-dns names no server")
  for d in $dns; do lan_ipv4 "$d" || { bad+=("lan-dns holds something that is not an IPv4 address"); break; }; done
  if ! lan_ipv4 "$ssh"; then bad+=("ssh-from-lan is not an IPv4 address")
  elif [ "$ssh" = "$addr" ]; then bad+=("ssh-from-lan is lan-addr itself"); fi
  [ "${#bad[@]}" = 0 ] || { printf '%s\n' "${bad[@]}"; return 1; }
}
# Sourced (station_setup.sh, the tests), it stops here, with these functions defined.
if (return 0 2>/dev/null); then return 0; fi

NVME_SERIAL=EXAMPLE-DISK
DMI_PRODUCT='Example Workstation'
WG_ADDR=192.0.2.23
SAGA_WG_ADDR=192.0.2.2      # saga on the mesh: its key's from= list in authorized_keys
# The LAN (the station's fixed address, its gateway and DNS, saga's LAN address) is in lan.conf,
# never here: below, after the root check.
LAN_IF=eno1
OPERATORA_GROUPS=(dialout plugdev users)
LAN_UUID=00000000-0000-4000-8000-000000000001
NETPLAN_WG=etc/netplan/90-NM-0de6e0da-2ae5-4fe5-8938-9d0756a8ac5e.yaml

DRY=0 T= TESTING=0 UPPER_ARG= PKG_ONLY=0 CHECK_ONLY=0 PKG_LIST= SERIAL_ARG= DMI_ARG= FORCE=0
while [ $# -gt 0 ]; do
  case $1 in
    --dry-run) DRY=1; shift ;;
    --target-root) [ $# -ge 2 ] || { echo "--target-root needs a directory" >&2; exit 2; }; T=$2; shift 2 ;;
    --i-am-testing) TESTING=1; shift ;;
    --packages-only) PKG_ONLY=1; shift ;;
    --check-host) CHECK_ONLY=1; shift ;;
    --nvme-serial) [ $# -ge 2 ] || { echo "--nvme-serial needs a serial" >&2; exit 2; }; SERIAL_ARG=$2; shift 2 ;;
    --dmi-product) [ $# -ge 2 ] || { echo "--dmi-product needs a name" >&2; exit 2; }; DMI_ARG=$2; shift 2 ;;
    --force-rebootstrap) FORCE=1; shift ;;
    --packages) [ $# -ge 2 ] || { echo "--packages needs a list" >&2; exit 2; }; PKG_LIST=$2; shift 2 ;;
    --upper) [ $# -ge 2 ] || { echo "--upper needs a directory" >&2; exit 2; }; UPPER_ARG=$2; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option $1 (see --help)" >&2; exit 2 ;;
  esac
done

say() { printf '[become-alpha] %s\n' "$*"; }
refuse() { printf '[become-alpha] REFUSED, nothing changed: %s\n' "$*" >&2; exit 1; }
STARTED=0
die() {
  if [ "$STARTED" = 1 ] && [ "$DRY" = 0 ]; then
    printf '[become-alpha] FAILED: %s\n[become-alpha] Steps before this one are done; running the script again resumes.\n' "$*" >&2
  else
    printf '[become-alpha] FAILED, nothing changed: %s\n' "$*" >&2
  fi
  exit 1
}

if [ -n "$SERIAL_ARG$DMI_ARG" ]; then
  [ "$CHECK_ONLY" = 1 ] || [ -n "$PKG_LIST" ] || refuse "--nvme-serial and --dmi-product work only with --check-host or --packages"
  case $SERIAL_ARG$DMI_ARG in *[[:cntrl:]]*) refuse "--nvme-serial or --dmi-product holds a control character" ;; esac
  [ -z "$SERIAL_ARG" ] || NVME_SERIAL=$SERIAL_ARG
  [ -z "$DMI_ARG" ] || DMI_PRODUCT=$DMI_ARG
fi
if [ "$CHECK_ONLY" = 1 ]; then
  [ "$PKG_ONLY" = 0 ] && [ "$TESTING" = 0 ] && [ -z "$T$PKG_LIST$UPPER_ARG" ] \
    || refuse "--check-host runs alone (with --nvme-serial and --dmi-product at most)"
fi
if [ -n "$PKG_LIST" ]; then
  [ "$PKG_ONLY" = 0 ] && [ "$TESTING" = 0 ] && [ -z "$T" ] \
    || refuse "--packages runs on the real system: not with --packages-only, --i-am-testing or --target-root"
  IFS=, read -r -a PKG_NAMES <<< "$PKG_LIST"
  [ "${#PKG_NAMES[@]}" -gt 0 ] || refuse "--packages names no package"
  for p in "${PKG_NAMES[@]}"; do
    [[ $p =~ ^[a-z0-9][a-z0-9+.-]+$ ]] || refuse "--packages: '$p' is not a package name"
  done
  PKG_ONLY=1
elif [ "$PKG_ONLY" = 1 ]; then
  [ "$TESTING" = 1 ] && [ -z "$T" ] && [ "$DRY" = 0 ] \
    || refuse "--packages-only is a test mode: it needs --i-am-testing, without --target-root or --dry-run"
elif [ "$TESTING" = 1 ] && [ -z "$T" ]; then refuse "--i-am-testing works only with --target-root"; fi
if [ -n "$UPPER_ARG" ] && [ "$TESTING" = 0 ]; then refuse "--upper works only with --target-root and --i-am-testing"; fi
if [ -n "$T" ]; then
  case $T in /*) ;; *) refuse "--target-root must be an absolute path" ;; esac
  [ -d "$T" ] || refuse "--target-root $T is not a directory"
  T=$(cd "$T" && pwd -P)
  [ "$T" != / ] || refuse "--target-root / is the real system; run without --target-root"
fi
# REAL: changes the running system. Otherwise host commands are only printed.
REAL=1; { [ "$DRY" = 1 ] || [ -n "$T" ]; } && REAL=0
MODE=install; [ -n "$T" ] && MODE="target-root $T"; [ "$PKG_ONLY" = 1 ] && MODE="packages only (test)"
[ -n "$PKG_LIST" ] && MODE="packages only: ${PKG_NAMES[*]}"; [ "$DRY" = 1 ] && MODE="dry run${T:+, target-root $T}${PKG_LIST:+, packages only}"

SELF_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
STICK=$(dirname "$SELF_DIR")
PERSIST=$STICK/persistence.dat
DEBS=$SELF_DIR/debs

if [ "$CHECK_ONLY" = 0 ]; then
  say "mode: $MODE"
  say "stick folder: $SELF_DIR"
fi

# ---- host checks (before anything is read or mounted) -----------------------------------
check_host() {
  if grep -qw 'boot=casper' /proc/cmdline; then refuse "this is a live session (boot=casper): run it on voror's installed Operatora, not on a stick boot"; fi
  local fstype src disk serial product
  fstype=$(findmnt -n -o FSTYPE /)
  [ "$fstype" != overlay ] || refuse "/ is an overlay: this is a live session"
  [ ! -d /cdrom/casper ] || refuse "/cdrom/casper exists: this is a live session"
  src=$(findmnt -n -o SOURCE / | sed 's/\[.*\]$//')
  disk=$(lsblk -rnso NAME,TYPE "$src" 2>/dev/null | awk '$2 == "disk" { print $1; exit }')
  case $disk in nvme*) ;; *) refuse "/ is on ${disk:-an unknown device} ($src), not voror's NVMe" ;; esac
  serial=$(lsblk -dno SERIAL "/dev/$disk" 2>/dev/null | tr -d '[:space:]')
  [ -n "$serial" ] || serial=$(tr -d '[:space:]' < "/sys/block/$disk/device/serial" 2>/dev/null || true)
  [ "$serial" = "$NVME_SERIAL" ] || refuse "/ is on $disk with serial '${serial:-none}', not voror's NVMe $NVME_SERIAL"
  product=$(cat /sys/class/dmi/id/product_name 2>/dev/null || true)
  case $product in *"$DMI_PRODUCT"*) ;; *) refuse "DMI says '${product:-nothing}', not $DMI_PRODUCT: this is not voror" ;; esac
  say "host: installed system on $disk (serial $serial), $product"
}
if [ "$CHECK_ONLY" = 1 ]; then
  check_host
  exit 0
fi
if [ "$TESTING" = 1 ]; then
  say "--i-am-testing: host checks skipped${T:+; everything goes into $T}"
else
  check_host
fi

# ---- one time only: a station that exists belongs to its lanes ------------------------
if [ "$PKG_ONLY" = 0 ]; then
  if already_setup "$T"; then
    if [ "$FORCE" = 1 ]; then
      say "--force-rebootstrap: this station is already set up, and every file below that differs is put back to Alpha's copy, over the lanes' changes"
    else
      refuse "this station is already set up; its files now belong to their lanes (--force-rebootstrap overrides, and undoes their changes)"
    fi
  fi
elif [ "$FORCE" = 1 ]; then
  refuse "--force-rebootstrap has no meaning with --packages or --packages-only"
fi

[ "$(id -u)" = 0 ] || refuse "run it as root: sudo bash $SELF_DIR/$(basename "${BASH_SOURCE[0]}")"

# ---- stick checks --------------------------------------------------------------------
HAVE_DEBS=1
if ! { [ -f "$DEBS/SHA256SUMS" ] && [ -f "$DEBS/Packages" ]; }; then
  [ -n "$PKG_LIST" ] || refuse "no $DEBS/SHA256SUMS and Packages"
  HAVE_DEBS=0
  say "no debs/ beside this script: the packages can come from the archive only"
fi
if [ "$PKG_ONLY" = 0 ]; then
VSRC=$(findmnt -n -o SOURCE -T "$SELF_DIR")
VFS=$(findmnt -n -o FSTYPE -T "$SELF_DIR")
VLABEL=$(lsblk -no LABEL "$VSRC" 2>/dev/null | head -n1 || true)
[ "$VFS" = exfat ] && [ "$VLABEL" = Ventoy ] \
  || refuse "the script is not on a Ventoy partition ($VSRC, $VFS, label '${VLABEL:-none}')"
[ -f "$PERSIST" ] || refuse "no persistence.dat beside $SELF_DIR"
say "stick: $VSRC ($VLABEL, $VFS), persistence.dat $(du -h "$PERSIST" | cut -f1)"
fi

# ---- the station's LAN, from lan.conf (the bare file network/lan.conf) ---------------
# The station's own copy when deploy_station.sh --fresh has landed it, else the copy beside
# this script on the stick. Its values are never written into this script.
LAN_CONN= LAN_CIDR= LAN_ADDR= LAN_GW= LAN_DNS= SAGA_LAN_ADDR=
if [ "$PKG_ONLY" = 0 ]; then
  LAN_CONF=
  for f in "$T/etc/greybeard-ale/lan.conf" "$SELF_DIR/lan.conf"; do [ -f "$f" ] && { LAN_CONF=$f; break; }; done
  [ -n "$LAN_CONF" ] || refuse "no lan.conf: neither $T/etc/greybeard-ale/lan.conf nor $SELF_DIR/lan.conf (the station's bare network/lan.conf, copied beside this script)"
  LAN_BAD=$(lan_conf_check < "$LAN_CONF") || refuse "$LAN_CONF: $(printf '%s\n' "$LAN_BAD" | paste -sd ';' - | sed 's/;/; /g')"
  LAN_CONN=$(lan_conf_get lan-connection < "$LAN_CONF")
  LAN_CIDR=$(lan_conf_get lan-addr < "$LAN_CONF"); LAN_ADDR=${LAN_CIDR%/*}
  LAN_GW=$(lan_conf_get lan-gateway < "$LAN_CONF")
  LAN_DNS=$(lan_conf_get lan-dns < "$LAN_CONF" | tr ',' ' ' | xargs)
  SAGA_LAN_ADDR=$(lan_conf_get ssh-from-lan < "$LAN_CONF")
  say "LAN: $LAN_CONN on $LAN_IF, fixed at $LAN_CIDR (from $LAN_CONF)"
fi

# ---- the station user, before anything changes --------------------------------------
OPERATORA_EXISTS=0 OPERATORA_UID= OPERATORA_GID=
if [ "$PKG_ONLY" = 1 ]; then
  :
elif [ -z "$T" ]; then
  if getent passwd operatora >/dev/null; then
    OPERATORA_EXISTS=1
    OPERATORA_UID=$(id -u operatora); OPERATORA_GID=$(id -g operatora)
    PW=$(getent shadow operatora | cut -d: -f2)
    case $PW in
      '!'*|'*'*) ;;
      *) refuse "a user operatora already exists with a usable or empty password (uid $OPERATORA_UID). It looks like a login user, and this script does not take it over" ;;
    esac
  else
    # useradd takes the highest uid in UID_MIN..UID_MAX plus one: predicted, for the dry run.
    LO=$(awk '$1=="UID_MIN"{print $2}' /etc/login.defs); HI=$(awk '$1=="UID_MAX"{print $2}' /etc/login.defs)
    OPERATORA_UID=$(awk -F: -v lo="${LO:-1000}" -v hi="${HI:-60000}" \
      'BEGIN { m = lo - 1 } $3 >= lo && $3 <= hi && $3 > m { m = $3 } END { print m + 1 }' /etc/passwd)
    OPERATORA_GID=$OPERATORA_UID
  fi
else
  if [ -f "$T/etc/passwd" ] && grep -q '^operatora:' "$T/etc/passwd"; then
    OPERATORA_EXISTS=1
    OPERATORA_UID=$(awk -F: '$1=="operatora"{print $3}' "$T/etc/passwd"); OPERATORA_GID=$(awk -F: '$1=="operatora"{print $4}' "$T/etc/passwd")
  else
    OPERATORA_UID=1001 OPERATORA_GID=1001
    say "target-root: no operatora in $T/etc/passwd; uid/gid 1001 stands in for ownership in the test tree"
  fi
fi

# ---- mount Alpha's persistence read-only -----------------------------------------
LOOP= MNT= WORK=
cleanup() {
  set +e
  if [ -n "$MNT" ] && mountpoint -q "$MNT"; then umount "$MNT" || say "warning: could not unmount $MNT"; fi
  if [ -n "$LOOP" ]; then losetup -d "$LOOP" || say "warning: could not detach $LOOP"; fi
  if [ -n "$WORK" ] && [ -d "$WORK" ]; then rm -rf -- "$WORK"; fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM HUP

if [ -n "$T" ]; then WORK=$(mktemp -d "$(dirname "$T")/become-alpha-work.XXXXXX")
else WORK=$(mktemp -d /run/become-alpha.XXXXXX); fi

if [ "$PKG_ONLY" = 1 ]; then
  UPPER=
elif [ -n "$UPPER_ARG" ]; then
  UPPER=$(cd "$UPPER_ARG" && pwd -P)
  say "upper: $UPPER (given; persistence.dat not mounted)"
else
  LOOP=$(losetup -r -f --show "$PERSIST") || refuse "losetup -r on $PERSIST failed"
  MNT=$WORK/pdat; mkdir "$MNT"
  mount -o ro,noload "$LOOP" "$MNT" || refuse "mount -o ro,noload $LOOP failed"
  UPPER=$MNT/upper
  say "persistence.dat mounted read-only: $LOOP on $MNT"
fi
[ "$PKG_ONLY" = 1 ] || { [ "$(cat "$UPPER/etc/hostname" 2>/dev/null)" = alpha ] && [ -f "$UPPER/etc/wireguard/wg0.conf" ] \
  && [ -d "$UPPER/home/operatora" ]; } || refuse "$UPPER is not Alpha's persistence (hostname, wg0.conf, home/operatora)"

# ---- change tracking and helpers ------------------------------------------------------
CHANGES=0 STEP= STEP_CHANGES=0 STEP_HOST=0
DONE_STEPS=() ALREADY=() NOT_RUN=() LEFT=() HOSTCMDS=0
WOULD=; [ "$DRY" = 1 ] && WOULD="would "

step() {
  end_step
  STEP=$1 STEP_CHANGES=0 STEP_HOST=0
  say "---- $STEP"
}
end_step() {
  [ -n "$STEP" ] || return 0
  if [ "$STEP_CHANGES" != 0 ]; then DONE_STEPS+=("$STEP ($STEP_CHANGES change(s))")
  elif [ "$STEP_HOST" != 0 ]; then NOT_RUN+=("$STEP ($STEP_HOST command(s))")
  else ALREADY+=("$STEP"); fi
  STEP=
}
changed() { CHANGES=$((CHANGES + 1)); STEP_CHANGES=$((STEP_CHANGES + 1)); say "${WOULD}$*"; }

# host CMD...: a command on the running system. Run only in install mode.
host() {
  if [ "$REAL" = 1 ]; then
    say "run: $(printf '%q ' "$@")"; "$@" || die "command failed: $*"
  else
    HOSTCMDS=$((HOSTCMDS + 1)); STEP_HOST=$((STEP_HOST + 1))
    if [ "$DRY" = 1 ]; then say "would run: $(printf '%q ' "$@")"; else say "not run in target-root mode: $(printf '%q ' "$@")"; fi
  fi
}
# query CMD...: read-only command on the running system; empty in target-root mode.
query() { [ -z "$T" ] || return 0; "$@" 2>/dev/null || true; }

src() { local p=$UPPER/$1; [ -e "$p" ] || [ -L "$p" ] || die "missing from Alpha's upper/: $1"; printf '%s' "$p"; }

# put_file SRC DST MODE UID GID: install SRC as T/DST when content, mode or owner differ.
put_file() {
  local s=$1 dst=$2 mode=$3 u=$4 g=$5 d=$T$2
  [ -f "$s" ] && [ ! -L "$s" ] || die "not a regular file: $s"
  if [ -f "$d" ] && [ ! -L "$d" ] && cmp -s "$s" "$d" && [ "$(stat -c '%a %u %g' "$d")" = "${mode#0} $u $g" ]; then
    return 0
  fi
  if [ "$DRY" = 0 ]; then
    [ ! -L "$d" ] || rm -f -- "$d"
    install -D -m "$mode" -o "$u" -g "$g" "$s" "$d"
  fi
  changed "install $dst ($mode)"
}
# put_text DST MODE UID GID < content
TXT=0
put_text() { TXT=$((TXT + 1)); cat > "$WORK/text.$TXT"; put_file "$WORK/text.$TXT" "$@"; }
# put_link TARGET DST
put_link() {
  local tgt=$1 dst=$2 d=$T$2
  [ -L "$d" ] && [ "$(readlink "$d")" = "$tgt" ] && return 0
  if [ "$DRY" = 0 ]; then mkdir -p "$(dirname "$d")"; ln -sfn "$tgt" "$d"; fi
  changed "create link $dst -> $tgt"
}
# put_dir DST MODE UID GID
put_dir() {
  local dst=$1 mode=$2 u=$3 g=$4 d=$T$1
  [ -d "$d" ] && [ "$(stat -c '%a %u %g' "$d")" = "${mode#0} $u $g" ] && return 0
  if [ "$DRY" = 0 ]; then install -d -m "$mode" -o "$u" -g "$g" "$d"; fi
  changed "create directory $dst ($mode)"
}
# copy_up REL MODE UID GID: a file from upper/REL to /REL.
copy_up() { put_file "$(src "$1")" "/$1" "$2" "$3" "$4"; }
# ensure_dir DST: create T/DST (root, 755) when missing; an existing one is left as it is.
ensure_dir() {
  [ -d "$T$1" ] && return 0
  if [ "$DRY" = 0 ]; then install -d -m 755 -o 0 -g 0 "$T$1"; fi
  changed "create directory $1"
}
# pkg_ok PKG VERSION: PKG is installed at VERSION or later on the running system.
pkg_ok() {
  local iv
  iv=$(dpkg-query -W -f='${db:Status-Abbrev}|${Version}' "$1" 2>/dev/null || true)
  [ "$(printf '%s' "${iv%%|*}" | tr -d ' ')" = ii ] && dpkg --compare-versions "${iv#*|}" ge "$2"
}
# unit_state UNIT: enabled/disabled/... on the running system; empty in target-root mode.
unit_state() { query systemctl is-enabled "$1"; }

# ---- the package step ----------------------------------------------------------------
# What Alpha added over the ISO, by name (alpha-firstboot steps 8-9, and `apt install
# ssh`). apt resolves their dependencies; the stick's debs/ holds the whole closure for a
# stock Operatora 22.3.
REQ_PKGS=(openssh-server ssh ssh-import-id ncurses-term wireguard-tools rsync smartmontools
          cmake git python3-numpy python3-scipy soapysdr-tools libsoapysdr-dev python3-soapysdr)
[ -z "$PKG_LIST" ] || REQ_PKGS=("${PKG_NAMES[@]}")
APT_OPTS=(-o APT::Sandbox::User=root -o Dpkg::Options::=--force-confdef
          -o Dpkg::Options::=--force-confold --no-install-recommends)
pkg_installed() { [ "$(dpkg-query -W -f='${db:Status-Abbrev}' "$1" 2>/dev/null | tr -d ' ')" = ii ]; }
# apt_bundle ARGS: apt-get with debs/ as its ONLY source: its own sources.list, lists and
# cache under WORK, so neither the system's lists nor its archive cache take part. A local
# .deb passed on the command line is not enough: when the system's lists carry the same
# version, apt plans to fetch that version from the archive (Finding 3). No --no-download:
# with it apt skips the file: method that gives a local deb its absolute path ("Pathname to
# install is not absolute"); with the stick as the only source nothing can be downloaded.
apt_bundle() {
  apt-get -o Dir::Etc::sourcelist="$WORK/apt/sources.list" -o Dir::Etc::sourceparts="$WORK/apt/empty" \
    -o Dir::State::lists="$WORK/apt/lists" -o Dir::Cache="$WORK/apt/cache" \
    -o Dir::Cache::archives="$WORK/apt/cache/archives" "${APT_OPTS[@]}" "$@"
}
bundle_ready() {
  [ -d "$WORK/apt/lists" ] && return 0
  case $DEBS in *[[:space:]]*) die "the stick's path has a space in it ($DEBS); apt cannot use it as a source" ;; esac
  mkdir -p "$WORK/apt/lists/partial" "$WORK/apt/cache/archives/partial" "$WORK/apt/empty"
  printf 'deb [trusted=yes] file:%s ./\n' "$DEBS" > "$WORK/apt/sources.list"
  apt_bundle update -q > "$WORK/apt/update.log" 2>&1 || die "apt cannot read the stick's debs/Packages:
$(cat "$WORK/apt/update.log")"
}
# sim_check SIM: no package may be removed.
sim_check() {
  if printf '%s\n' "$1" | grep -q '^Remv '; then
    die "the install would remove packages: $(printf '%s\n' "$1" | awk '/^Remv /{print $2}' | xargs)"
  fi
}
do_packages() {
  if [ "$HAVE_DEBS" = 1 ]; then
    ( cd "$DEBS" && sha256sum -c --quiet --strict SHA256SUMS ) || die "the files in $DEBS do not match SHA256SUMS"
  fi
  local p missing=() how= sim rc
  for p in "${REQ_PKGS[@]}"; do
    if [ -n "$T" ] || ! pkg_installed "$p"; then missing+=("$p"); fi
  done
  [ "$HAVE_DEBS" = 0 ] || say "$(grep -c '^Package:' "$DEBS/Packages") debs on the stick, $(du -sh "$DEBS" | cut -f1)"
  if [ "${#missing[@]}" = 0 ]; then
    say "all station packages are installed (any installed version is kept)"
    return 0
  fi
  if [ -n "$T" ]; then
    host apt-get install -y --no-install-recommends "${missing[@]}"
    return 0
  fi
  say "not installed yet: ${missing[*]}"
  sim=$(dpkg --audit 2>&1 || true)
  [ -z "$sim" ] || die "dpkg reports half-installed packages; fix them first (dpkg --configure -a):
$sim"
  # Online first: the archive has current versions, consistent with an upgraded system.
  if [ "$DRY" = 1 ]; then
    say "dry run: apt-get update is not run; with the network up the archive is tried first"
  elif timeout 180 apt-get update -q --error-on=any -o Acquire::Retries=0 \
         -o Acquire::http::Timeout=20 -o Acquire::https::Timeout=20 > "$WORK/update.log" 2>&1; then
    rc=0; sim=$(apt-get "${APT_OPTS[@]}" install -s "${missing[@]}" 2>&1) || rc=$?
    if [ "$rc" = 0 ]; then how=archive; sim_check "$sim"
    else say "the archive cannot supply them; trying the stick:"; printf '%s\n' "$sim" | grep '^E:' >&2 || true; fi
  else
    say "the package archive is not reachable (apt-get update failed); installing from the stick"
  fi
  if [ -z "$how" ] && [ "$HAVE_DEBS" = 0 ]; then
    if [ "$DRY" = 1 ]; then
      changed "install from the archive (no debs/ here to fall back on): ${missing[*]}"
      return 0
    fi
    die "the package archive cannot supply ${missing[*]}, and there is no debs/ beside this script.
Connect the network and run it again, or run it from the stick"
  fi
  if [ -z "$how" ]; then
    bundle_ready
    rc=0; sim=$(apt_bundle install -s "${missing[@]}" 2>&1) || rc=$?
    [ "$rc" = 0 ] || die "the stick's packages cannot be installed on this system offline. Connect
voror to the network (the onboard port, or Wi-Fi) and run the script again: it then installs
them from the archive. apt said:
$sim"
    sim_check "$sim"
    how=stick
  fi
  say "simulated ($how): $(printf '%s\n' "$sim" | grep -E '^[0-9]+ upgraded' || true)"
  if [ "$DRY" = 0 ]; then
    if [ "$how" = archive ]; then
      DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get "${APT_OPTS[@]}" install -y "${missing[@]}" \
        || die "apt-get install from the archive failed"
    else
      DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt_bundle install -y "${missing[@]}" \
        || die "apt-get install from the stick failed"
    fi
    for p in "${missing[@]}"; do pkg_installed "$p" || die "$p is not installed after the install"; done
    PKGS_INSTALLED=1
  fi
  changed "install from the $how: ${missing[*]}"
}
PKGS_INSTALLED=0

STARTED=1

if [ "$PKG_ONLY" = 1 ]; then
  step packages
  do_packages
  end_step
  say "$MODE: changes $CHANGES"
  exit 0
fi

# ---- ModemManager masked, before anything else ------------------------------------------
# Before the packages and before anything enumerates a serial device: ModemManager probes
# new serial ports, and opening the SCU-17's PTT port raises RTS/DTR, which can key the
# radio. A station never runs it. Masked even when not installed, so a later install stays
# stopped. (docs/station-build-voror.md, Finding 10)
step modemmanager
if [ -n "$T" ] || [ "$(unit_state ModemManager.service)" != masked ]; then
  say "ModemManager: masking it (its probe of a serial port can key the radio through the SCU-17)"
  host systemctl mask --now ModemManager.service
  [ "$REAL" = 1 ] && STEP_CHANGES=$((STEP_CHANGES + 1))
else
  say "ModemManager: masked already"
fi

# ---- firewall ------------------------------------------------------------------------
step firewall
for f in user.rules user6.rules before.rules before6.rules after.rules after6.rules; do
  copy_up "etc/ufw/$f" 640 0 0
done
copy_up etc/ufw/ufw.conf 644 0 0
# ssh from saga on the LAN (Alex 2026-12-03: "USE THE LAN"): Alpha's rules predate it.
UFW_RULES=$T/etc/ufw/user.rules; [ "$DRY" = 1 ] && UFW_RULES=$(src etc/ufw/user.rules)
if ! ufw_has_ssh_from "$SAGA_LAN_ADDR" "$LAN_IF" < "$UFW_RULES"; then
  host ufw allow in on "$LAN_IF" proto tcp from "$SAGA_LAN_ADDR" to any port 22 comment 'ssh from saga on the LAN (Alex 2026-12-03: use the LAN)'
  [ "$REAL" = 1 ] && STEP_CHANGES=$((STEP_CHANGES + 1))
fi
if [ "$STEP_CHANGES" != 0 ] || ! query ufw status | grep -q '^Status: active'; then
  host ufw --force enable
  [ "$REAL" = 1 ] && STEP_CHANGES=$((STEP_CHANGES + 1))
fi

# ---- ssh identity, before openssh-server exists --------------------------------------
step ssh
ensure_dir /etc/ssh
for k in ecdsa ed25519 rsa; do
  copy_up "etc/ssh/ssh_host_${k}_key" 600 0 0
  copy_up "etc/ssh/ssh_host_${k}_key.pub" 644 0 0
done
ensure_dir /etc/ssh/sshd_config.d
# Alpha's two files, each with the LAN address added when it lacks it. Under socket
# activation ListenStream is what binds; ListenAddress is kept beside it, as on Alpha.
F=$(src etc/ssh/sshd_config.d/10-alpha.conf) || exit 1
put_text /etc/ssh/sshd_config.d/10-alpha.conf 644 0 0 < <(with_line "ListenAddress $LAN_ADDR" < "$F")
F=$(src etc/systemd/system/ssh.socket.d/addresses.conf) || exit 1
put_text /etc/systemd/system/ssh.socket.d/addresses.conf 644 0 0 < <(with_line "ListenStream=$LAN_ADDR:22" < "$F")
SSH_CHANGED=$STEP_CHANGES

# ---- packages ------------------------------------------------------------------------
step packages
do_packages

# ---- sshd ----------------------------------------------------------------------------
# As on Alpha: ssh.socket enabled and bound to 192.0.2.23:22 and LAN_ADDR:22 only, ssh.service not
# enabled on its own. An openssh-server installed by hand before this run may have started
# ssh.service or the socket on 0.0.0.0:22, and with other host keys: stop it and start the
# socket again, so sshd comes back on Alpha's keys and address.
step sshd
listen22() { query ss -Hltn 'sport = :22' | awk '{print $4}' | sort -u | xargs; }
WANT22=$(printf '%s\n' "$WG_ADDR:22" "$LAN_ADDR:22" | sort -u | xargs)
if [ "$SSH_CHANGED" != 0 ] || [ "$PKGS_INSTALLED" = 1 ] || [ "$(unit_state ssh.socket)" != enabled ] \
   || [ "$(unit_state ssh.service)" = enabled ] || [ "$(listen22)" != "$WANT22" ]; then
  host systemctl daemon-reload
  if [ -n "$T" ] || [ "$(unit_state ssh.service)" = enabled ]; then host systemctl disable ssh.service; fi
  host systemctl stop ssh.service
  host systemctl enable ssh.socket
  host systemctl restart ssh.socket
  [ "$REAL" = 1 ] && STEP_CHANGES=$((STEP_CHANGES + 1))
fi
if [ "$REAL" = 1 ]; then
  sleep 2
  L=$(listen22)
  if [ "$L" = "$WANT22" ]; then say "port 22 bound on $WANT22 only (FreeBind: before wg0 or eno1 has the address)"
  else LEFT+=("port 22 is bound on '${L:-nothing}', not exactly $WANT22: check ssh.socket and ssh.service"); fi
  say "host key: $(ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub 2>/dev/null || echo missing)"
  cmp -s /etc/ssh/ssh_host_ed25519_key.pub "$UPPER/etc/ssh/ssh_host_ed25519_key.pub" \
    || LEFT+=("/etc/ssh/ssh_host_ed25519_key.pub is not Alpha's")
fi

# ---- hostname ------------------------------------------------------------------------
step hostname
printf 'alpha\n' | put_text /etc/hostname 644 0 0
copy_up etc/hosts 644 0 0

# ---- wireguard -----------------------------------------------------------------------
step wireguard
put_dir /etc/wireguard 700 0 0
copy_up etc/wireguard/wg0.conf 600 0 0
copy_up etc/wireguard/alpha.pub 644 0 0
ensure_dir /etc/netplan
copy_up "$NETPLAN_WG" 600 0 0
WG_CHANGED=$STEP_CHANGES
if [ "$(unit_state wg-quick@wg0.service)" = enabled ]; then
  host systemctl disable wg-quick@wg0.service    # NetworkManager owns wg0, as on Alpha
  [ "$REAL" = 1 ] && STEP_CHANGES=$((STEP_CHANGES + 1))
fi

# ---- network -------------------------------------------------------------------------
step network
ensure_dir /etc/NetworkManager/system-connections
put_text "/etc/NetworkManager/system-connections/$LAN_CONN.nmconnection" 600 0 0 <<EOF
# voror's LAN on the onboard port, written by become-alpha: a fixed address from lan.conf,
# never a DHCP lease. The store link that wants eno1 at 10.77.0.1 is deferred while eno1 is
# the LAN (docs/station-build-voror.md).
[connection]
id=$LAN_CONN
uuid=$LAN_UUID
type=ethernet
interface-name=eno1
autoconnect=true
autoconnect-priority=10

[ethernet]

[ipv4]
method=manual
address1=$LAN_CIDR,$LAN_GW
dns=${LAN_DNS// /;};

[ipv6]
method=auto
addr-gen-mode=default

[proxy]
EOF
copy_up etc/NetworkManager/system-connections/ZULU.nmconnection 600 0 0
if [ "$STEP_CHANGES" != 0 ] || [ "$WG_CHANGED" != 0 ]; then
  host netplan generate
  host nmcli connection reload
fi
if [ -z "$T" ] && [ ! -e /sys/class/net/eno1 ]; then
  LEFT+=("no interface eno1 on this machine: $LAN_CONN cannot come up; find the LAN port with 'ip link'")
fi

# ---- station user --------------------------------------------------------------------
step user
if [ "$OPERATORA_EXISTS" = 0 ]; then
  host useradd --user-group --shell /bin/bash --home-dir /home/operatora --no-create-home \
    --comment 'Alpha station user' operatora
  if [ "$REAL" = 1 ]; then
    OPERATORA_UID=$(id -u operatora); OPERATORA_GID=$(id -g operatora); OPERATORA_EXISTS=1
  fi
  [ -n "$T" ] || changed "create user operatora (uid $OPERATORA_UID), password locked"
fi
if [ "$REAL" = 1 ]; then
  case $(getent shadow operatora | cut -d: -f2) in '!'*|'*'*) ;; *) host usermod --lock operatora; STEP_CHANGES=$((STEP_CHANGES + 1)) ;; esac
fi
for g in "${OPERATORA_GROUPS[@]}"; do
  if [ -n "$T" ]; then
    host usermod -aG "$g" operatora
  elif ! id -nG operatora 2>/dev/null | tr ' ' '\n' | grep -qx "$g"; then
    host usermod -aG "$g" operatora
    changed "operatora into group $g"
  fi
done
ensure_dir /var/lib/systemd/linger
put_text /var/lib/systemd/linger/operatora 644 0 0 < /dev/null
printf '%s\n' '# Station user operatora: password-less sudo, as Alpha had through casper' \
  '# (/etc/sudoers.d/casper). The scanner runs sudo -n systemctl start sdrplay.service.' \
  'operatora ALL=(ALL) NOPASSWD: ALL' > "$WORK/sudoers"
chmod 0440 "$WORK/sudoers"
visudo -cqf "$WORK/sudoers" >/dev/null || die "visudo rejects the sudoers line"
put_file "$WORK/sudoers" /etc/sudoers.d/alpha-operatora 440 0 0

# ---- operatora's home ---------------------------------------------------------------------
step home
put_dir /home/operatora 750 "$OPERATORA_UID" "$OPERATORA_GID"
RS=(rsync -a -O --no-devices --no-specials --ignore-existing --numeric-ids
    --chown="$OPERATORA_UID:$OPERATORA_GID" --itemize-changes
    --exclude=/.cache/ --exclude=/.gvfs/ --exclude=/.gnupg/ --exclude=/Desktop/
    --exclude=/.sudo_as_admin_successful --exclude=/.gtkrc-2.0 --exclude=/.gtkrc-xfce
    --exclude=/.config/caja/ --exclude=/.config/gnome-initial-setup-done
    --exclude=/.config/ibus-mozc-gnome-initial-setup-done
    --exclude=/.local/share/gvfs-metadata/ --exclude=/.local/share/flatpak/
    --exclude=/.local/share/ice/ --exclude=/.local/share/applications/ --exclude=/.local/state/
    --exclude='/.ssh/*.bak-*' --exclude=/.ssh/known_hosts.old
    --exclude=/.local/lib/greybeard-ale/m110a_tx_file
    --exclude=/.local/lib/greybeard-ale/appliance-core-launch)
[ "$DRY" = 1 ] && RS+=(--dry-run)
if [ "$DRY" = 1 ] && [ ! -d "$T/home/operatora" ]; then
  N=$(cd "$UPPER/home/operatora" && find . -mindepth 1 | wc -l)
  [ "$N" = 0 ] || changed "copy Alpha's /home/operatora (about $N entries, less caches and junk)"
else
  N=$("${RS[@]}" "$UPPER/home/operatora/" "$T/home/operatora/" | grep -c . || true)
  [ "$N" = 0 ] || changed "copy $N entries of Alpha's /home/operatora (files already there left alone)"
fi
# The core's launcher names operatora's runtime dir by uid; Alpha's operatora was 1000.
sed "s#/run/user/1000/#/run/user/$OPERATORA_UID/#g" "$(src home/operatora/.local/lib/greybeard-ale/appliance-core-launch)" \
  | put_text /home/operatora/.local/lib/greybeard-ale/appliance-core-launch 755 "$OPERATORA_UID" "$OPERATORA_GID"
# saga's key, from=-limited to its mesh address on Alpha, is let in from its LAN address too.
AK=home/operatora/.ssh/authorized_keys
if [ -f "$T/$AK" ]; then F=$T/$AK; else F=$(src "$AK") || exit 1; fi
if from_has "$SAGA_WG_ADDR" "$SAGA_LAN_ADDR" < "$F"; then :
elif from_add "$SAGA_WG_ADDR" "$SAGA_LAN_ADDR" < "$F" | from_has "$SAGA_WG_ADDR" "$SAGA_LAN_ADDR"; then
  put_text "/$AK" 600 "$OPERATORA_UID" "$OPERATORA_GID" < <(from_add "$SAGA_WG_ADDR" "$SAGA_LAN_ADDR" < "$F")
else
  LEFT+=("no key in ~operatora/$AK has a from= list naming saga ($SAGA_WG_ADDR): ssh from saga on the LAN is not let in")
fi
if [ -d "$T/home/operatora/.ssh" ]; then
  [ "$(stat -c %a "$T/home/operatora/.ssh")" = 700 ] || { [ "$DRY" = 1 ] || chmod 700 "$T/home/operatora/.ssh"; changed "chmod 700 ~operatora/.ssh"; }
  for f in "$T"/home/operatora/.ssh/*; do
    [ -f "$f" ] && [ ! -L "$f" ] || continue
    case $f in *.pub) m=644 ;; *) m=600 ;; esac
    [ "$(stat -c %a "$f")" = $m ] || { [ "$DRY" = 1 ] || chmod $m "$f"; changed "chmod $m ~operatora/.ssh/$(basename "$f")"; }
  done
fi

# ---- radio stack, receive only -------------------------------------------------------
step radio
put_dir /opt/sdrplay_api 755 0 0
copy_up opt/sdrplay_api/sdrplay_apiService 755 0 0
copy_up usr/local/lib/libsdrplay_api.so.3.15 644 0 0
put_link /usr/local/lib/libsdrplay_api.so.3.15 /usr/local/lib/libsdrplay_api.so.3
put_link /usr/local/lib/libsdrplay_api.so.3 /usr/local/lib/libsdrplay_api.so
for h in "$UPPER"/usr/local/include/sdrplay_api*.h; do
  copy_up "usr/local/include/$(basename "$h")" 644 0 0
done
copy_up usr/local/lib/SoapySDR/modules0.8/libsdrPlaySupport.so 644 0 0
LIB_CHANGED=$STEP_CHANGES
copy_up etc/systemd/system/sdrplay.service 644 0 0
copy_up etc/udev/rules.d/66-sdrplay.rules 644 0 0
copy_up etc/sysctl.d/90-sdrplay-min-free.conf 644 0 0
copy_up etc/tmpfiles.d/usbfs-memory.conf 644 0 0
if [ "$STEP_CHANGES" != 0 ]; then
  [ "$LIB_CHANGED" != 0 ] && host ldconfig
  host systemctl daemon-reload
  host sysctl -q --load=/etc/sysctl.d/90-sdrplay-min-free.conf
  host systemd-tmpfiles --create /etc/tmpfiles.d/usbfs-memory.conf
  host udevadm control --reload
fi
# Alpha never enabled it: the scanner starts and stops it with sudo -n.
if [ "$(unit_state sdrplay.service)" = enabled ]; then
  host systemctl disable sdrplay.service
  [ "$REAL" = 1 ] && STEP_CHANGES=$((STEP_CHANGES + 1))
fi

# ---- units ---------------------------------------------------------------------------
step units
copy_up etc/systemd/system/appliance-core.service 644 0 0
if kiosk_present "$T"; then
  say "tty1 belongs to the gale-web kiosk; left alone"
  TTY1="the gale-web kiosk on tty1 (left alone)"
else
  sed "s#/run/user/1000/#/run/user/$OPERATORA_UID/#g" "$(src etc/systemd/system/getty@tty1.service.d/gale-term.conf)" \
    | put_text /etc/systemd/system/getty@tty1.service.d/gale-term.conf 644 0 0
  TTY1="gale-term on tty1"
fi
copy_up etc/systemd/journald.conf.d/60-alpha.conf 644 0 0
copy_up etc/systemd/system/alpha-prune-runs.service 644 0 0
copy_up etc/systemd/system/alpha-prune-runs.timer 644 0 0
copy_up usr/local/sbin/alpha-prune-runs 755 0 0
copy_up etc/alpha/alpha.conf 644 0 0
copy_up usr/local/bin/alpha-wwv-live 755 0 0
copy_up etc/systemd/user/wwv-live.service 644 0 0
[ "$STEP_CHANGES" != 0 ] && host systemctl daemon-reload
for u in appliance-core.service alpha-prune-runs.timer smartmontools.service; do
  if [ "$(unit_state "$u")" != enabled ]; then
    host systemctl enable "$u"
    [ "$REAL" = 1 ] && STEP_CHANGES=$((STEP_CHANGES + 1))
  fi
done
if [ -n "$T" ] || [ "$(query systemctl get-default)" != multi-user.target ]; then
  host systemctl set-default multi-user.target
  [ "$REAL" = 1 ] && STEP_CHANGES=$((STEP_CHANGES + 1))
fi
end_step

# ---- report --------------------------------------------------------------------------
echo
say "==== summary ($MODE)"
if [ "${#DONE_STEPS[@]}" -gt 0 ]; then
  if [ "$DRY" = 1 ]; then say "would change:"; else say "changed:"; fi
  for s in "${DONE_STEPS[@]}"; do say "  $s"; done
fi
if [ "${#NOT_RUN[@]}" -gt 0 ]; then
  say "host commands only, printed and not run:"; for s in "${NOT_RUN[@]}"; do say "  $s"; done
fi
if [ "${#ALREADY[@]}" -gt 0 ]; then
  say "already done, skipped:"; for s in "${ALREADY[@]}"; do say "  $s"; done
fi
if [ "$HOSTCMDS" -gt 0 ]; then
  say "changes: $CHANGES; host commands printed, not run: $HOSTCMDS"
else
  say "changes: $CHANGES"
fi
say "operatora: uid $OPERATORA_UID, groups ${OPERATORA_GROUPS[*]}, password locked; login by ssh key on wg0 or from saga on the LAN, $TTY1"
cat <<EOF
[become-alpha] still left:
[become-alpha]   - REBOOT. The hostname alpha, $TTY1, the console-only boot
[become-alpha]     (multi-user.target), operatora's user units (linger) and the persistent journal
[become-alpha]     take effect at the next boot. wg0 comes up with NetworkManager once a
[become-alpha]     network is there ($LAN_CONN on eno1, or ZULU with a Wi-Fi adapter).
[become-alpha]   - After the reboot there is no desktop at boot. Alex's own user is unchanged:
[become-alpha]     log in on tty2 (Ctrl+Alt+F2), or 'sudo systemctl start lightdm' for the desktop.
[become-alpha]   - The store link is DEFERRED: it wants eno1 at 10.77.0.1, and eno1 is the LAN
[become-alpha]     for now. alpha-wired and the store-link staging were not installed.
[become-alpha]   - The data store's first run, scripts/store_first_run.sh from the greybeard-ale
[become-alpha]     repo (not in Alpha's ~/greybeard-ale checkout), once the drive is fitted.
[become-alpha]   - hub: voror's old peer 192.0.2.21 is dead (its key is gone with the old
[become-alpha]     system). Alpha's peer 192.0.2.23 is the one voror now uses.
[become-alpha]   - The RSP2 and the GPS PPS board move from Alpha to voror.
[become-alpha]   - Alpha stays off for good: two machines with one WireGuard key fight.
[become-alpha] notes:
[become-alpha]   - The builds (~/greybeard-ale/build, ~/wwv-live, gale-term, the core) came over as
[become-alpha]     Alpha built them, -march=native on a Celeron N2930 (Silvermont). Coffee Lake
[become-alpha]     runs every instruction Silvermont has. They were not rebuilt.
[become-alpha]   - Receive only: m110a_tx_file was left out; gale-tx is there as Alpha had it
[become-alpha]     (it writes WAV files and keys nothing). Nothing that keys is enabled.
[become-alpha]   - operatora's uid here is $OPERATORA_UID, not Alpha's 1000: gale-term.conf and
[become-alpha]     appliance-core-launch were rewritten to /run/user/$OPERATORA_UID/ale-scan.sock.
EOF
for l in "${LEFT[@]}"; do say "  ! $l"; done
if [ "$REAL" = 1 ]; then
  COMMIT=$(git -C "$SELF_DIR" rev-parse --short HEAD 2>/dev/null || cat "$SELF_DIR/COMMIT" 2>/dev/null || echo unknown)
  write_marker "" "$COMMIT"
  say "marker: $BECOME_MARKER (commit $COMMIT). A rerun now refuses; the station's files belong to their lanes"
fi
if [ "$DRY" = 1 ]; then say "dry run: nothing was changed"; fi
say "persistence.dat is unmounted and detached on exit"
