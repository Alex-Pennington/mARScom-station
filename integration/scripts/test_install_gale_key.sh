#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# scripts/install_gale_key.sh against a fake root: a directory, never a host. Nothing is installed
# anywhere, no port is opened, and no systemctl, udevadm or groupadd of this machine is run.
#
#   scripts/test_install_gale_key.sh
#
# Three kinds of run:
#   - --no-systemctl: the installer's file work only;
#   - stand-ins: fake systemctl, udevadm, groupadd, getent, id and dpkg-query on PATH (GALE_KEY_FAKE_BIN), each
#     logging what it was asked. The installer refuses --root without --no-systemctl unless every
#     one resolves there;
#   - the host's own branch, with no --root: the same stand-ins and one for sudo, which logs what
#     it is asked and runs none of it. Every write of that branch goes through sudo, so the log is
#     what a station is asked, owners and modes included, and nothing here changes.
# Every value is fake: user gkuser, card FAKECARD, a made-up by-id name and serials (TEST0000, FAKE1234).
# Each run has its own directory, .tmp/install-gale-key-test/<UTC>/, left in place.
set -euo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
I=$REPO/scripts/install_gale_key.sh
RUN=$REPO/.tmp/install-gale-key-test/$(date -u +%Y%m%dT%H%M%SZ)-$$
F=$RUN/fakes
mkdir -p "$F"
export TMPDIR=$RUN/tmp
mkdir -p "$TMPDIR"
PASS=0 FAIL=0
ok() { PASS=$((PASS + 1)); echo "test_install_gale_key: ok    $*"; }
bad() { FAIL=$((FAIL + 1)); echo "test_install_gale_key: FAIL  $*"; }
check() { local what=$1; shift; if "$@"; then ok "$what"; else bad "$what"; fi; }
fails() { ! "$@"; }

CATP=/dev/serial/by-id/usb-Fake_Test_SCU-17_TEST0000-if00-port0
ARGS=(--ptt-line rts --audio-card FAKECARD --audio-group scu17-audio --scu17-serial TEST0000 --user gkuser)

for c in systemctl udevadm groupadd; do
  printf '#!/bin/bash\necho "%s $*" >> "$FAKE_LOG"\n' "$c" > "$F/$c"
done
cat > "$F/getent" <<'EOF'
#!/bin/bash
echo "getent $*" >> "$FAKE_LOG"
case "$1 ${2-}" in
  "passwd gkuser") echo "gkuser:x:1001:1001::$FAKE_HOME:/bin/bash" ;;
  "passwd ")  # every user, for the primary-group check
    echo "root:x:0:0::/root:/bin/bash"
    echo "gkuser:x:1001:1001::$FAKE_HOME:/bin/bash"
    [ -z "${FAKE_PRIMARY_USER:-}" ] || echo "$FAKE_PRIMARY_USER:x:1002:990::/home/$FAKE_PRIMARY_USER:/bin/bash" ;;
  "group gale-ptt") [ -n "${FAKE_GROUP_MEMBERS+x}" ] && echo "gale-ptt:x:990:${FAKE_GROUP_MEMBERS}" || exit 2 ;;
  "group audio"|"group gkaudio"|"group scu17-audio") [ "${FAKE_NO_GROUP:-}" = "$2" ] && exit 2 || echo "$2:x:29:" ;;
  *) exit 2 ;;
