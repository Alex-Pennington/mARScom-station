# SPDX-License-Identifier: GPL-3.0-or-later
# shellcheck shell=bash
# The caller sets work, install and state. The user owns the redirected files.
# shellcheck disable=SC2154,SC2024
# Stage 7 of scripts/install.sh (the station screen on a monitor). test_install.sh reads this file
# near its end: the core runs. On Mint, cage gets a screen that exists only in memory.

echo "== 8. stage 7: the station screen on a monitor"
kiosk() { "$install" --stage 7 "$@"; }
unit=/etc/systemd/system/gale-kiosk.service
dropin=/etc/systemd/system/gale-kiosk.service.d

# MARSCOM_KIOSK=1 says that this computer must run the kiosk, so a skip cannot pass for a run.
if [[ ${MARSCOM_KIOSK-} != 1 ]]; then
    snapshot >"$work/before"
    if kiosk --screen monitor </dev/null >"$work/kiosk.txt" 2>&1; then fail "Ubuntu's chromium was accepted"; fi
    grep -q "Ubuntu's chromium is a snap stub" "$work/kiosk.txt" || { cat "$work/kiosk.txt"; fail "no reason given"; }
    kiosk </dev/null >"$work/kiosk.txt"
    grep -q 'Station screen  *not chosen' "$work/kiosk.txt" || fail "no option is not 'not chosen'"
    snapshot >"$work/after"
    diff "$work/before" "$work/after" || fail "the refused run changed something"
    pass "no monitor screen without Mint's chromium"
    return 0
fi

getty() { echo "$(systemctl is-enabled getty@tty1 2>/dev/null || true) $(systemctl is-active getty@tty1 || true)"; }
journal() { sudo journalctl -u gale-kiosk -u gale-kiosk-fallback --no-pager | tail -n 60; }
shows() {  # active and enabled, a connection to the core that stays, nothing listening
    [[ $(systemctl is-active gale-kiosk) == active && $(systemctl is-enabled gale-kiosk) == enabled ]] ||
        { journal; fail "the kiosk is not active and enabled"; }
    sleep 10
    sudo ss -tnpH state established 'dport = :4101' | grep -q '"chromium' || { journal; fail "no connection to the core"; }
    ! sudo ss -ltnpH | grep -E '"(chromium|cage)' || fail "chromium or cage listens"
    [[ $(getty) == "disabled inactive" ]] || fail "tty1's login is: $(getty)"
}
# For the test only: no monitor.
sudo mkdir -p "$dropin"
printf '[Service]\nEnvironment=WLR_BACKENDS=headless WLR_RENDERER=pixman WLR_LIBINPUT_NO_DEVICES=1\n' |
    sudo tee "$dropin/headless.conf" >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable -q --now getty@tty1
was=$(getty)

snapshot >"$work/before"
kiosk --screen monitor --dry-run | tee "$work/kiosk-dry.txt"
snapshot >"$work/after"
diff "$work/before" "$work/after" || fail "the dry run changed something"
grep -q "would write $unit" "$work/kiosk-dry.txt" || fail "the dry run printed no unit"
pass "kiosk dry run"

cat >"$work/yes.py" <<'PY'
import os, pty, sys, time
pid, fd = pty.fork()
if pid == 0:
    os.execv(sys.argv[1], sys.argv[1:])
seen, asked = b'', False
while True:
    try:
        data = os.read(fd, 1024)
    except OSError:
        break
    if not data:
        break
    sys.stdout.buffer.write(data)
    sys.stdout.flush()
    seen += data
    if not asked and b'have a monitor? [y/n] ' in seen:
        time.sleep(1)
        os.write(fd, b'y\n')
        asked = True
