#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Put the station software on a fresh Linux Mint 22.3 station terminal, receive only, in
# the order docs/station-build-voror.md gives. Run it on saga, over ssh to the terminal.
#
#   scripts/station_build_voror.sh --host HOST [--compute-addr ADDR] [--plan PATH]
#                                  [--only STEP[,STEP...]] [--wwv-commit SHA]
#
# HOST is the ssh destination of the station user on the terminal (user@address, or an
# alias). That user is the station user. It needs sudo -n there.
#
# Steps, in order (--only runs the ones named):
#   preflight  always: x86_64, Linux Mint 22.3, not Alpha (hostname, 192.0.2.23 on wg0),
#              sudo -n, sdrplay.service not running
#   packages   apt: what Alpha's first boot installed (alpha-linux-install
#              overlay/usr/local/sbin/alpha-firstboot:180,204-209), plus libusb-1.0-0
#              for the SDRplay API, nfs-kernel-server and parted for the store
#   system     saga's two RSP2 kernel settings and its 66-sdrplay.rules, linger for the
#              station user, the station user in dialout
#   sdrplay    the SDRplay API 3.15.2 from saga's private copy, placed by hand as
#              alpha-linux-install scripts/alpha-radio-install.sh does; sdrplay.service
#              installed and left DISABLED and stopped
#   soapy      SoapySDRPlay3 0.5.3 at its tag, built there and installed in /usr/local, and
#              the private overload-logging copy in ~/soapysdrplay3/plugin-overloadlog
#   ale        scripts/deploy_alpha.sh --host HOST --no-test (this checkout's HEAD, built
#              there: ale-rx, ale-multi, ale-scan with the SDRplay API)
#   wwv        phoenix-wwv at --wwv-commit (default the commit Alpha runs), built in
#              ~/wwv-live/m<short sha>/build/wwv_live, ~/wwv-live/current linked to it
#   gps        tools/gps_pps.py to ~/gps-pps/gps_pps.py, then scripts/install_gps_unit.sh
#   link       the engine link's own ssh key (~/.ssh/ale_engine, made there, never copied),
#              Host ale-overflow in ~/.ssh/config (needs --compute-addr), compute's host key from
#              saga's known_hosts; prints the line compute's authorized_keys needs and checks
#              whether compute takes the key
#   scan       scripts/install_scan_unit.sh PLAN --host HOST (needs --plan, a path on HOST)
#   galeterm   prints the compute command that installs gale-term and the message core
#              (scripts/install_gale_term.sh runs on compute, not here)
#
# Idempotent: a file is replaced only when it differs, a package is installed only when
# missing, a build is skipped when its commit is already built.
#
# Receive only. It installs no gale-tx and no m110a_tx, writes no Hamlib or CAT setting,
# installs no gale-rx, creates no tx/DUMMY_LOAD_CONFIRMED, and never enables
# sdrplay.service. It erases nothing and runs no disk command: the store disk is
# scripts/store_first_run.sh's, run on the terminal by hand.
set -euo pipefail

usage() { sed -n '3,/^set -euo/{/^set -euo/d;s/^# \{0,1\}//;p}' "$0"; }

HOST= COMPUTE_ADDR= PLAN= ONLY=
WWV_COMMIT=bfcf6fa45d619f489c666346d20890b18f81ec87
while [ $# -gt 0 ]; do
  case $1 in
    --host) HOST=$2; shift 2 ;;
    --compute-addr) COMPUTE_ADDR=$2; shift 2 ;;
    --plan) PLAN=$2; shift 2 ;;
    --only) ONLY=$2; shift 2 ;;
    --wwv-commit) WWV_COMMIT=$2; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option $1 (see --help)" >&2; exit 2 ;;
  esac
done
[ -n "$HOST" ] || { echo "usage: station_build_voror.sh --host HOST [options] (see --help)" >&2; exit 2; }

REPO=$(cd "$(dirname "$0")/.." && pwd)
say() { echo "[station_build] $*"; }
die() { echo "[station_build] $*" >&2; exit 1; }
R() { ssh -o BatchMode=yes -o ConnectTimeout=15 "$HOST" "$@"; }
q() { printf '%q' "$1"; }
want() { [ -z "$ONLY" ] || case ",$ONLY," in *",$1,"*) return 0 ;; *) return 1 ;; esac; }