esac
EOF
cat > "$F/dpkg-query" <<'EOF'
#!/bin/bash
echo "dpkg-query $*" >> "$FAKE_LOG"
pkg=${@: -1}
case " ${FAKE_MISSING:-} " in *" $pkg "*) echo "unknown"; exit 1 ;; esac
printf 'install ok installed'
EOF
cat > "$F/id" <<'EOF'
#!/bin/bash
echo "id $*" >> "$FAKE_LOG"
echo "${FAKE_ID_GROUPS:-gkuser}"
EOF
chmod 755 "$F"/*

# udevadm verify on a copy with GROUP="dialout": gale-ptt exists only where the installer made it.
verify_rule() { sed 's/GROUP:="gale-ptt"/GROUP:="dialout"/' "$1" > "$RUN/verify.rules"; udevadm verify --no-style "$RUN/verify.rules" >/dev/null; }

newroot() { local r=$RUN/root-$1; mkdir -p "$r"; echo "$r"; }

# ---- 1. file work only --------------------------------------------------------------------------
R=$(newroot files)
out=$("$I" "${ARGS[@]}" --root "$R" --no-systemctl --home /home/gkuser 2>&1) || { bad "files run: $out"; }
check "gale_key.py installed, 755" test "$(stat -c %a "$R/usr/local/lib/greybeard-ale/gale_key.py")" = 755
check "gale_key.py is this checkout's" cmp -s "$REPO/tools/gale_key.py" "$R/usr/local/lib/greybeard-ale/gale_key.py"
check "gale-key linked" test "$(readlink "$R/usr/local/bin/gale-key")" = /usr/local/lib/greybeard-ale/gale_key.py
for m in cat_guard radio_mode gale_msg services; do
  check "$m.py installed beside gale_key.py, 644" test "$(stat -c %a "$R/usr/local/lib/greybeard-ale/$m.py")" = 644
  check "$m.py is this checkout's" cmp -s "$REPO/tools/$m.py" "$R/usr/local/lib/greybeard-ale/$m.py"
done
check "the installed copy imports and runs (--help)" python3 -I "$R/usr/local/lib/greybeard-ale/gale_key.py" --help
check "state dir 3770: setgid and sticky, so no gale-ptt writer renames root's markers" test "$(stat -c %a "$R/var/lib/gale-key")" = 3770
check "ModemManager rule installed" cmp -s "$REPO/tools/udev/99-greybeard-scu17.rules" "$R/etc/udev/rules.d/99-greybeard-scu17.rules"
P=$R/etc/udev/rules.d/99-greybeard-scu17-ports.rules
check "port rule: interface 01 is scu17-ptt, gale-ptt 0660" \
  grep -qxF 'ENV{ID_USB_INTERFACE_NUM}=="01", SYMLINK+="scu17-ptt", OWNER:="root", GROUP:="gale-ptt", MODE:="0660", TAG+="systemd"' "$P"
check "port rule: the service is wanted on add only" \
  grep -qxF 'ACTION=="add", ENV{ID_USB_INTERFACE_NUM}=="01", ENV{SYSTEMD_WANTS}+="gale-key.service"' "$P"
check "port rule: SYSTEMD_WANTS nowhere else" test "$(grep -v '^#' "$P" | grep -c SYSTEMD_WANTS)" = 1
# The node itself, not only the link: OWNER, GROUP and MODE sit in the same rule that matches the tty
# (an assignment there applies to the device node), final (:=) so a later rule cannot give it to dialout,
# and no rule names dialout for interface 01.
check "port rule: the PTT node's owner, group and mode are final" \
  test "$(grep -c 'ID_USB_INTERFACE_NUM}=="01".*OWNER:="root".*GROUP:="gale-ptt".*MODE:="0660"' "$P")" = 1
check "port rule: no other rule touches interface 01" test "$(grep -v '^#' "$P" | grep -c 'INTERFACE_NUM}=="01"')" = 2
check "port rule: only the node rule sets owner, group or mode" \
  test "$(grep -v '^#' "$P" | grep 'INTERFACE_NUM}=="01"' | grep -cE 'OWNER|GROUP|MODE')" = 1
check "port rule: dialout never named" fails grep -v '^#' "$P" -e dialout
check "port rule: interface 00 is scu17-cat, ACL for the station user" \
  grep -qxF 'ENV{ID_USB_INTERFACE_NUM}=="00", SYMLINK+="scu17-cat", RUN+="/usr/bin/setfacl -m u:gkuser:rw $devnode"' "$P"
check "port rule: vendor and product" grep -qxF 'ENV{ID_MODEL_ID}!="ea70", GOTO="greybeard_scu17_ports_end"' "$P"
check "port rule: the serial is always matched" \
  grep -qxF 'ENV{ID_SERIAL_SHORT}!="TEST0000", GOTO="greybeard_scu17_ports_end"' "$P"
check "port rule: no any-SCU-17 branch" fails grep -q 'any SCU-17 matches' "$P"
check "port rule: the serial match comes before the port rules" \
  test "$(grep -n 'ID_SERIAL_SHORT' "$P" | cut -d: -f1)" -lt "$(grep -n 'SYMLINK+="scu17-ptt"' "$P" | cut -d: -f1)"
check "port rule: no placeholder left" fails grep -q '@[A-Z_]*@' "$P"
check "port rule: no other user named" fails grep -Eq 'u:(rayven|mint):' "$P"
check "the older CAT rule is not installed" test ! -e "$R/etc/udev/rules.d/99-greybeard-scu17-cat.rules"
if command -v udevadm >/dev/null && udevadm verify --help >/dev/null 2>&1; then
  check "port rule: udevadm verify" verify_rule "$P"
  check "ModemManager rule: udevadm verify" udevadm verify --no-style "$R/etc/udev/rules.d/99-greybeard-scu17.rules"
fi
C=$R/etc/greybeard-ale/gale-key.conf
check "host file 644" test "$(stat -c %a "$C")" = 644
for kv in "ptt-line = rts" "cat-ptt = off" "cat-port = /dev/scu17-cat" "audio-card = FAKECARD" "ptt-port = /dev/scu17-ptt" \
          "station-dir = /home/gkuser/greybeard-ale" "socket = /run/gale-key/key.sock" "state-dir = /var/lib/gale-key" \
          "unkey-socket = /run/gale-key/unkey.sock" "rx-socket = /run/gale-rx/control.sock"; do
  check "host file: $kv" grep -qxF "$kv" "$C"
done
U=$R/etc/systemd/system/gale-key.service
for l in "User=gkuser" "RuntimeDirectory=gale-key" "RuntimeDirectoryMode=0700" \
         "SupplementaryGroups=gale-ptt dialout scu17-audio" "StartLimitIntervalSec=0" "RestartSec=2" \
         "RestartSteps=10" "RestartMaxDelaySec=60" \
         "ExecStart=/usr/bin/python3 -I /usr/local/lib/greybeard-ale/gale_key.py --serve --conf /etc/greybeard-ale/gale-key.conf" \
         "Restart=always" "KillMode=mixed" "WantedBy=multi-user.target"; do
  check "unit: $l" grep -qxF "$l" "$U"
done
A=$R/etc/systemd/system/gale-key-approver.service
for l in "User=root" "Group=gale-ptt" "RuntimeDirectory=gale-key-approver" "RuntimeDirectoryMode=0750" \
         "ExecStart=/usr/bin/python3 -I /usr/local/lib/greybeard-ale/gale_key.py --approver --conf /etc/greybeard-ale/gale-key.conf" \
         "After=local-fs.target gale-key.service" "ReadWritePaths=/var/lib/gale-key" "NoNewPrivileges=yes" \
         "WantedBy=multi-user.target"; do
  check "approver unit: $l" grep -qxF "$l" "$A"
done
# Start order (item 8): gale-key starts after gale-rx, so it finds the controller's control group at
# its own start.
unit_head() { sed -n '/^\[Service\]/q;p' "$U"; }
check "unit: After= names gale-rx.service" grep -Eq '^After=(.* )?gale-rx\.service( .*)?$' <(unit_head)
check "unit: After= keeps local-fs.target" grep -Eq '^After=(.* )?local-fs\.target( .*)?$' <(unit_head)
check "unit: no Wants, PartOf, Requires, BindsTo or Requisite naming gale-rx (nothing starts or stops it with gale-rx)" \
  fails grep -Eq '^(Wants|PartOf|Requires|BindsTo|Requisite|Upholds)=.*gale-rx' "$U"
check "unit: no Requires, BindsTo or Requisite at all (gale-key holds the PTT line low while gale-rx is down)" \
  fails grep -Eq '^(Requires|BindsTo|Requisite)=' "$U"
check "says it was not started" grep -q "Not started" <<<"$out"
check "says it was enabled, to start after gale-rx" grep -q "installed and enabled" <<<"$out"
check "a first install names no outbox change" fails grep -q "outbox CHANGES" <<<"$out"
check "no marker written" test -z "$(find "$R" -name 'DUMMY_LOAD_CONFIRMED' -o -name PTT_CONFIRMED -o -name ON_AIR_ENABLED)"
check "no channel plan in the host file: the channels are the controller's" fails grep -Eq '^[a-z]+-plan ' "$C"
# The outbox is the controller's spool (docs/station-controller.md, "The burst"): gale-rx writes each
# burst there and gale-key keys it from there. Both run as the station user, and no one else gets in.
check "host file: the outbox is the controller's spool" grep -qxF "outbox = /var/lib/gale-rx/outbox" "$C"
check "host file: one outbox line" test "$(grep -c '^outbox ' "$C")" = 1
check "the spool is made, 700" test "$(stat -c %a "$R/var/lib/gale-rx/outbox")" = 700
check "nothing under the station's home" test ! -e "$R/home"

# the host file the installer writes is one gale-key itself accepts
check "gale-key reads the host file" python3 -I -c "
import sys; sys.path.insert(0, '$REPO/tools'); import gale_key
hc = gale_key.HostConf('$C')
assert (hc.ptt_line, hc.cat_ptt, hc.ptt_port, hc.audio_card) == ('rts', False, '/dev/scu17-ptt', 'FAKECARD'), vars(hc)
assert (hc.state_dir, hc.unkey_socket) == ('/var/lib/gale-key', '/run/gale-key/unkey.sock'), vars(hc)
assert hc.outbox == '/var/lib/gale-rx/outbox', hc.outbox
assert hc.local_dir == '/home/gkuser/greybeard-ale/local', hc.local_dir
"
# gale-key takes a burst as an outbox burst only when it lies in the outbox the host file names.
check "gale-key takes the controller's burst as an outbox burst" python3 -I -c "
import sys, types; sys.path.insert(0, '$REPO/tools'); import gale_key
hc = gale_key.HostConf('$C')
svc = types.SimpleNamespace(hc=hc)
assert gale_key.Service.outbox_burst(svc, '/var/lib/gale-rx/outbox/sis-0000000000000000-K-0000.wav') == 'sis-0000000000000000-K-0000.wav'
assert gale_key.Service.outbox_burst(svc, '/home/gkuser/outbox/x.wav') is None
"

# ---- 2. a second install backs up what it replaces ----------------------------------------------
out=$("$I" --ptt-line dtr --cat-port "$CATP" --audio-card FAKECARD --audio-group scu17-audio --user gkuser \
  --scu17-serial FAKE1234 --channel-plan /home/gkuser/db/TEST.channels --outbox /home/gkuser/outbox \
  --hfn-plan /home/gkuser/greybeard-ale/plans/x/hfn --root "$R" --no-systemctl --home /home/gkuser 2>&1) \
  || bad "second run: $out"
check "second run: dtr" grep -qxF "ptt-line = dtr" "$C"
check "second run: the outbox's change is named, from and to" \
  grep -q "NOTE the outbox CHANGES: it was /var/lib/gale-rx/outbox and is now /home/gkuser/outbox" <<<"$out"
check "second run: cat-ptt stays off" grep -qxF "cat-ptt = off" "$C"
check "second run: by-id CAT port" grep -qxF "cat-port = $CATP" "$C"
check "second run: outbox = /home/gkuser/outbox" grep -qxF "outbox = /home/gkuser/outbox" "$C"
# --channel-plan and any other --*-plan are retired: taken, named in a NOTE, never written.
check "second run: no plan written" fails grep -Eq '^[a-z]+-plan ' "$C"
check "second run: the retired plan options are named" grep -q "NOTE --channel-plan --hfn-plan retired" <<<"$out"
check "second run: gale-key reads the plumbing" python3 -I -c "
import sys; sys.path.insert(0, '$REPO/tools'); import gale_key
hc = gale_key.HostConf('$C')
assert (getattr(hc, 'channel_plan', None), hc.outbox) == (None, '/home/gkuser/outbox'), vars(hc)
"
check "second run: --outbox names another outbox, and that one line only" test "$(grep -c '^outbox ' "$C")" = 1
check "second run: an outbox that is not the spool is not made" test ! -e "$R/home"
check "second run: the serial is matched" grep -qxF 'ENV{ID_SERIAL_SHORT}!="FAKE1234", GOTO="greybeard_scu17_ports_end"' "$P"
if command -v udevadm >/dev/null && udevadm verify --help >/dev/null 2>&1; then
  check "second run: udevadm verify" verify_rule "$P"
fi
mkdir -p "$R/etc/udev/rules.d"; : > "$R/etc/udev/rules.d/99-greybeard-scu17-cat.rules"
out=$("$I" "${ARGS[@]}" --root "$R" --no-systemctl --home /home/gkuser 2>&1) || bad "third run: $out"
check "an older CAT rule found is named, and left" grep -q "NOTE /etc/udev/rules.d/99-greybeard-scu17-cat.rules" <<<"$out"
# A rerun with no --outbox moves an existing station's outbox to the spool, at gale-key's next
# start: a core from before the controller's link then cannot send. It is said, not done silently.
check "a reinstall with no --outbox names the move to the spool" \
  grep -q "NOTE the outbox CHANGES: it was /home/gkuser/outbox and is now /var/lib/gale-rx/outbox" <<<"$out"
check "and says what stops, and how to keep the old one" grep -q -- "--outbox /home/gkuser/outbox" <<<"$out"
out=$("$I" "${ARGS[@]}" --root "$R" --no-systemctl --home /home/gkuser 2>&1) || bad "fourth run: $out"
check "the same outbox again: no change named" fails grep -q "outbox CHANGES" <<<"$out"
out=$("$I" "${ARGS[@]}" --outbox /home/gkuser/outbox --dry-run --root "$R" --no-systemctl --home /home/gkuser 2>&1) || bad "dry run over an install: $out"
check "a dry run names the change too" grep -q "NOTE the outbox CHANGES: it was /var/lib/gale-rx/outbox and is now /home/gkuser/outbox" <<<"$out"
check "and changes nothing" grep -qxF "outbox = /var/lib/gale-rx/outbox" "$C"
sed -i '/^outbox /d' "$C"
out=$("$I" "${ARGS[@]}" --dry-run --root "$R" --no-systemctl --home /home/gkuser 2>&1) || bad "dry run over a host file with no outbox: $out"
check "a host file that named no outbox: said so" grep -q "NOTE the outbox CHANGES: it was not set and is now /var/lib/gale-rx/outbox" <<<"$out"
check "second run: old host file backed up" test -n "$(grep -lxF 'ptt-line = rts' "$R"/var/backups/gale-key/*/gale-key.conf 2>/dev/null)"

