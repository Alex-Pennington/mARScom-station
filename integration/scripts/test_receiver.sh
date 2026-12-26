#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Stage 9 of scripts/install.sh on the computer that test_install.sh has installed, with no receiver
# and no GPS board: the records folder, the health warning, the time source, the GPS reader against
# a simulated board, the record of the install, and a records disk that was there before.
#   test_receiver.sh INSTALL_SCRIPT WORK_DIR     (run by test_install.sh; disposable computers only)
set -euo pipefail
[[ ${MARSCOM_DISPOSABLE-} == 1 ]] || { echo "Set MARSCOM_DISPOSABLE=1 on a disposable computer only." >&2; exit 2; }
install=$1 work=$2
here=$(cd "$(dirname "$0")/../.." && pwd)
store=/srv/greybeard-store
tree=$HOME/.local/share/marscom-install/station
health=$HOME/.local/share/greybeard-ale/health
conf=$HOME/.config/phoenix-nest-mars/appliance.conf
pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }
# gale-rx's own answer about the store, with the settings of the installed controller.
probe() {
    python3 -I "$tree/tools/gale_rx.py" --private "$HOME/.local/share/greybeard-ale/private/rx-sched" store-probe
}

echo "== r1. the records folder on the internal disk"
findmnt "$store"
findmnt -n -o OPTIONS "$store" | grep -q noexec || fail "not noexec"
reply=$(probe)
echo "$reply"
grep -q '"ok": true' <<<"$reply" || fail "gale-rx does not take the store"
echo marked >"$store/greybeard-ale/$(hostname -s)/marked"
[[ $(sudo cat "/var/lib/greybeard-store/greybeard-ale/$(hostname -s)/marked") == marked ]] || fail "not the folder on disk"
# Why the mount is a bindfs mount: gale-rx refuses a plain bind mount of the same disk.
sudo mkdir -p /var/lib/bind-from /srv/bind-to
sudo mount --bind /var/lib/bind-from /srv/bind-to
python3 -I -c 'import os, sys; sys.exit(os.path.ismount("/srv/bind-to"))' || fail "a plain bind mount is a mount point here"
sudo umount /srv/bind-to
sudo rmdir /var/lib/bind-from /srv/bind-to
pass "gale-rx takes the folder"

echo "== r2. the health warning, and no recording is deleted"
systemctl --user is-enabled marscom-health.timer
systemctl --user start marscom-health.service
grep -q '"state"' "$health/health.json" || fail "no health file"
grep -q "^health-file = $health/health.json" "$conf" || fail "the core is not told where the health is"
rc=0
python3 -I "$tree/tools/station_health.py" --dir "$tree" --out "$health" --store "$store" --no-scanner --warn-gb 1000000 || rc=$?
[[ $rc == 3 ]] || fail "no warning (exit $rc)"
grep -q 'records store: .* GB free' "$health/health.json" || fail "no message about the store"
[[ $(cat "$store/greybeard-ale/$(hostname -s)/marked") == marked ]] || fail "a record changed"
reply=$("$HOME/.local/bin/appliance-cli" api station_health)
grep -o 'records store: [^"]*' <<<"$reply" || fail "the core does not show the warning: $reply"
systemctl --user start marscom-health.service
pass "health"

echo "== r3. time"
# Python is there by now: a computer without it takes --station-files from its second run.
"$install" --stage 9 --station-files "$TIME_VALUES"
systemctl is-active chrony || fail "chrony is not active"
systemctl is-enabled chrony
cmp "$TIME_VALUES/chrony/timesync.conf" /etc/chrony/conf.d/greybeard-timesync.conf || fail "the server file"
sudo grep -rhvE '^[[:space:]]*(#|$)' /etc/chrony/chrony.conf /etc/chrony/sources.d /etc/chrony/conf.d 2>/dev/null || true
if [[ ${HAD_CHRONY-} == installed ]]; then
    echo "chrony was here before the install: its own sources stay"
else
    grep -rqhE '^pool ' /etc/chrony || fail "no pool to fall back on"
fi
chronyc -n sources | grep -q '192.0.2.10' || fail "chrony does not use the server"
[[ $(dpkg-query -W -f='${db:Status-Status}' systemd-timesyncd 2>/dev/null) != installed ]] || fail "timesyncd is there"
mkdir -p "$work/bad-time/chrony"
echo 'allow all' >"$work/bad-time/chrony/timesync.conf"
if "$install" --stage 9 --station-files "$work/bad-time"; then fail "a time file with another directive was accepted"; fi
cmp "$TIME_VALUES/chrony/timesync.conf" /etc/chrony/conf.d/greybeard-timesync.conf || fail "the server file changed"
pass "time"

