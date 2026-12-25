#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Install the mARScom message core, web screen and station controller on this computer. No radio
# hardware is needed: the controller runs with no radio (radio = none). Run it on the station computer as the station user (not as root). sudo can ask for a password.
#
#   scripts/install.sh              all stages
#   scripts/install.sh --dry-run    change nothing; print each command and file
#   scripts/install.sh --stage N    run stage N only
#   scripts/install.sh --to N       run the stages up to N
#
# Stage 7, the station screen. With no option the script asks, or does nothing when there is no terminal.
#   --screen remote    your other computers open the screen in a browser, over your VPN, with a login
#   --screen monitor   a monitor at the station: not in this version
#   --screen both      remote now; the monitor is not in this version
#   --screen none      remove what this stage made
#   --vpn NAME         the VPN interface (needed when there is not exactly one WireGuard interface)
#   --screen-password-file FILE   the screen password, first line of FILE (else the script asks)
#
# Stage 0 (preflight) and stage 10 (lock check) always run. Transmit stays locked: this script
# writes no step marker, grants no ALE answer and installs no keying service. With no radio the
# controller refuses every request that would key, tune or order a transmission. Stage 8 does not
# change a computer that has a radio configured.
# MARSCOM_INDEX_REF=REF takes the pins of that index commit or branch (first run: main).
# Design: docs/install-from-scratch.md.
set -uo pipefail

PATH=/usr/sbin:/usr/bin:/sbin:/bin  # the system's tools only, never a private toolchain
export PATH LC_ALL=C.UTF-8
export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
umask 022

BASE=$HOME/.local/share/marscom-install
STATE=$HOME/.local/state/marscom-install
SRC=$BASE/src CORE=$BASE/core WEB=$BASE/web CAPTURES=$BASE/captures
DATA=$HOME/.local/share/phoenix-nest-mars
CONF=$HOME/.config/phoenix-nest-mars/appliance.conf
UNIT=$HOME/.config/systemd/user/appliance-core.service
BIN=$HOME/.local/bin
EXAMPLE=$HOME/.local/share/appliance-core/appliance.conf.example
GIT_BASE=https://github.com/Alex-Pennington
REPOS=(mARScom-apps mARScom-network mARScom-contracts mARScom-web mARScom-modem mARScom-link)
# The controller's station files are those of the checkout that holds this script. A script copied
# alone takes the station repository at the index's pin.
OWN=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
if [[ -f $OWN/tools/gale_rx.py ]]; then STATION_SRC=$OWN; else STATION_SRC=$SRC/mARScom-station; REPOS+=(mARScom-station); fi
TREE=$BASE/station                  # the controller's files: station, modem and link, as one tree
TABLES=/etc/greybeard-ale
GALE_DATA=$HOME/.local/share/greybeard-ale/private/rx-sched
RX_CONF=$GALE_DATA/gale-rx.conf
RX_UNIT=/etc/systemd/system/gale-rx.service
CTL=/run/gale-rx/control.sock
PACKAGES=(ca-certificates git build-essential cmake pkg-config python3 libsqlite3-dev libssl-dev
          zlib1g-dev libexpat1-dev python3-numpy python3-scipy python3-serial alsa-utils acl codec2
          nodejs npm)
KEYING_UNITS=('gale-key*' 'gale-rx*' 'gale-live*' 'gale-appa*' 'gale-rtp*')
MARKERS=(DUMMY_LOAD_CONFIRMED PTT_CONFIRMED ON_AIR_ENABLED)
KEY_STATE=/var/lib/gale-key
URL=http://127.0.0.1:4101/
SCREEN_DIR=/etc/marscom-screen
SCREEN_UNIT=/etc/systemd/system/marscom-screen.service
SCREEN_PORT=8101
UFW_COMMENT="marscom-screen, made by scripts/install.sh"
SCREEN='' VPN='' ADDR='' PWFILE='' PASSWORD='' SCREEN_NOTE="not chosen"

NAMES=([0]="Preflight" [1]="Mask ModemManager" [2]="Packages" [3]="Sources" [4]="Message core"
       [5]="Web screen" [6]="Settings and service" [7]="Station screen" [8]="Radio" [9]="Receiver" [10]="Lock check")
RESULT=([9]="not in this version")
DRY=0 ONLY='' TO=10 LOG='' CURRENT='' FETCHED=''

usage() { sed -n '3,/^set -uo/p' "$0" | sed '$d;s/^# \{0,1\}//'; }
while (($#)); do
    case $1 in
        --dry-run) DRY=1 ;;
        --stage) ONLY=${2-}; shift ;;
        --to) TO=${2-}; shift ;;
        --screen) SCREEN=${2:-?}; shift ;;
        --vpn) VPN=${2-}; shift ;;
        --screen-password-file) PWFILE=${2-}; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown option: $1. Use --help." >&2; exit 2 ;;
    esac
    shift || { echo "A value is missing after the last option." >&2; exit 2; }
done
[[ $SCREEN =~ ^(remote|monitor|both|none)?$ ]] || { echo "--screen is remote, monitor, both or none." >&2; exit 2; }
for n in "$TO" "${ONLY:-0}"; do
    [[ $n =~ ^([0-9]|10)$ ]] || { echo "A stage is a number from 0 to 10." >&2; exit 2; }
done

# ---- Output and log ----