# ---- 2b. --outbox is normalised before it is compared and written -----------------------------------
for ob in /var/lib/gale-rx/outbox/ /var/lib//gale-rx/./outbox /var/lib/gale-rx/spare/../outbox; do
  R=$(newroot "norm-$(tr -c 'a-z\n' _ <<<"$ob")")
  out=$("$I" "${ARGS[@]}" --outbox "$ob" --root "$R" --no-systemctl --home /home/gkuser 2>&1) || bad "--outbox $ob: $out"
  check "--outbox $ob: the host file names the spool itself" grep -qxF "outbox = /var/lib/gale-rx/outbox" "$R/etc/greybeard-ale/gale-key.conf"
  check "--outbox $ob: the spool is made, 700" test "$(stat -c %a "$R/var/lib/gale-rx/outbox" 2>/dev/null)" = 700
done
R=$(newroot norm-other)
out=$("$I" "${ARGS[@]}" --outbox /home/gkuser/outbox/ --root "$R" --no-systemctl --home /home/gkuser 2>&1) || bad "--outbox elsewhere: $out"
check "--outbox elsewhere, with a slash at its end: written without it" grep -qxF "outbox = /home/gkuser/outbox" "$R/etc/greybeard-ale/gale-key.conf"

# ---- 3. stand-ins: what it asks of the host ------------------------------------------------------
R=$(newroot fakes)
export FAKE_LOG=$RUN/fake.log FAKE_HOME=/home/gkuser GALE_KEY_FAKE_BIN=$F
: > "$FAKE_LOG"
out=$("$I" "${ARGS[@]}" --root "$R" 2>&1) || bad "stand-in run: $out"
check "groupadd --system gale-ptt" grep -qx "groupadd --system gale-ptt" "$FAKE_LOG"
check "udevadm control --reload" grep -qx "udevadm control --reload" "$FAKE_LOG"
check "never udevadm trigger" fails grep -q "udevadm trigger" "$FAKE_LOG"
check "daemon-reload, enable" grep -qx "systemctl enable gale-key.service" "$FAKE_LOG"
check "enable the approver" grep -qx "systemctl enable gale-key-approver.service" "$FAKE_LOG"
check "never starts or restarts the service" fails grep -Eq "systemctl (start|restart|reload|try-restart)" "$FAKE_LOG"
check "home from getent" grep -qxF "station-dir = /home/gkuser/greybeard-ale" "$R/etc/greybeard-ale/gale-key.conf"
check "stand-ins: the spool is made" test -d "$R/var/lib/gale-rx/outbox"
: > "$FAKE_LOG"
check "refuses a station user in gale-ptt" fails env FAKE_ID_GROUPS="gkuser gale-ptt" "$I" "${ARGS[@]}" --root "$(newroot inptt)"
check "refuses a gale-ptt group with members" fails env FAKE_GROUP_MEMBERS=someone "$I" "${ARGS[@]}" --root "$(newroot members)"
check "nothing installed when refused" test ! -e "$RUN/root-members/etc"
out=$(env FAKE_GROUP_MEMBERS= FAKE_PRIMARY_USER=pttuser "$I" "${ARGS[@]}" --root "$(newroot primary)" 2>&1) \
  && bad "a user whose primary group is gale-ptt accepted"
