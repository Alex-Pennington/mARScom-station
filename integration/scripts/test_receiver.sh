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