# The log holds no address and no home path (the user name can be a call).
mask() {
    sed -u -E -e "s|${HOME}|~|g" -e 's/127\.0\.0\.1/LOOPBACK/g' \
        -e 's/\b([0-9]{1,3}\.){3}[0-9]{1,3}\b/x.x.x.x/g' -e 's/LOOPBACK/127.0.0.1/g'
}
log() { [[ -z $LOG ]] || printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*" | mask >>"$LOG"; }
say() { printf '%s\n' "$*"; log "$*"; }
die() {
    say "STOP: $*" >&2
    [[ -z $LOG ]] || say "The log is $LOG" >&2
    exit 1
}
would() { printf '  would %s\n' "$*"; }
# Run a command. Its output goes to the log. A dry run only prints it.
run() {
    if ((DRY)); then would "run: $*"; return 0; fi
    log "+ $*"
    "$@" 2>&1 | mask >>"$LOG"
    local rc=${PIPESTATUS[0]}
    log "= exit $rc"
    return "$rc"
}
must() {
    run "$@" && return 0
    tail -n 30 "$LOG" >&2
    die "This command failed: $*"
}
# As must, for a command whose output can hold the station call: log the result only.
quiet() {
    if ((DRY)); then would "run: $*"; return 0; fi
    log "+ $*"
    "$@" >/dev/null 2>&1
    local rc=$?
    log "= exit $rc"
    ((rc == 0)) || die "This command failed: $*"
}
record() {  # record FILE TEXT
    if ((DRY)); then would "write $1"; return 0; fi
    log "write $1"
    printf '%s\n' "$2" >"$1" || die "Cannot write $1"
}

# ---- Stage 0: preflight ----

check_0() {
    local id version
    ((EUID != 0)) || die "Do not run this script as root. Run it as the station user."
    [[ $HOME =~ ^[A-Za-z0-9_./-]+$ ]] || die "The home folder path has a space or a special character. Use an account without one."
    # shellcheck source=/dev/null
    id=$(. /etc/os-release && echo "${ID-}") version=$(. /etc/os-release && echo "${VERSION_ID-}")
    case $id:$version in
        linuxmint:22.3|ubuntu:24.04) ;;
        *) die "This computer runs $id $version. The script accepts Linux Mint 22.3 and Ubuntu 24.04 only." ;;
    esac
    [[ $(uname -m) == x86_64 ]] || die "This computer is $(uname -m). The script accepts x86_64 only."
    [[ -d /run/systemd/system ]] || die "systemd does not run on this computer."
    command -v sudo >/dev/null || die "sudo is not installed."
    (($(df -Pk "$HOME" | awk 'NR==2 {print $4}') >= 3145728)) || die "Less than 3 GB is free in the home folder."
    ! systemctl cat appliance-core.service >/dev/null 2>&1 ||
        die "A system service appliance-core is on this computer. This script does not change it."
    if [[ ! -e $STATE/owns-core ]]; then
        [[ -z $(ls -A "$DATA" 2>/dev/null) ]] ||
            die "$DATA holds data that this script did not make. It is not changed. Move it away first."
        [[ ! -e $CONF && ! -e $BIN/appliance-core && ! -e $UNIT ]] ||
            die "A message core that this script did not install is here. It is not changed."
    fi
    [[ ! -e /srv/greybeard-store ]] || say "  /srv/greybeard-store is there. This script does not touch it."
}

# ---- Stage 1: ModemManager ----

check_1() { [[ $(systemctl is-enabled ModemManager.service 2>/dev/null) == masked ]]; }
work_1() {
    must sudo systemctl mask ModemManager.service
    ! systemctl is-active -q ModemManager.service || must sudo systemctl stop ModemManager.service
}

# ---- Stage 2: packages ----