echo "== r4. the record of the install"
"$install" --verify || fail "verify after the install"
if grep -E '192\.0\.2\.10|TEST-A' "$HOME/.local/state/marscom-install/installed.record"; then fail "the record holds a value"; fi
echo '# changed' >>"$tree/tools/scan_set.py"
if "$install" --verify >"$work/verify.txt"; then fail "verify did not see a change"; fi
grep 'scan_set.py' "$work/verify.txt" || fail "verify did not name the file"
"$install" --stage 9 >/dev/null
if "$install" --verify >/dev/null; then fail "a run with no work took the change into the record"; fi
sed -i '$d' "$tree/tools/scan_set.py"
"$install" --verify || fail "verify after the change was taken back"
pass "record and verify"

echo "== r5. the GPS reader with a simulated board (no firmware upload)"
[[ $(systemctl --user is-enabled gps-pps || true) == disabled ]] || fail "the reader is on with no board"
python3 -I "$here/tests/sim_gps_pps_device.py" >"$work/pty" &
sim=$!
for _ in {1..50}; do [[ -s $work/pty ]] && break; sleep 0.2; done
MARSCOM_GPS_PORT=$(head -n 1 "$work/pty") "$install" --stage 9 | tee "$work/gps.txt"
grep -q 'GPS reader on' "$work/gps.txt" || fail "the reader is not on"
for _ in {1..60}; do
    grep -q '"source": *"pps"' "$HOME/.local/share/greybeard-ale/gps/status.json" 2>/dev/null && break
    sleep 1
done
grep -q '"source": *"pps"' "$HOME/.local/share/greybeard-ale/gps/status.json" || fail "the reader reads nothing"
systemctl --user disable --now gps-pps
kill "$sim"
pass "GPS reader"

echo "== r6. a records disk that was there before is used and left as it is"
sudo systemctl disable --now 'srv-greybeard\x2dstore.mount'
sudo rm '/etc/systemd/system/srv-greybeard\x2dstore.mount'
sudo systemctl daemon-reload
sudo mount -t tmpfs -o size=64m,mode=755 tmpfs "$store"
sudo mkdir -p -m 700 "$store/greybeard-ale/other-station"
sudo sh -c "echo record >$store/greybeard-ale/other-station/capture.flac; chown -R 4321:4321 $store/greybeard-ale"
contents() { sudo find "$store" -path "$store/greybeard-ale/$(hostname -s)" -prune -o -printf '%P %u %g %m %s %T@ ' \
    -type f -exec sha256sum {} \; -o -printf '\n' | grep -v '^greybeard-ale ' | LC_ALL=C sort; }
contents >"$work/disk.before"
"$install" --stage 9 | tee "$work/disk.txt"
contents >"$work/disk.after"
diff "$work/disk.before" "$work/disk.after" || fail "the records disk changed"
[[ $(findmnt -n -o FSTYPE "$store") == tmpfs ]] || fail "something was mounted over the disk"
[[ ! -e '/etc/systemd/system/srv-greybeard\x2dstore.mount' ]] || fail "a mount unit was written"
[[ -w $store/greybeard-ale/$(hostname -s) ]] || fail "no folder for this station"
grep -q 'mounted without noexec' "$work/disk.txt" || fail "no word about noexec"
# A disk that is set up but not there is not covered by a folder.
sudo umount "$store"
echo "UUID=00000000-0000-0000-0000-000000000000 $store ext4 noexec,nofail 0 0" | sudo tee -a /etc/fstab >/dev/null
"$install" --stage 9 | tee "$work/absent.txt"
grep -q 'set up for .* but is not mounted' "$work/absent.txt" || fail "no word about the missing disk"
[[ -z $(ls -A "$store") ]] || fail "the empty mount point was written"
! mountpoint -q "$store" || fail "a folder was mounted over the place of the disk"
sudo sed -i '/^UUID=00000000-/d' /etc/fstab
sudo systemctl daemon-reload
pass "records disk"