check "refuses a user whose primary group is gale-ptt" grep -q "primary group of: pttuser" <<<"$out"
check "nothing installed for the primary group" test ! -e "$RUN/root-primary/etc"
check "an existing gale-ptt with no members and no primary users is fine" \
  env FAKE_GROUP_MEMBERS= "$I" "${ARGS[@]}" --root "$(newroot emptyptt)"
mkdir -p "$RUN/notfake"
check "refuses stand-ins that do not resolve" fails env GALE_KEY_FAKE_BIN="$RUN/notfake" "$I" "${ARGS[@]}" --root "$(newroot nofake)"
out=$(env FAKE_MISSING="python3-serial" "$I" "${ARGS[@]}" --root "$(newroot nopyserial)" 2>&1) && bad "missing pyserial accepted"
check "refuses without python3-serial" grep -q "not installed: python3-serial" <<<"$out"
check "names the apt-get line as a root step" grep -qF "sudo apt-get install --no-upgrade python3-serial" <<<"$out"
check "never runs apt" fails grep -q "apt" "$FAKE_LOG"
check "nothing installed without pyserial" test ! -e "$RUN/root-nopyserial/etc"
out=$(env FAKE_MISSING="python3-numpy python3-scipy" "$I" "${ARGS[@]}" --root "$(newroot nonumpy)" 2>&1) && bad "missing numpy accepted"
check "names every missing package" grep -qF "install --no-upgrade python3-numpy python3-scipy" <<<"$out"
R2=$(newroot agroup)
"$I" "${ARGS[@]}" --audio-group gkaudio --root "$R2" >/dev/null 2>&1 || bad "--audio-group run"
check "--audio-group goes into the unit" grep -qxF "SupplementaryGroups=gale-ptt dialout gkaudio" "$R2/etc/systemd/system/gale-key.service"
check "refuses an audio group that does not exist" fails env FAKE_NO_GROUP=gkaudio "$I" "${ARGS[@]}" --audio-group gkaudio --root "$(newroot noagroup)"
check "refuses gale-ptt as the audio group" fails "$I" "${ARGS[@]}" --audio-group gale-ptt --root "$(newroot agptt)"
unset GALE_KEY_FAKE_BIN