status = os.waitpid(pid, 0)[1]
sys.exit(os.waitstatus_to_exitcode(status) if asked else 1)
PY
python3 -I "$work/yes.py" "$install" --stage 7 | tee "$work/kiosk.txt" || { journal; fail "the kiosk install failed"; }
grep -q 'Station screen  *done' "$work/kiosk.txt" || fail "stage 7 is not done"
grep -q 'Lock check  *done' "$work/kiosk.txt" || fail "the lock check did not pass"
shows
pass "kiosk installed by the question; chromium is on the core, nothing listens"

# Stage 1 on a station that still runs a desktop stops the desktop, not the station screen.
pid=$(systemctl show gale-kiosk -p MainPID --value)
sudo systemctl start display-manager.service  # the stand-in of test_install.sh
"$install" --quiet --stage 1 </dev/null >"$work/quiet.txt" || { cat "$work/quiet.txt"; fail "stage 1 failed"; }
! systemctl is-active -q display-manager.service || fail "the display manager runs"
sleep 5
[[ $(systemctl show gale-kiosk -p MainPID --value) == "$pid" ]] || { journal; fail "stage 1 stopped the kiosk"; }
shows
pass "kiosk stays when stage 1 stops a desktop"

snapshot >"$work/before"
kiosk --screen monitor >"$work/again.txt"
kiosk </dev/null >"$work/again2.txt"
snapshot >"$work/after"
diff "$work/before" "$work/after" || fail "the second run changed something"
[[ $(systemctl show gale-kiosk -p MainPID --value) == "$pid" ]] || fail "the kiosk was restarted"
for f in again again2; do
    grep -q 'Station screen  *already there' "$work/$f.txt" || fail "not already there: $f"
done
pass "kiosk second run; an installed kiosk is kept with no option"

printf '[Service]\nEnvironment=GALE_KIOSK_CAGE=/bin/false\n' | sudo tee "$dropin/broken.conf" >/dev/null
sudo systemctl daemon-reload
sudo systemctl restart gale-kiosk || true
for _ in {1..120}; do [[ $(systemctl is-active getty@tty1) == active ]] && break; sleep 1; done
[[ $(systemctl is-active getty@tty1) == active ]] || { journal; fail "no login after the kiosk gave up"; }
systemctl is-failed gale-kiosk || fail "the kiosk did not give up"
sudo rm "$dropin/broken.conf"
sudo systemctl daemon-reload
kiosk </dev/null >"$work/repair.txt" || { cat "$work/repair.txt"; journal; fail "the repair failed"; }
shows
pass "a kiosk that gives up leaves a login on tty1; a run again brings it back"

# The same steps done by hand: no record, no fallback, no start limit.
sudo sed -i '/^# Made by/d; /^StartLimit/d; /^OnFailure=/d' "$unit"
sudo rm /opt/gale/kiosk/record /etc/systemd/system/gale-kiosk-fallback.service
sudo systemctl daemon-reload
kiosk </dev/null >"$work/adopt.txt" || { journal; fail "a hand install was not taken over"; }
grep -q 'Station screen  *done' "$work/adopt.txt" || fail "a hand install was not completed"
shows
pass "a hand install is completed"

kiosk --screen none --dry-run >/dev/null
[[ $(systemctl is-active gale-kiosk) == active ]] || fail "the dry run of the undo stopped the kiosk"
kiosk --screen none | tee "$work/undo.txt"
grep -q 'Lock check  *done' "$work/undo.txt" || fail "the lock check did not pass"
for f in "$unit" /etc/systemd/system/gale-kiosk-fallback.service /opt/gale/kiosk /etc/pam.d/gale-kiosk \
         /etc/chromium/policies/managed/gale-kiosk.json /var/lib/gale-kiosk; do
    [[ ! -e $f ]] || fail "left: $f"
done
! getent passwd gale-kiosk >/dev/null || fail "the user is left"
[[ $(getty) == "$was" ]] || fail "tty1's login is '$(getty)', not '$was'"
kiosk --screen none >"$work/undo2.txt"
grep -q 'Station screen  *already there' "$work/undo2.txt" || fail "the second undo did something"
sudo rm -r "$dropin"
pass "kiosk undo"