echo "== r7. the SDRplay receiver with a stand-in driver and no receiver plugged in"
# The whole checkout: the receiver is built from its sources. Invented values only.
full=$here/scripts/install.sh
recv=$HOME/greybeard-ale
mkdir -p "$work/stand-in" "$work/sdr-values" "$work/usb/1-1"
echo 'int sdrplay_api_stand_in;' >"$work/stand-in/lib.c"
cat >"$work/stand-in/driver.run" <<'RUN'
#!/bin/sh
# A stand-in for the vendor's installer: only its --noexec --target DIR.
[ "$1" = --noexec ] && [ "$2" = --target ] || exit 1
mkdir -p "$3/amd64" "$3/inc"
cc -shared -fPIC -o "$3/amd64/libsdrplay_api.so.3.15" "$(dirname "$0")/lib.c"
printf '#!/bin/sh\nexec sleep infinity\n' >"$3/amd64/sdrplay_apiService"
RUN
echo '{"radios": [{"driver": "ale-scan", "receive": true, "transmit": false, "sdrInput": "C"}]}' >"$work/sdr-values/radios.json"
export MARSCOM_RECEIVER_CMAKE=-DGALE_SDRPLAY=OFF
MARSCOM_SDRPLAY_SHA=$(sha256sum <"$work/stand-in/driver.run" | cut -d' ' -f1)
sha=$MARSCOM_SDRPLAY_SHA
unset MARSCOM_SDRPLAY_SHA
"$full" --stage 9 | tee "$work/nosdr.txt"
grep -q 'SDR receiver: not installed' "$work/nosdr.txt" || fail "no manual line"
[[ ! -e $recv/build ]] || fail "a receiver was installed with no option"
if "$full" --stage 9 --sdrplay-run "$work/stand-in/driver.run" --accept-sdrplay-licence; then fail "a wrong file was taken"; fi
export MARSCOM_SDRPLAY_SHA=$sha
if "$full" --stage 9 --sdrplay-run "$work/stand-in/driver.run"; then fail "installed without the acceptance"; fi
[[ ! -e /usr/local/lib/libsdrplay_api.so ]] || fail "a refused run installed the driver"
"$full" --stage 9 --station-files "$work/sdr-values" --sdrplay-run "$work/stand-in/driver.run" --accept-sdrplay-licence
systemctl is-enabled -q sdrplay.service && systemctl is-active -q sdrplay.service || fail "sdrplay.service"
systemctl --user is-active -q ale-engine || fail "the engine is not running"
systemctl --user is-active -q ale-scan || fail "the scanner unit is not running"
journalctl --user -u ale-scan --no-pager | grep -q 'waiting for one' || fail "the scanner does not wait for a receiver"
! journalctl --user -u ale-engine --no-pager | grep -q 'no modem programs' || fail "the engine finds no modem programs"
grep -q 'GREYBEARD_RADIO_TABLE=' "$HOME/.config/systemd/user/ale-scan.service" || fail "the input is not set"
[[ $(python3 -I "$tree/tools/sdr_input.py" --table "$recv/local/sdr-table.json") == C ]] || fail "not input C"
! grep -q -- --no-scanner "$HOME/.config/systemd/user/marscom-health.service" || fail "health has no scanner"
pass "installed, waiting"

echo "== r7a. the LQA database writer, the catch-up and the scanner's lag file"
systemctl --user is-enabled -q ale-lqa ale-catchup.timer || fail "ale-lqa or the catch-up timer is not enabled"
sleep 5
systemctl --user is-active -q ale-lqa || { journalctl --user -u ale-lqa --no-pager | tail -n 20; fail "ale-lqa does not run"; }
[[ -f $store/greybeard-ale/$(hostname -s)/amateur/lqa/lqa.sqlite ]] || fail "no LQA database where the core reads it"
grep -qxF "terminal-dir = $store/greybeard-ale/$(hostname -s)" "$conf" || fail "the core is not told where the records are"
grep -q 'GALE_SCAN_LAG_FILE=%t/ale-scan.lag.json' "$HOME/.config/systemd/user/ale-scan.service" || fail "no lag file"
# A word log that went to the fallback while the store was down is moved by the catch-up.
mkdir -p "$recv/local/amateur/fallback/words"
echo '{"unix": 1800000000, "text": "stand-in"}' >"$recv/local/amateur/fallback/words/words-20260101.jsonl"
systemctl --user start ale-catchup.service || { journalctl --user -u ale-catchup --no-pager; fail "the catch-up"; }
grep -q stand-in "$store/greybeard-ale/$(hostname -s)/amateur/words/words-20260101.jsonl" || fail "the words were not moved"
pass "records"