# Saga-side sources (alpha-linux-install scripts/alpha-radio-install.sh:35-46).
SAGA_DIR=${GALE_BUILD_SOURCES:-$HOME/example/sources}
RUN_FILE=$SAGA_DIR/api-installer/SDRplay_RSP_API-Linux-3.15.2.run
RUN_SHA=3a97ca764263bbe76fb0f2220e6408942357e8864c19e1408a6d6987af382fe3
LIB_SHA=f77317e56b0b068672d888cc547dff019b9bd3bcca5fb328ebf5da60def056fd
SVC_SHA=532fd2400db3ef22c88e32c1ad9e8538b00406d9455932464f76307d2e61bd1a
SOAPY_SRC=$SAGA_DIR/soapysdrplay3-src/SoapySDRPlay3
TAG=soapy-sdrplay3-0.5.3
TAG_COMMIT=6cc31316b730503cee3e30906ff1975175a16400
WWV_REPO=${WWV_REPO:-$HOME/phoenix-wwv}
STAGE=${CLAUDE_JOB_DIR:+$CLAUDE_JOB_DIR/tmp/station-build}
STAGE=${STAGE:-$REPO/.tmp/station-build}

# put_root SRC DST MODE: install a saga file on HOST as root, only when it differs.
put_root() {
  local src=$1 dst=$2 mode=$3 sum
  sum=$(sha256sum < "$src" | cut -d' ' -f1)
  if [ "$(R "sudo -n sha256sum $(q "$dst") 2>/dev/null | cut -d' ' -f1; sudo -n stat -c %a $(q "$dst") 2>/dev/null")" \
       = "$(printf '%s\n%s' "$sum" "${mode#0}")" ]; then
    say "unchanged $dst"; return 1
  fi
  R "mkdir -p ~/.cache/station-build && cat > ~/.cache/station-build/put.tmp" < "$src"
  R "sudo -n install -D -m $mode -o root -g root ~/.cache/station-build/put.tmp $(q "$dst") && rm -f ~/.cache/station-build/put.tmp"
  say "installed $dst ($mode)"
}

# ---- preflight -----------------------------------------------------------------------
read -r RUSER RUID RHOST ARCH < <(R 'printf "%s %s %s %s\n" "$(id -un)" "$(id -u)" "$(hostname)" "$(uname -m)"') \
  || die "cannot reach $HOST over ssh"
[ "$RUID" != 0 ] || die "$HOST logs in as root; log in as the station user"
[ "$ARCH" = x86_64 ] || die "$HOST is $ARCH, not x86_64"
[ "$RHOST" != alpha ] || die "$HOST is alpha: this script is for the new terminal"
R '. /etc/os-release; [ "$ID" = linuxmint ] && [ "$VERSION_ID" = 22.3 ]' \
  || die "$HOST is not Linux Mint 22.3"
if R 'ip -4 -br addr show wg0 2>/dev/null' | grep -q '10\.77\.77\.23/'; then
  die "$HOST carries 192.0.2.23 on wg0, Alpha's mesh address: it is running Alpha's identity"
fi
R 'sudo -n true' 2>/dev/null || die "sudo -n does not work for $RUSER on $HOST"
if [ "$(R 'systemctl is-active sdrplay.service 2>/dev/null || true')" = active ]; then
  die "sdrplay.service is active on $HOST: the radio may be in use; stop the scanner first"
fi
say "$HOST: $RHOST, station user $RUSER (uid $RUID), Linux Mint 22.3 x86_64"

# ---- packages ------------------------------------------------------------------------
if want packages; then
  PKGS=(openssh-server wireguard-tools ufw rsync smartmontools build-essential cmake git
        python3-numpy python3-scipy soapysdr-tools libsoapysdr-dev python3-soapysdr
        libusb-1.0-0 dnsmasq-base nfs-kernel-server parted)
  MISSING=$(R "for p in ${PKGS[*]}; do dpkg-query -W -f='\${Status}' \$p 2>/dev/null | grep -q 'install ok installed' || echo \$p; done")
  if [ -n "$MISSING" ]; then
    say "installing: $(echo $MISSING)"
    R "sudo -n env DEBIAN_FRONTEND=noninteractive apt-get update -q && \
       sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends \
         -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold $(echo $MISSING)"
  else
    say "packages: all there"
  fi
fi

# ---- system --------------------------------------------------------------------------
if want system; then
  if put_root /etc/sysctl.d/90-sdrplay-min-free.conf /etc/sysctl.d/90-sdrplay-min-free.conf 644; then
    R 'sudo -n sysctl -q --load=/etc/sysctl.d/90-sdrplay-min-free.conf'
  fi
  if put_root /etc/tmpfiles.d/usbfs-memory.conf /etc/tmpfiles.d/usbfs-memory.conf 644; then
    R 'sudo -n systemd-tmpfiles --create /etc/tmpfiles.d/usbfs-memory.conf'
  fi
  if put_root /etc/udev/rules.d/66-sdrplay.rules /etc/udev/rules.d/66-sdrplay.rules 644; then
    R 'sudo -n udevadm control --reload && sudo -n udevadm trigger --action=add --subsystem-match=usb --attr-match=idVendor=1df7'
  fi
  if R "test -e /var/lib/systemd/linger/$(q "$RUSER")"; then
    say "linger: on for $RUSER"
  else
    R "sudo -n loginctl enable-linger $(q "$RUSER")"; say "linger: turned on for $RUSER"
  fi
  if R 'id -nG | tr " " "\n" | grep -qx dialout'; then
    say "dialout: $RUSER is in it"
  else
    R "sudo -n usermod -aG dialout $(q "$RUSER")"
    say "dialout: $RUSER added. Reboot the terminal before the gps step: the user manager keeps its old groups"
  fi
fi

# ---- sdrplay -------------------------------------------------------------------------
if want sdrplay; then
  [ -f "$RUN_FILE" ] || die "no SDRplay installer at $RUN_FILE on saga"
  [ "$(sha256sum < "$RUN_FILE" | cut -d' ' -f1)" = "$RUN_SHA" ] || die "$RUN_FILE: sha256 is not the pinned one"
  R 'mkdir -p ~/src/radio-install'
  if [ "$(R 'sha256sum < ~/src/radio-install/SDRplay_RSP_API-Linux-3.15.2.run 2>/dev/null | cut -d" " -f1')" != "$RUN_SHA" ]; then
    R 'cat > ~/src/radio-install/SDRplay_RSP_API-Linux-3.15.2.run' < "$RUN_FILE"
    say "copied the SDRplay installer to $HOST:~/src/radio-install"
  fi
  R bash -s -- "$RUN_SHA" "$LIB_SHA" "$SVC_SHA" <<'REMOTE'
set -euo pipefail
RUN_SHA=$1 LIB_SHA=$2 SVC_SHA=$3
W=$HOME/src/radio-install
cd "$W"
[ "$(sha256sum < SDRplay_RSP_API-Linux-3.15.2.run | cut -d' ' -f1)" = "$RUN_SHA" ] || { echo "installer sha256" >&2; exit 1; }
# Extract only (no licence prompt, no install_lib.sh): radio-install.sh:119-124.
if [ "$(sha256sum < extracted/amd64/libsdrplay_api.so.3.15 2>/dev/null | cut -d' ' -f1)" != "$LIB_SHA" ]; then
  /bin/rm -rf extracted
  TMPDIR=$W/tmp; mkdir -p "$TMPDIR"; export TMPDIR
  sh ./SDRplay_RSP_API-Linux-3.15.2.run --noexec --target extracted >/dev/null
fi
[ "$(sha256sum < extracted/amd64/libsdrplay_api.so.3.15 | cut -d' ' -f1)" = "$LIB_SHA" ] || { echo "payload lib sha256" >&2; exit 1; }
[ "$(sha256sum < extracted/amd64/sdrplay_apiService | cut -d' ' -f1)" = "$SVC_SHA" ] || { echo "payload service sha256" >&2; exit 1; }
put() {
  if sudo -n test -f "$2" && sudo -n cmp -s "$1" "$2" && [ "$(sudo -n stat -c %a "$2")" = "$3" ]; then return 1; fi
  sudo -n install -D -m "$3" -o root -g root "$1" "$2"; echo "[station_build] installed $2 ($3)"
}
put extracted/amd64/libsdrplay_api.so.3.15 /usr/local/lib/libsdrplay_api.so.3.15 644 || true
sudo -n ln -sfn /usr/local/lib/libsdrplay_api.so.3.15 /usr/local/lib/libsdrplay_api.so.3
sudo -n ln -sfn /usr/local/lib/libsdrplay_api.so.3 /usr/local/lib/libsdrplay_api.so
sudo -n /sbin/ldconfig
/sbin/ldconfig -p | grep -q 'libsdrplay_api.so.3 ' || { echo "ldconfig does not list libsdrplay_api.so.3" >&2; exit 1; }
for h in extracted/inc/sdrplay_api*.h; do put "$h" "/usr/local/include/$(basename "$h")" 644 || true; done
sudo -n install -d -m 0755 -o root -g root /opt/sdrplay_api
put extracted/amd64/sdrplay_apiService /opt/sdrplay_api/sdrplay_apiService 755 || true
REMOTE
  if put_root /etc/systemd/system/sdrplay.service /etc/systemd/system/sdrplay.service 644; then
    R 'sudo -n systemctl daemon-reload'
  fi
  # Never enabled: the scanner's launcher starts it and stops it (ale_scan_alpha.sh:59-66).
  R 'sudo -n systemctl disable -q sdrplay.service 2>/dev/null || true'
  [ "$(R 'systemctl is-enabled sdrplay.service 2>/dev/null || true')" = disabled ] \
    || die "sdrplay.service is not disabled on $HOST"
  say "SDRplay API in place; sdrplay.service disabled, $(R 'systemctl is-active sdrplay.service || true')"
  R 'lsusb -d 1df7: || echo "no SDRplay device on USB yet"'
fi

# ---- soapy ---------------------------------------------------------------------------
if want soapy; then
  [ "$(git -C "$SOAPY_SRC" rev-parse "$TAG^{commit}")" = "$TAG_COMMIT" ] || die "$TAG in $SOAPY_SRC is not $TAG_COMMIT"
  [ "$(git -C "$SOAPY_SRC" diff --numstat "$TAG_COMMIT")" = "$(printf '2\t0\tStreaming.cpp')" ] \
    || die "the overload diff in $SOAPY_SRC is not the two-line Streaming.cpp change"
  if R "grep -qx $TAG_COMMIT ~/src/SoapySDRPlay3-$TAG/.station-build 2>/dev/null && \
        test -f /usr/local/lib/SoapySDR/modules0.8/libsdrPlaySupport.so && \
        test -f ~/soapysdrplay3/plugin-overloadlog/libsdrPlaySupport.so"; then
    say "SoapySDRPlay3 $TAG: already built and installed"
  else
    R 'mkdir -p ~/src/radio-install'
    git -C "$SOAPY_SRC" archive --format=tar.gz --prefix=SoapySDRPlay3/ "$TAG" \
      | R "cat > ~/src/radio-install/SoapySDRPlay3-$TAG.tar.gz"
    git -C "$SOAPY_SRC" diff "$TAG_COMMIT" | R 'cat > ~/src/radio-install/overloadlog.diff'
    R bash -s -- "$TAG" "$TAG_COMMIT" <<'REMOTE'
set -euo pipefail
TAG=$1 TAG_COMMIT=$2 W=$HOME/src/radio-install
S=$HOME/src/SoapySDRPlay3-$TAG
/bin/rm -rf "$S"; mkdir -p "$S"
tar -xzf "$W/SoapySDRPlay3-$TAG.tar.gz" -C "$S" --strip-components=1
nice -n 10 cmake -S "$S" -B "$S/build" -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/usr/local >"$S/cmake.out" 2>&1
nice -n 10 cmake --build "$S/build" -j"$(nproc)" >"$S/build.out" 2>&1
sudo -n cmake --install "$S/build" >/dev/null
O=$HOME/src/SoapySDRPlay3-$TAG-overloadlog
/bin/rm -rf "$O"; mkdir -p "$O"
tar -xzf "$W/SoapySDRPlay3-$TAG.tar.gz" -C "$O" --strip-components=1
patch -s -d "$O" -p1 --forward < "$W/overloadlog.diff"
nice -n 10 cmake -S "$O" -B "$O/build" -DCMAKE_BUILD_TYPE=Release >"$O/cmake.out" 2>&1
nice -n 10 cmake --build "$O/build" -j"$(nproc)" >"$O/build.out" 2>&1
install -D -m 0755 "$O/build/libsdrPlaySupport.so" "$HOME/soapysdrplay3/plugin-overloadlog/libsdrPlaySupport.so"
echo "$TAG_COMMIT" > "$S/.station-build"
SoapySDRUtil --info 2>&1 | grep -q 'modules0.8/libsdrPlaySupport.so' || { echo "SoapySDRUtil --info does not list the module" >&2; exit 1; }
echo "[station_build] SoapySDRPlay3 $TAG installed in /usr/local; overload plugin in ~/soapysdrplay3/plugin-overloadlog"
REMOTE
  fi
fi

# ---- ale -----------------------------------------------------------------------------
if want ale; then
  deploy=$(python3 -I "$REPO/tools/station_files.py" resolve scripts/deploy_alpha.sh)
  bash -c 'source "$1" "${@:2}"' "$REPO/scripts/deploy_alpha.sh" "$deploy" --host "$HOST" --no-test
  R 'cd ~/greybeard-ale && ldd build/ale-scan | grep -q "libsdrplay_api.so.3 => /"' \
    && say "ale-scan drives the RSP2 (linked to the SDRplay API)" \
    || say "warning: ale-scan is not linked to the SDRplay API (replay only); run the sdrplay step, then this one again"
fi

# ---- wwv -----------------------------------------------------------------------------
if want wwv; then
  FULL=$(git -C "$WWV_REPO" rev-parse --verify -q "$WWV_COMMIT^{commit}") || die "no commit $WWV_COMMIT in $WWV_REPO"
  D=wwv-live/m${FULL:0:7}
  if [ "$(R "cat ~/$D/SOURCE_COMMIT 2>/dev/null; test -x ~/$D/build/wwv_live && echo built")" = "$(printf '%s\nbuilt' "$FULL")" ]; then
    say "wwv_live at ${FULL:0:7}: already built in ~/$D"
  else
    R "test ! -e ~/$D/SOURCE_COMMIT || grep -qx $FULL ~/$D/SOURCE_COMMIT" || die "~/$D on $HOST holds another commit"
    R "mkdir -p ~/$D/src"
    git -C "$WWV_REPO" archive --format=tar "$FULL" | R "tar -x -C ~/$D/src"
    R "echo $FULL > ~/$D/SOURCE_COMMIT && cd ~/$D && /bin/rm -rf build && \
       nice -n 10 cmake -S src -B build -DCMAKE_BUILD_TYPE=Release > cmake-configure.out 2>&1 && \
       nice -n 10 cmake --build build -j\$(nproc) > cmake-build.out 2>&1 && test -x build/wwv_live"
    say "wwv_live built in $HOST:~/$D"
  fi
  R "ln -sfn m${FULL:0:7} ~/wwv-live/current"
  [ "${FULL:0:7}" = bfcf6fa ] || say "note: scripts/ale_scan_alpha.sh:34 looks for ~/wwv-live/mbfcf6fa; set WWV_LIVE in the scan unit for ~/$D"
fi

# ---- gps -----------------------------------------------------------------------------
if want gps; then
  R 'lsusb -d 2341:0069 >/dev/null' || say "warning: no UNO R4 Minima (2341:0069) on USB; the unit will restart until it is plugged in"
  mkdir -p "$STAGE"
  git -C "$REPO" show HEAD:tools/gps_pps.py > "$STAGE/gps_pps.py"
  if R 'cmp -s - ~/gps-pps/gps_pps.py' < "$STAGE/gps_pps.py"; then
    say "unchanged ~/gps-pps/gps_pps.py"
  else
    R 'mkdir -p ~/gps-pps && cat > ~/gps-pps/gps_pps.py.new && mv -f ~/gps-pps/gps_pps.py.new ~/gps-pps/gps_pps.py' < "$STAGE/gps_pps.py"
    say "installed ~/gps-pps/gps_pps.py from HEAD"
  fi
  "$REPO/scripts/install_gps_unit.sh" --host "$HOST"
fi

# ---- link ----------------------------------------------------------------------------
if want link; then
  [ -n "$COMPUTE_ADDR" ] || die "the link step needs --compute-addr (compute's address as the terminal reaches it)"
  R 'test -f ~/.ssh/ale_engine || { mkdir -p -m 700 ~/.ssh && ssh-keygen -q -t ed25519 -N "" -C "$(hostname) ale-scan forwarding only" -f ~/.ssh/ale_engine; echo "[station_build] made ~/.ssh/ale_engine"; }'
  if R 'grep -qE "^[[:space:]]*Host[[:space:]]+ale-overflow([[:space:]]|$)" ~/.ssh/config 2>/dev/null'; then
    say "~/.ssh/config already has Host ale-overflow; left as it is"
  else
    printf '\nHost ale-overflow\n    HostName %s\n    User operatorb\n    IdentityFile ~/.ssh/ale_engine\n    IdentitiesOnly yes\n' "$COMPUTE_ADDR" \
      | R 'touch ~/.ssh/config && chmod 600 ~/.ssh/config && cat >> ~/.ssh/config'
    say "added Host ale-overflow ($COMPUTE_ADDR) to ~/.ssh/config"
  fi
  if [ -z "$(R "ssh-keygen -F $(q "$COMPUTE_ADDR") 2>/dev/null | grep -v '^#' || true")" ]; then
    KH=$(ssh-keygen -F compute.internal | grep -v '^#' | awk -v a="$COMPUTE_ADDR" '{ $1 = a; print }')
    [ -n "$KH" ] || die "saga's known_hosts has no key for compute.internal"
    printf '%s\n' "$KH" | R 'cat >> ~/.ssh/known_hosts && chmod 600 ~/.ssh/known_hosts'
    say "compute's host key added to $HOST's known_hosts as $COMPUTE_ADDR (from saga's)"
  fi
  PUB=$(R 'cat ~/.ssh/ale_engine.pub')
  echo "[station_build] compute's ~operatorb/.ssh/authorized_keys needs this line for the engine link:"
  echo "restrict,port-forwarding,permitopen=\"127.0.0.1:7373\",command=\"/bin/false\" $PUB"
  RC=0
  R 'timeout 8 ssh -N -o BatchMode=yes -o ExitOnForwardFailure=yes -L 127.0.0.1:17373:127.0.0.1:7373 ale-overflow' 2>/dev/null || RC=$?
  if [ "$RC" = 124 ]; then
    say "compute takes the key: the forward held for 8 s"
  else
    say "compute does not take the key yet (ssh exit $RC): add the line above on compute, then run --only link again"
  fi
fi

# ---- scan ----------------------------------------------------------------------------
if want scan; then
  if [ -z "$PLAN" ]; then
    say "scan: skipped. It needs --plan PATH, a plan or net schedule on $HOST under ~/greybeard-ale/local/. Plans carry CUI frequencies and come out of band"
  else
    "$REPO/scripts/install_scan_unit.sh" "$PLAN" --host "$HOST"
  fi
fi

# ---- galeterm ------------------------------------------------------------------------
if want galeterm; then
  cat <<EOF
[station_build] the message core and the gale-web kiosk are installed from compute, not from here
(scripts/install_core.sh and scripts/install_gale_kiosk.sh; docs/gale-kiosk.md). gale-term is
frozen: scripts/install_gale_term.sh refuses a kiosk host. compute must reach $RUSER on the
terminal by ssh with sudo -n. The store must be ready first (stage 2): the core keeps its data
on /srv/greybeard-store. On compute, from a greybeard-ale checkout:

  scripts/install_core.sh <terminal> --core <core checkout> --core-ref <ref> \\
      --own-address <station ALE address>
  scripts/install_gale_kiosk.sh <terminal>
EOF
fi
say "done"