# ---- 3b. the host's own branch (no --root): who owns what, from what sudo is asked ----------------
# The run a station gets, with every command it gives the host a stand-in: sudo logs what it is asked
# and runs none of it, so nothing on this machine changes. Every write of that branch goes through sudo.
printf '#!/bin/bash\necho "sudo $*" >> "$FAKE_LOG"\n' > "$F/sudo"
chmod 755 "$F/sudo"
if [ "$(PATH=$F:$PATH command -v sudo)" != "$F/sudo" ]; then
  bad "the stand-in sudo is not first on PATH: the host's branch is not run"
else
  : > "$FAKE_LOG"
  before=$(ls -d /var/lib/gale-rx /var/lib/gale-key /usr/local/lib/greybeard-ale /etc/greybeard-ale 2>/dev/null || true)
  out=$(PATH=$F:$PATH "$I" "${ARGS[@]}" 2>&1) || bad "host branch run: $out"
  asked() { grep -qxF "sudo -n $1" "$FAKE_LOG"; }
  check "host: the spool is the station user's, 0700" asked "install -d -o gkuser -g gkuser -m 0700 /var/lib/gale-rx/outbox"
  check "host: the spool's parent stays root's, 0755" asked "install -d -o root -g root -m 0755 /var/lib/gale-rx"
  check "host: the parent is made before the spool" test \
    "$(grep -nxF 'sudo -n install -d -o root -g root -m 0755 /var/lib/gale-rx' "$FAKE_LOG" | cut -d: -f1)" -lt \
    "$(grep -nxF 'sudo -n install -d -o gkuser -g gkuser -m 0700 /var/lib/gale-rx/outbox' "$FAKE_LOG" | cut -d: -f1)"
  check "host: the state dir is root:gale-ptt 3770" asked "install -d -o root -g gale-ptt -m 3770 /var/lib/gale-key"
  for dest in /usr/local/lib/greybeard-ale/gale_key.py /usr/local/lib/greybeard-ale/services.py \
              /etc/udev/rules.d/99-greybeard-scu17-ports.rules /etc/greybeard-ale/gale-key.conf \
              /etc/systemd/system/gale-key.service /etc/systemd/system/gale-key-approver.service; do
    check "host: $dest is installed by sudo" grep -qE "^sudo -n install -D -m [0-9]+ \S+ $dest\$" "$FAKE_LOG"
    check "host: $dest is root's" asked "chown root:root $dest"
  done
  check "host: every line asked of the host went through sudo -n" fails grep -vq '^sudo -n \|^getent \|^id \|^dpkg-query ' "$FAKE_LOG"
  check "host: never starts or restarts the service" fails grep -Eq "systemctl (start|restart|reload|try-restart)" "$FAKE_LOG"
  check "host: nothing on this machine changed" test "$(ls -d /var/lib/gale-rx /var/lib/gale-key /usr/local/lib/greybeard-ale /etc/greybeard-ale 2>/dev/null || true)" = "$before"
  : > "$FAKE_LOG"
  out=$(PATH=$F:$PATH "$I" "${ARGS[@]}" --outbox /home/gkuser/outbox 2>&1) || bad "host branch run, --outbox elsewhere: $out"
  check "host: an outbox that is not the spool is not made" fails grep -q "gale-rx" "$FAKE_LOG"