echo "== r7b. MELPe voice from the operator's own source (a stand-in library)"
rxlib=$HOME/.local/lib/greybeard-ale/rx-sched
grep -q 'MELPe voice profiles are absent' "$work/nosdr.txt" || fail "the absent voice profiles were not said"
if "$full" --stage 9 --melpe-source "$work/no-such"; then fail "a folder with no source was accepted"; fi
mkdir -p "$work/melpe"
printf '%s\n' 'cmake_minimum_required(VERSION 3.16)' 'project(standin C)' 'add_library(gale_melpe_stream SHARED s.c)' \
    >"$work/melpe/CMakeLists.txt"
echo 'int melpe_stand_in;' >"$work/melpe/s.c"
"$full" --stage 9 --melpe-source "$work/melpe"
for f in "$rxlib/libgale_melpe_stream.so" "$tree/tools/libgale_melpe_stream.so"; do
    [[ -x $f ]] || fail "not installed: ${f##*/}"
done
[[ $(ls -A "$work/melpe" | paste -sd ' ') == 'CMakeLists.txt s.c' ]] || fail "the build wrote into the source"
mark=$(stat -c %Y "$rxlib/libgale_melpe_stream.so")
"$full" --stage 9 | tee "$work/melpe-again.txt"
[[ $(stat -c %Y "$rxlib/libgale_melpe_stream.so") == "$mark" ]] || fail "built again with no option"
! grep -q 'MELPe voice profiles are absent' "$work/melpe-again.txt" || fail "called absent"
rm "$rxlib/libgale_melpe_stream.so" "$tree/tools/libgale_melpe_stream.so" "$HOME/.local/state/marscom-install/melpe.stamp"
pass "MELPe"

echo "== r8. a second run changes nothing, and a rebuild keeps recordings and the operator's value"
pid=$(systemctl --user show ale-scan -p MainPID --value)
stamp=$(stat -c %Y "$recv/build/ale-scan")
"$full" --stage 9
[[ $(systemctl --user show ale-scan -p MainPID --value) == "$pid" ]] || fail "the scanner was restarted"
[[ $(stat -c %Y "$recv/build/ale-scan") == "$stamp" ]] || fail "built again"
mkdir -p "$recv/local/amateur/fallback/captures"
echo recording >"$recv/local/amateur/fallback/captures/kept.wav"
echo recording >"$store/greybeard-ale/$(hostname -s)/kept.wav"
echo '{"radios": [{"driver": "ale-scan", "receive": true, "transmit": false, "sdrInput": "H"}]}' >"$recv/local/sdr-table.json"
rm "$HOME/.local/state/marscom-install/receiver.stamp"
"$full" --stage 9 --station-files "$work/sdr-values"
[[ $(cat "$store/greybeard-ale/$(hostname -s)/kept.wav") == recording ]] || fail "a record changed"
[[ -n $(find "$recv/local" "$store" -name kept.wav -path '*captures*') ]] || fail "the fallback recording is gone"
grep -q '"H"' "$recv/local/sdr-table.json" || fail "the operator's input was replaced"
pass "kept"

echo "== r9. a receiver plugged in is taken up, and a stopped recorder is reported"
systemctl --user set-environment MARSCOM_SYSFS_USB="$work/usb"
systemctl --user restart ale-scan
echo 1df7 >"$work/usb/1-1/idVendor"
for _ in {1..60}; do grep -q 'scan set' "$recv/local/ale-scan.log" 2>/dev/null && break; sleep 1; done
journalctl --user -u ale-scan --no-pager | tail -n 30
grep -q 'scan set' "$recv/local/ale-scan.log" || fail "the launcher did not take up the receiver"
systemctl --user unset-environment MARSCOM_SYSFS_USB
systemctl --user stop ale-scan ale-engine
systemctl --user start marscom-health.service
grep -q 'recording program is not running' "$health/health.json" || fail "no message about the recorder"
pass "plug in, recorder message"

# The later parts of test_install.sh run a copy of the scripts with no receiver sources.
systemctl --user disable -q --now ale-scan ale-engine ale-lqa ale-catchup.timer
rm "$HOME/.config/systemd/user/"{ale-scan.service,ale-engine.service,ale-lqa.service,ale-catchup.service,ale-catchup.timer}
systemctl --user daemon-reload
sudo systemctl disable -q --now sdrplay.service
sudo rm /etc/systemd/system/sdrplay.service /usr/local/lib/libsdrplay_api.so*
sudo systemctl daemon-reload
sudo ldconfig
rm "$HOME/.local/state/marscom-install/"{owns-receiver,receiver.stamp,sdr-table.sha}
"$install" --stage 9 >/dev/null