missing_packages() {
    local p
    for p in "${PACKAGES[@]}"; do
        [[ $p == npm && -x /usr/bin/npm ]] && continue  # a NodeSource nodejs brings its own npm
        [[ $(dpkg-query -W -f='${db:Status-Status}' "$p" 2>/dev/null) == installed ]] || echo "$p"
    done
}
check_2() { [[ -z $(missing_packages) ]] && python3 -I -c 'import numpy, scipy, serial' 2>/dev/null; }
work_2() {
    local missing
    mapfile -t missing < <(missing_packages)
    ((${#missing[@]})) || die "The packages are installed, but python3 cannot import numpy, scipy and serial."
    must sudo apt-get -o DPkg::Lock::Timeout=600 update
    must sudo env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y --no-install-recommends "${missing[@]}"
}

# ---- Stage 3: sources at the index's pins ----

pin() {
    local sha
    sha=$(awk -v r="$1" '$1 == r {print $2}' "$SRC/mARScom/station-pins.txt" 2>/dev/null)
    [[ $sha =~ ^[0-9a-f]{40}$ ]] && echo "$sha" || echo "PIN-OF-$1"
}
at_pin() { [[ $(git -C "$SRC/$1" rev-parse HEAD 2>/dev/null) == "$(pin "$1")" ]]; }
clean() {
    [[ ! -d $SRC/$1/.git ]] || [[ -z $(git -C "$SRC/$1" status --porcelain -uno 2>/dev/null) ]] ||
        die "$SRC/$1 has local changes. This script does not change them."
}
fetch() {  # fetch REPO REF [download_source]
    clean "$1"
    [[ -d $SRC/$1/.git ]] || must git init -q "$SRC/$1"
    must "${3:-git}" -C "$SRC/$1" fetch -q --depth=1 "$GIT_BASE/$1.git" "$2"
    must git -C "$SRC/$1" -c advice.detachedHead=false checkout -q --detach FETCH_HEAD
}
check_3() {
    local r
    [[ -z ${MARSCOM_INDEX_REF-} || -n $FETCHED ]] || return 1
    for r in "${REPOS[@]}"; do at_pin "$r" || return 1; done
}
work_3() {
    local r
    must mkdir -p "$SRC"
    if [[ -n ${MARSCOM_INDEX_REF-} || ! -f $SRC/mARScom/station-pins.txt ]]; then
        fetch mARScom "${MARSCOM_INDEX_REF:-main}"
    fi
    FETCHED=1
    # shellcheck source=/dev/null  # the index's Git retry helper
    ((DRY)) || . "$SRC/mARScom/download-source.sh" || die "The index has no download-source.sh."
    for r in "${REPOS[@]}"; do
        at_pin "$r" || fetch "$r" "$(pin "$r")" download_source
    done
    ((DRY)) || log "index $(git -C "$SRC/mARScom" rev-parse HEAD)"
}

# ---- Stage 4: message core ----

core_pins() { echo "$(pin mARScom-apps) $(pin mARScom-network) $(pin mARScom-contracts)"; }
check_4() {
    [[ $(cat "$STATE/core.pins" 2>/dev/null) == "$(core_pins)" && -x $BIN/appliance-core && -x $BIN/appliance-cli && -f $UNIT ]]
}
work_4() {
    ((DRY)) || at_pin mARScom-apps || die "The sources are not there. Run stage 3 first."
    record "$STATE/owns-core" "The message core and its data on this account were made by scripts/install.sh."
    must rm -rf "$CORE"
    must python3 -IB "$SRC/mARScom-apps/assemble.py" "$SRC/mARScom-network" "$SRC/mARScom-contracts" "$CORE"
    ((DRY)) || say "  The build and its tests can take some minutes."
    # Builds, runs ctest, installs into ~/.local and writes the settings file and the user unit.
    must sh "$CORE/packaging/install.sh"
    record "$STATE/core.pins" "$(core_pins)"
    record "$STATE/restart-needed" "A new core is installed."
}

# ---- Stage 5: web screen ----

check_5() { [[ $(cat "$STATE/web.pin" 2>/dev/null) == "$(pin mARScom-web)" && -f $WEB/index.html ]]; }
work_5() {
    ((DRY)) || at_pin mARScom-web || die "The sources are not there. Run stage 3 first."
    must npm --prefix "$SRC/mARScom-web" ci --no-audit --no-fund
    must npm --prefix "$SRC/mARScom-web" run build  # ends with scripts/check-offline.mjs
    must rm -rf "$WEB"
    must cp -r "$SRC/mARScom-web/dist" "$WEB"
    record "$STATE/web.pin" "$(pin mARScom-web)"
}

# ---- Stage 6: settings, linger, start ----

settings() { printf '%s\n' "link = controller" "captures = $CAPTURES" "web-port = 4101" "web-root = $WEB"; }
settings_ok() {
    local line
    [[ -d $CAPTURES ]] || return 1
    while read -r line; do grep -qxF -- "$line" "$CONF" 2>/dev/null || return 1; done < <(settings)
}
lingering() { [[ $(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null) == yes ]]; }
core_status() { "$BIN/appliance-cli" status 2>/dev/null; }
http_ok() {
    python3 -I -c 'import sys, urllib.request
sys.exit(urllib.request.urlopen(sys.argv[1], timeout=5).status != 200)' "$URL" 2>/dev/null
}
answers() { systemctl --user is-active -q appliance-core && core_status >/dev/null && http_ok; }
check_6() {
    settings_ok && lingering && systemctl --user is-enabled -q appliance-core 2>/dev/null &&
        [[ ! -e $STATE/restart-needed ]] && answers
}
write_settings() {
    if ((DRY)); then
        would "write $CONF with these lines:"
        settings | sed 's/^/      /'
        return 0
    fi
    [[ -f $CONF && -f $EXAMPLE ]] || die "The message core is not installed. Run stage 4 first."
    # Change the file only while it is still the installer's example.
    diff -q <(grep -v '^tx-cmd' "$CONF") <(grep -v '^tx-cmd' "$EXAMPLE") >/dev/null ||
        die "$CONF was changed by hand. Set these lines in it, then run again: $(settings | paste -sd ';')"
    log "write $CONF: $(settings | paste -sd ';')"
    sed -E -e "s|^link *=.*|link = controller|" -e "s|^captures *=.*|captures = $CAPTURES|" \
        -e "s|^#? *web-port *=.*|web-port = 4101|" -e "s|^#? *web-root *=.*|web-root = $WEB|" \
        "$CONF" >"$CONF.new" || die "Cannot write $CONF.new"
    { chmod 600 "$CONF.new" && mv "$CONF.new" "$CONF"; } || die "Cannot write $CONF"
}
work_6() {
    local i
    must mkdir -p "$CAPTURES"
    settings_ok || write_settings
    lingering || must sudo loginctl enable-linger "$(id -un)"
    if ((!DRY)); then
        for ((i = 0; i < 30; i++)); do systemctl --user show-environment >/dev/null 2>&1 && break; sleep 1; done
    fi
    quiet "$BIN/appliance-core" --config "$CONF" --check
    must systemctl --user daemon-reload
    must systemctl --user enable appliance-core
    must systemctl --user restart appliance-core
    ((DRY)) && return 0
    rm -f "$STATE/restart-needed"
    for ((i = 0; i < 60; i++)); do answers && return 0; sleep 1; done
    say "  See: journalctl --user -u appliance-core"
}

# ---- Stage 7: station screen ----
# "remote": nginx, as a unit of its own, gives the core's screen port to the VPN with a login.
# The core does not change: it serves this computer only.

screen_conf() {
    local own=$ADDR:$SCREEN_PORT
    cat <<EOF
# Made by scripts/install.sh, stage 7.
daemon off;
pid /run/marscom-screen/nginx.pid;
error_log stderr warn;
events { worker_connections 64; }
http {
    access_log off;
    server_tokens off;
    client_body_temp_path /run/marscom-screen/body;
    proxy_temp_path /run/marscom-screen/proxy;
    fastcgi_temp_path /run/marscom-screen/fastcgi;
    uwsgi_temp_path /run/marscom-screen/uwsgi;
    scgi_temp_path /run/marscom-screen/scgi;
    # A page of another site gets nothing: only this screen's own Origin, or none.
    map \$http_origin \$screen_origin { default other; "" none; "http://$own" own; }
    limit_req_zone \$binary_remote_addr zone=tries:1m rate=2r/s;
    limit_conn_zone \$binary_remote_addr zone=conns:1m;
    server {
        listen $own default_server;
        if (\$http_host != "$own") { return 403; }
        if (\$screen_origin = other) { return 403; }
        if (\$request_method != GET) { return 405; }
        # Each request counts, so password guesses are slow. A wrong login also waits.
        limit_req zone=tries burst=20 nodelay;
        limit_req_status 429;
        limit_conn conns 16;
        limit_conn_status 429;
        auth_basic "mARScom station";
        auth_basic_user_file /run/marscom-screen/htpasswd;
        auth_delay 1s;
        client_max_body_size 1k;
        client_header_timeout 10s;
        client_body_timeout 10s;
        send_timeout 30s;
        keepalive_timeout 30s;
        proxy_connect_timeout 5s;
        location / {
            # The core knows its loopback names only.
            proxy_set_header Host 127.0.0.1:4101;
            proxy_set_header Authorization "";
            proxy_set_header Accept-Encoding "";
            proxy_set_header Origin "";
            proxy_pass http://127.0.0.1:4101;
            proxy_read_timeout 30s;
            proxy_max_temp_file_size 0;
            proxy_hide_header Cache-Control;
            add_header Cache-Control no-store always;
            # The web build names the loopback for its WebSocket (and in its content policy).
            sub_filter "ws://127.0.0.1:4101" "ws://$own";
            sub_filter_once off;
            sub_filter_types application/javascript text/javascript;
        }
        location = /ws {
            if (\$screen_origin != own) { return 403; }
            proxy_pass http://127.0.0.1:4101;
            proxy_http_version 1.1;
            proxy_set_header Host 127.0.0.1:4101;
            proxy_set_header Authorization "";
            proxy_set_header Origin http://127.0.0.1:4101;
            proxy_set_header Upgrade \$http_upgrade;
            proxy_set_header Connection upgrade;
            proxy_buffering off;
            proxy_read_timeout 10m;
            proxy_send_timeout 30s;
        }
    }
}
EOF
}
# Closed without the VPN: run only while the interface is a tunnel that has the address.
screen_run() {
    cat <<EOF
# Made by scripts/install.sh, stage 7.
index=\$(cat /sys/class/net/$VPN/ifindex 2>/dev/null)
there() {
    [ "\$(cat /sys/class/net/$VPN/type 2>/dev/null)" = 65534 ] &&
        [ "\$(cat /sys/class/net/$VPN/ifindex 2>/dev/null)" = "\$index" ] &&
        ip -4 -o addr show dev $VPN | grep -qF " inet $ADDR"
}
there || { echo "Closed: the VPN interface $VPN is not there with its address." >&2; exit 1; }
/usr/sbin/nginx -e stderr -p /run/marscom-screen/ -c $SCREEN_DIR/nginx.conf &
proxy=\$!
trap 'kill \$proxy; wait \$proxy; exit 0' TERM INT
while kill -0 \$proxy 2>/dev/null && there; do sleep 3; done
kill \$proxy 2>/dev/null
wait \$proxy
exit 1
EOF
}
# Linux accepts a packet for the VPN address on any interface. This rule drops the others.
screen_guard() {
    cat <<EOF
# Made by scripts/install.sh, stage 7.
table inet marscom_screen
delete table inet marscom_screen
table inet marscom_screen {
    chain input {
        type filter hook input priority filter; policy accept;
        tcp dport $SCREEN_PORT iifname != "lo" iifname != "$VPN" drop
    }
}
EOF
}
screen_unit() {
    cat <<EOF
# Made by scripts/install.sh, stage 7.
[Unit]
Description=mARScom station screen for the VPN
After=network.target nftables.service wg-quick@$VPN.service
PartOf=nftables.service
StartLimitIntervalSec=0

[Service]
ExecStart=/bin/sh $SCREEN_DIR/run
DynamicUser=yes
RuntimeDirectory=marscom-screen
# The guard comes first: without it the screen stays closed.
ExecStartPre=+/usr/sbin/nft -f $SCREEN_DIR/guard.nft
ExecStopPost=+-/usr/sbin/nft delete table inet marscom_screen
# Root keeps the password hash. The service gets a copy that only it can read.
ExecStartPre=+/usr/bin/install -m 400 $SCREEN_DIR/htpasswd /run/marscom-screen/htpasswd
ExecStartPre=+/bin/chown --reference=/run/marscom-screen /run/marscom-screen/htpasswd
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
CapabilityBoundingSet=
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
}
vpn_address() { ip -4 -o addr show dev "$1" scope global 2>/dev/null | awk '{sub("/.*", "", $4); print $4; exit}'; }
screen_password() {
    local again
    if [[ -n $PWFILE ]]; then
        [[ -r $PWFILE ]] || die "Cannot read the password file."
        IFS= read -r PASSWORD <"$PWFILE" || [[ -n $PASSWORD ]] || die "The password file is empty."
    elif [[ -s $SCREEN_DIR/htpasswd ]]; then
        return 0
    elif ((DRY)); then
        would "ask for the screen password, two times"
        return 0
    elif [[ -t 0 ]]; then
        read -rsp "Password for the screen (8 characters or more): " PASSWORD; echo
        read -rsp "The same password again: " again; echo
        [[ $PASSWORD == "$again" ]] || die "The two passwords are not the same."
    else
        die "Give --screen-password-file FILE. There is no default password."
    fi
    ((${#PASSWORD} >= 8)) || die "The password has less than 8 characters."
}
# All questions and refusals of stage 7 come before the other stages start.
screen_plan() {
    local answer found kept=0
    if [[ -z $SCREEN && -f $SCREEN_DIR/interface ]]; then SCREEN=remote kept=1; fi
    if [[ -z $SCREEN && -t 0 ]]; then
        printf '%s\n' "Station screen: how do you see it?" \
            "  1  in a browser on your other computers, over your VPN, with a login" \
            "  2  not now" "(A monitor at the station is not in this version.)"
        read -rp "Choose 1 or 2: " answer
        [[ $answer != 1 ]] || SCREEN=remote
    fi
    [[ $SCREEN != monitor ]] ||
        die "The monitor screen is not in this version. See docs/install-from-scratch.md, section 7."
    [[ $SCREEN == remote || $SCREEN == both ]] || return 0
    command -v ip >/dev/null || die "The ip command is not there (package iproute2)."
    [[ -n $VPN || ! -f $SCREEN_DIR/interface ]] || VPN=$(<"$SCREEN_DIR/interface")
    if [[ -z $VPN ]]; then
        found=$(ip -o link show type wireguard 2>/dev/null | awk -F': ' '{print $2}' | paste -sd ' ')
        [[ -n $found && $found != *' '* ]] ||
            die "Give --vpn NAME. The WireGuard interfaces here are: ${found:-none}"
        VPN=$found
    fi
    [[ $VPN =~ ^[A-Za-z0-9_.-]{1,15}$ ]] || die "That is not an interface name."
    ADDR=$(vpn_address "$VPN")
    if ((kept)) && [[ -z $ADDR ]]; then
        say "  The VPN interface $VPN is not there. The remote screen stays as it is, closed."
        SCREEN='' SCREEN_NOTE="kept, VPN not there"
        return 0
    fi
    [[ $(cat "/sys/class/net/$VPN/type" 2>/dev/null) == 65534 ]] ||
        die "$VPN is not a VPN tunnel interface. The screen is not given to a LAN."
    [[ -n $ADDR ]] || die "$VPN has no IPv4 address."
    python3 -I -c 'import ipaddress, sys; sys.exit(ipaddress.ip_address(sys.argv[1]).is_global)' "$ADDR" ||
        die "$VPN has a public address. The screen is not given to it."
    screen_password
}
password_current() {
    local stored salt
    [[ -s $SCREEN_DIR/htpasswd ]] || return 1
    [[ -n $PASSWORD ]] || return 0
    stored=$(sudo cat "$SCREEN_DIR/htpasswd") || return 1
    salt=${stored#*\$6\$}
    [[ $stored == "operator:$(printf '%s\n' "$PASSWORD" | openssl passwd -6 -salt "${salt%%\$*}" -stdin)" ]]
}
screen_answers() {
    systemctl is-active -q marscom-screen && python3 -I -c 'import sys, urllib.error, urllib.request
try:
    urllib.request.urlopen(sys.argv[1], timeout=5)
except urllib.error.HTTPError as e:
    sys.exit(e.code != 401)
sys.exit(1)' "http://$ADDR:$SCREEN_PORT/" 2>/dev/null
}
same() { diff -q <("$1") "$2" >/dev/null 2>&1; }  # same FUNCTION FILE
# ufw of Mint and Ubuntu, when it is active, drops the port. The stage adds one rule for the VPN
# interface and records it in $SCREEN_DIR/ufw-rule. It never enables ufw or changes another rule.
ufw_active() {
    local status
    [[ -x /usr/sbin/ufw ]] || return 1
    status=$(sudo env LC_ALL=C ufw status) || die "Cannot read the state of ufw."
    [[ $status == "Status: active"* ]]
}
ufw_rule() {  # ufw_rule INTERFACE: its rule for the screen port, anybody's, as "ufw show added" writes it
    local added
    [[ -x /usr/sbin/ufw ]] || return 0
    added=$(sudo env LC_ALL=C ufw show added) || die "Cannot read the rules of ufw."
    grep -E "^ufw [a-z]+( log(-all)?)? in on ${1//./\\.} to any port $SCREEN_PORT proto tcp( comment .*)?\$" <<<"$added" || true
}
ufw_recorded() { cat "$SCREEN_DIR/ufw-rule" 2>/dev/null; }
ufw_remove() {
    local old
    old=$(ufw_recorded) || return 0
    # Delete it only while it is still the rule as this stage wrote it.
    if [[ $(ufw_rule "$old") == "ufw allow in on $old to any port $SCREEN_PORT proto tcp comment '$UFW_COMMENT'" ]]; then
        must sudo ufw delete allow in on "$old" to any port "$SCREEN_PORT" proto tcp
    fi
    must sudo rm -f "$SCREEN_DIR/ufw-rule"
}
ufw_add() {
    local old
    old=$(ufw_recorded) && [[ $old != "$VPN" ]] && ufw_remove  # the VPN interface changed
    ufw_active || return 0
    [[ -z $(ufw_rule "$VPN") ]] || return 0  # a rule of the operator is not changed
    echo "$VPN" | put "$SCREEN_DIR/ufw-rule" 644
    must sudo ufw allow in on "$VPN" to any port "$SCREEN_PORT" proto tcp comment "$UFW_COMMENT"
}
ufw_ok() {
    local old
    old=$(ufw_recorded) && [[ $old != "$VPN" ]] && return 1
    ufw_active || return 0
    [[ -n $(ufw_rule "$VPN") ]]
}
# What the test from this computer cannot see.
firewall_note() {
    say "This script tests the screen from this computer only: it cannot see a firewall that blocks other computers."
    if systemctl is-active -q firewalld 2>/dev/null; then
        say "firewalld is active. This script does not change it: open TCP port $SCREEN_PORT on $VPN yourself."
    elif ufw_active && [[ $(ufw_rule "$VPN") != "ufw allow "* ]]; then
        say "A rule of ufw blocks TCP port $SCREEN_PORT on $VPN. This script does not change it: open the port yourself."
    fi
}
check_7() {
    if [[ $SCREEN == none ]]; then
        [[ ! -e $SCREEN_UNIT && ! -e $SCREEN_DIR ]]
        return
    fi
    [[ -x /usr/sbin/nginx && -x /usr/sbin/nft && $(cat "$SCREEN_DIR/interface" 2>/dev/null) == "$VPN" ]] &&
        same screen_conf "$SCREEN_DIR/nginx.conf" && same screen_run "$SCREEN_DIR/run" &&
        same screen_guard "$SCREEN_DIR/guard.nft" && same screen_unit "$SCREEN_UNIT" && password_current &&
        ufw_ok && systemctl is-enabled -q marscom-screen 2>/dev/null && screen_answers
}
put() {  # put FILE MODE: write standard input as root
    if ((DRY)); then cat >/dev/null; would "write $1"; return 0; fi
    log "write $1"
    sudo install -m "$2" /dev/stdin "$1" || die "Cannot write $1"
}
screen_remove() {
    if [[ -e $SCREEN_UNIT ]]; then
        must sudo systemctl disable --now marscom-screen
        must sudo rm -f "$SCREEN_UNIT"
        must sudo systemctl daemon-reload
    fi
    # Remove nginx only if this stage installed it and nobody has since taken it into use.
    if [[ -e $SCREEN_DIR/made-nginx && $(systemctl is-enabled nginx.service 2>/dev/null) == masked ]]; then
        must sudo env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 purge -y nginx nginx-common
        must sudo systemctl unmask nginx.service
    fi
    ufw_remove
    must sudo rm -rf "$SCREEN_DIR"
}
work_7() {
    local i hash missing=()
    if [[ $SCREEN == none ]]; then
        screen_remove
        return
    fi
    must sudo mkdir -p "$SCREEN_DIR"
    [[ -x /usr/sbin/nft ]] || missing+=(nftables)  # its own service stays off
    if [[ ! -x /usr/sbin/nginx ]]; then
        # The package starts a web site on every address. Its own service stays masked.
        echo "This stage installed nginx." | put "$SCREEN_DIR/made-nginx" 644
        must sudo systemctl mask nginx.service
        missing+=(nginx)
    fi
    if ((${#missing[@]})); then
        must sudo apt-get -o DPkg::Lock::Timeout=600 update
        must sudo env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y --no-install-recommends "${missing[@]}"
    fi
    echo "$VPN" | put "$SCREEN_DIR/interface" 644
    screen_conf | put "$SCREEN_DIR/nginx.conf" 644
    screen_run | put "$SCREEN_DIR/run" 644
    screen_guard | put "$SCREEN_DIR/guard.nft" 644
    screen_unit | put "$SCREEN_UNIT" 644
    if ! password_current; then
        if ((DRY)); then
            would "write $SCREEN_DIR/htpasswd (the hash of the password, for root only)"
        else
            # The password goes through a pipe only: not in an argument and not in the log.
            hash=$(printf '%s\n' "$PASSWORD" | openssl passwd -6 -stdin) || die "Cannot hash the password."
            printf 'operator:%s\n' "$hash" | put "$SCREEN_DIR/htpasswd" 600
        fi
    fi
    ufw_add
    must sudo systemctl daemon-reload
    must sudo systemctl enable marscom-screen
    must sudo systemctl restart marscom-screen
    ((DRY)) && return 0
    for ((i = 0; i < 30; i++)); do screen_answers && return 0; sleep 1; done
    say "  See: journalctl -u marscom-screen"
}

# ---- Stage 8, first part: the station controller with no radio ----

# True when gale-rx.conf says radio = none, read as gale-rx reads it (the last line wins).
no_radio_conf() {
    [[ $(awk '{ sub(/#.*/, ""); i = index($0, "="); if (!i) next
                k = tolower(substr($0, 1, i - 1)); v = substr($0, i + 1); gsub(/[ \t\r]/, "", k)
                gsub(/^[ \t]+|[ \t\r]+$/, "", v); if (k == "radio") last = v }
              END { print last }' "$RX_CONF" 2>/dev/null) == none ]]
}
# A radio table, or a controller setting that names a radio: radio_install.py's or the operator's.
radio_configured() { [[ -e $TABLES/radios.json ]] || { [[ -e $RX_CONF ]] && ! no_radio_conf; }; }
# The running controller's own answer: it has no radio.
controller_answers() {
    python3 -I -c 'import json, socket, sys
s = socket.socket(socket.AF_UNIX)
s.settimeout(5)
s.connect(sys.argv[1])
s.sendall(b"{\"cmd\":\"status\"}\n")
r = json.loads(s.makefile().readline())
sys.exit(not (r.get("ok") is True and r.get("no_radio") is True))' "$CTL" 2>/dev/null
}
radio_stamp() {
    { pin mARScom-modem; pin mARScom-link
      (cd "$STATION_SRC" && find tools plans scripts -type f ! -path '*/__pycache__/*' -print0 |
           LC_ALL=C sort -z | xargs -0 sha256sum); } 2>/dev/null | sha256sum | cut -d' ' -f1
}
rx_unit() {
    local user group uid
    user=$(id -un) group=$(id -gn) uid=$(id -u)
    printf '%s\n' "[Unit]" "Description=gale-rx: the station controller (scripts/install.sh; no radio connected)" \
        "After=local-fs.target" "StartLimitIntervalSec=600" "StartLimitBurst=5" "" \
        "[Service]" "User=$user" "Group=$group" "RuntimeDirectory=gale-rx" "RuntimeDirectoryMode=0700" \
        "Environment=GALE_RX_CONTROL_SOCKET=$CTL" "Environment=XDG_RUNTIME_DIR=/run/user/$uid" \
        "Environment=DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus" \
        "ExecStart=/usr/bin/python3 -I $TREE/tools/gale_rx.py run" \
        "Restart=on-failure" "RestartSec=30" "RestartPreventExitStatus=2" "TimeoutStopSec=20" "NoNewPrivileges=yes" \
        "" "[Install]" "WantedBy=multi-user.target"
}

check_8() {
    radio_configured && return 0
    no_radio_conf && [[ -f $TREE/tools/gale_rx.py && $(cat "$STATE/radio.stamp" 2>/dev/null) == "$(radio_stamp)" ]] &&
        [[ -f $TABLES/services/amateur.json && -f $TABLES/channels/amateur.json ]] &&
        diff -q <(rx_unit) "$RX_UNIT" >/dev/null 2>&1 &&
        systemctl is-enabled -q gale-rx 2>/dev/null && systemctl is-active -q gale-rx && controller_answers
}
build_tree() {
    local owner name target
    must rm -rf "$TREE"
    must mkdir -p "$TREE"
    must cp -r "$STATION_SRC/tools" "$STATION_SRC/plans" "$STATION_SRC/scripts" "$TREE/"
    if ((DRY)); then would "copy the modem and link files that the index's station-files.txt names into $TREE"; return 0; fi
    while read -r owner name target; do
        must mkdir -p "$TREE/$(dirname "$target")"
        must cp "$SRC/mARScom-$owner/$name" "$TREE/$target"
    done < <(awk '($1 == "modem" || $1 == "link") && $3 ~ /^(tools|plans|scripts)\//' "$SRC/mARScom/station-files.txt")
    [[ -f $TREE/tools/content_check.py && -f $TREE/tools/sis.py ]] || die "The controller's files are not complete."
}
work_8() {
    local i user group table new_tables=0
    user=$(id -un) group=$(id -gn)
    if ((!DRY)); then
        at_pin mARScom-modem && at_pin mARScom-link || die "The sources are not there. Run stage 3 first."
        grep -q '"radio": ""' "$STATION_SRC/tools/gale_rx.py" 2>/dev/null ||
            die "$STATION_SRC has no controller that runs with no radio. Run this script from a current mARScom-station checkout."
        [[ -e $STATE/owns-radio || ! -e $RX_UNIT ]] || die "A controller that this script did not install is here. It is not changed."
        [[ -x $BIN/appliance-core ]] || die "The message core is not installed. Run stage 4 first."
    fi
    record "$STATE/owns-radio" "The station controller on this computer was installed by scripts/install.sh."
    build_tree
    getent group gale-ptt >/dev/null || must sudo groupadd --system gale-ptt
    must sudo install -d -m 755 /var/lib/gale-rx
    must sudo install -d -m 700 -o "$user" -g "$group" /var/lib/gale-rx/outbox
    must install -d -m 700 "$GALE_DATA"
    for table in services/amateur.json channels/amateur.json; do
        [[ -e $TABLES/$table ]] && continue  # an operator's table is kept
        must sudo install -D -m 644 "$STATION_SRC/plans/$table" "$TABLES/$table"
        new_tables=1
    done
    if ! no_radio_conf; then
        record "$RX_CONF" "radio = none"
        must chmod 600 "$RX_CONF"
    fi
    if ((DRY)); then
        would "write $RX_UNIT"
    else
        rx_unit >"$STATE/gale-rx.service" || die "Cannot write $STATE/gale-rx.service"
    fi
    must sudo install -m 644 "$STATE/gale-rx.service" "$RX_UNIT"
    must sudo systemctl daemon-reload
    must sudo systemctl enable gale-rx
    must sudo systemctl restart gale-rx
    # The core reads the service tables at its start.
    ((new_tables)) && record "$STATE/restart-needed" "New service tables are installed."
    if [[ -e $STATE/restart-needed ]]; then
        quiet "$BIN/appliance-core" --check-services "$TABLES/services"
        must systemctl --user restart appliance-core
    fi
    ((DRY)) && return 0
    record "$STATE/radio.stamp" "$(radio_stamp)"
    for ((i = 0; i < 60; i++)); do
        controller_answers && answers && { rm -f "$STATE/restart-needed"; return 0; }
        sleep 1
    done
    say "  See: journalctl -u gale-rx"
}

# ---- Stage 10: lock check (reads only) ----

running_units() { awk '$3 == "active" || $3 == "activating" || $3 == "reloading" {print $1}'; }
# A process and every process it started.
family() {
    local c
    echo "$1"
    for c in $(cat /proc/"$1"/task/*/children 2>/dev/null); do family "$c"; done
}
# No serial port and no sound device is open in the controller or a process of it.
holds_no_device() {
    local main pid links
    main=$(systemctl show gale-rx -p MainPID --value)
    [[ $main =~ ^[1-9][0-9]*$ ]] || return 1
    for pid in $(family "$main"); do
        [[ -d /proc/$pid ]] || continue
        links=$(sudo find "/proc/$pid/fd" -type l -printf '%l\n') || { [[ ! -d /proc/$pid ]] && continue; return 1; }
        ! grep -qE '^/dev/(tty|serial|snd|scu17|rfcomm)' <<<"$links" || return 1
    done
}
# What the running gale-rx.service really is: this user's, set to radio = none, saying so itself,
# and holding no device.
no_radio_controller() {
    [[ $(systemctl show gale-rx -p User --value) == "$(id -un)" ]] && no_radio_conf && controller_answers && holds_no_device
}

check_10() {
    local active found m bad=0 units
    units=$(systemctl list-units --all --plain --no-legend "${KEYING_UNITS[@]}" 2>/dev/null | running_units)
    if grep -qx gale-rx.service <<<"$units" && no_radio_controller; then
        say "  gale-rx.service: the controller with no radio. It holds no serial port and no sound device."
        units=$(grep -vx gale-rx.service <<<"$units")
    fi
    active=$({ echo "$units"
               systemctl --user list-units --all --plain --no-legend "${KEYING_UNITS[@]}" 2>/dev/null | running_units; } |
             sed '/^$/d')
    if [[ -n $active ]]; then
        say "  A keying unit is active: ${active//$'\n'/ }" >&2
        bad=1
    fi
    if [[ -e $KEY_STATE ]]; then
        found=$(sudo ls -A "$KEY_STATE") || { say "  Cannot read $KEY_STATE." >&2; return 1; }
        for m in "${MARKERS[@]}"; do
            grep -qxF "$m" <<<"$found" && { say "  A transmit step marker is there: $KEY_STATE/$m" >&2; bad=1; }
        done
    fi
    return "$bad"
}

# ---- Run ----

stage() {
    local n=$1
    CURRENT=$n
    say "Stage $n: ${NAMES[n]}"
    if ((n == 0)); then
        check_0
        RESULT[0]="done"
    elif ((n == 7)) && [[ -z $SCREEN ]]; then
        RESULT[7]=$SCREEN_NOTE
    elif "check_$n"; then
        RESULT[n]="already there"
    elif ((DRY)); then
        "work_$n"
        RESULT[n]="would do"
    else
        "work_$n"
        "check_$n" || die "Stage $n (${NAMES[n]}) did not pass its check."
        RESULT[n]="done"
    fi
    [[ $n:$SCREEN != 7:both ]] || RESULT[7]+=", monitor not built"
    if ((n == 8)) && [[ ${RESULT[8]} != "would do" ]]; then
        if radio_configured; then
            RESULT[8]="a radio is configured: not changed"
        elif [[ ${RESULT[8]} == "already there" ]]; then
            RESULT[8]="controller runs, no radio connected (already there)"
        else
            RESULT[8]="controller runs, no radio connected"
        fi
    fi
    CURRENT=''
}

finish() {
    local rc=$? n call="manual"
    trap - EXIT
    [[ -z $CURRENT ]] || RESULT[CURRENT]=failed
    if [[ -z ${RESULT[10]-} ]]; then  # the lock check runs also when a stage stopped the run
        say "Stage 10: ${NAMES[10]}"
        if check_10; then RESULT[10]="done"; else RESULT[10]=failed; fi
    fi
    if [[ ${RESULT[10]} == failed ]]; then
        say "STOP: TRANSMIT IS NOT LOCKED. Look at this computer before a radio is connected." >&2
        rc=1
    fi
    say ""
    say "$( ((DRY)) && echo 'Dry run: nothing was changed.' || echo 'Result:')"
    for n in {0..10}; do
        say "$(printf '  %2d  %-22s %s' "$n" "${NAMES[n]}" "${RESULT[n]:-not run}")"
    done
    "$BIN/appliance-cli" api setup_status 2>/dev/null | grep -q '"setup_needed": *false' && call="already there"
    say "$(printf '      %-22s %s' "Station call" "$call")"
    say "$(printf '      %-22s %s' "Radio and receiver" manual)"
    say "$(printf '      %-22s %s' "Amateur own address" "manual (sends are refused without it)")"
    say "$(printf '      %-22s %s' "Channels and licence" manual)"
    [[ $call != manual ]] || say "Open $URL in a browser on this computer and give the station call in the form."
    if [[ -n $ADDR && ${RESULT[7]-} =~ ^(done|already) ]]; then
        say "On your other computers, over the VPN: open http://$ADDR:$SCREEN_PORT/ and log in as operator."
        firewall_note
    fi
    [[ -z $LOG ]] || say "The log is $LOG"
    exit "$rc"
}

if ((!DRY)); then
    mkdir -p "$STATE" || { echo "Cannot make $STATE" >&2; exit 1; }
    LOG=$STATE/run-$(date -u +%Y%m%dT%H%M%SZ)-$$.log
    : >"$LOG"
fi
trap finish EXIT
stage 0
if ((${ONLY:-0} == 7)) || { [[ -z $ONLY ]] && ((TO >= 7)); }; then screen_plan; fi
for n in {1..8}; do
    if [[ -n $ONLY ]]; then ((n == ONLY)) || continue; else ((n <= TO)) || continue; fi
    stage "$n"
done