fi
rm -f "$F/sudo"

# ---- 4. refusals before anything is changed ------------------------------------------------------
R=$(newroot refuse)
T=(--root "$R" --no-systemctl --home /home/gkuser)
check "no --ptt-line" fails "$I" --cat-port "$CATP" --audio-card FAKECARD --audio-group scu17-audio --scu17-serial TEST0000 --user gkuser "${T[@]}"
out=$("$I" --ptt-line rts --audio-card FAKECARD --scu17-serial TEST0000 --user gkuser "${T[@]}" 2>&1) && bad "no --audio-group accepted"
check "no --audio-group: refused, there is no default" grep -q "audio-group is required" <<<"$out"
check "--outbox with a space" fails "$I" "${ARGS[@]}" --outbox '/home/a b' "${T[@]}"
check "--ptt-line cts" fails "$I" --ptt-line cts --cat-port "$CATP" --audio-card FAKECARD --audio-group scu17-audio --scu17-serial TEST0000 --user gkuser "${T[@]}"
check "--cat-ptt is gone: refused" fails "$I" "${ARGS[@]}" --cat-ptt off "${T[@]}"
check "--help names no CAT PTT" fails grep -qiE "cat[- ]ptt" <("$I" --help)
check "--cat-port of interface 01" fails "$I" --ptt-line rts --cat-port /dev/serial/by-id/usb-Fake-if01-port0 --audio-card FAKECARD --audio-group scu17-audio --scu17-serial TEST0000 --user gkuser "${T[@]}"
check "--cat-port the PTT port" fails "$I" --ptt-line rts --cat-port /dev/scu17-ptt --audio-card FAKECARD --audio-group scu17-audio --scu17-serial TEST0000 --user gkuser "${T[@]}"
check "--user with a space" fails "$I" --ptt-line rts --audio-card FAKECARD --audio-group scu17-audio --scu17-serial TEST0000 --user 'a b' "${T[@]}"
check "--cat-port a bare tty" fails "$I" --ptt-line rts --cat-port /dev/ttyUSB57 --audio-card FAKECARD --audio-group scu17-audio --scu17-serial TEST0000 --user gkuser "${T[@]}"
check "--audio-card an index" fails "$I" --ptt-line rts --cat-port "$CATP" --audio-card 1 --audio-group scu17-audio --scu17-serial TEST0000 --user gkuser "${T[@]}"
check "--user root" fails "$I" --ptt-line rts --cat-port "$CATP" --audio-card FAKECARD --audio-group scu17-audio --scu17-serial TEST0000 --user root "${T[@]}"
check "--scu17-serial with a quote" fails "$I" "${ARGS[@]}" --scu17-serial 'a"b' "${T[@]}"
out=$("$I" --ptt-line rts --audio-card FAKECARD --audio-group scu17-audio --user gkuser "${T[@]}" 2>&1) \
  && bad "no --scu17-serial accepted"
check "no --scu17-serial: refused, any CP2105 would match" grep -q "scu17-serial is required" <<<"$out"
check "--no-systemctl without --root" fails "$I" "${ARGS[@]}" --no-systemctl --home /home/gkuser
check "--root /" fails "$I" "${ARGS[@]}" --root / --no-systemctl --home /home/gkuser
check "refusals changed nothing" test -z "$(ls -A "$R")"

# ---- 5. --dry-run changes nothing ------------------------------------------------------------------
R=$(newroot dry)
out=$("$I" "${ARGS[@]}" --dry-run --root "$R" --no-systemctl --home /home/gkuser 2>&1) || bad "dry run: $out"
check "dry run changes nothing" test -z "$(ls -A "$R")"
check "dry run says so" grep -q "nothing changed" <<<"$out"
check "dry run names the spool" grep -q "/var/lib/gale-rx/outbox" <<<"$out"
# A retired --*-plan, even a relative path, is not checked: it is ignored and named.
out=$("$I" "${ARGS[@]}" --channel-plan db/TEST.channels --dry-run --root "$(newroot plan)" --no-systemctl \
  --home /home/gkuser 2>&1) || bad "retired --channel-plan refused: $out"
check "--channel-plan, retired: named, not checked" grep -q "NOTE --channel-plan retired" <<<"$out"

echo "test_install_gale_key: $PASS passed, $FAIL failed ($RUN)"
[ "$FAIL" -eq 0 ]
