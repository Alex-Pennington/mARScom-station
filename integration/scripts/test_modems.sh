#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Prove the modem programs of scripts/install.sh (scripts/install_modems.sh) on a disposable computer.
#   test_modems.sh INSTALL_SCRIPT WORK_DIR             after an install (run by test_install.sh)
#   test_modems.sh INSTALL_SCRIPT WORK_DIR BEFORE_DIR  first install the scripts of BEFORE_DIR, which has no
#                                                      modem programs, then prove the upgrade
set -euo pipefail
[[ ${MARSCOM_DISPOSABLE-} == 1 ]] || { echo "Set MARSCOM_DISPOSABLE=1 on a disposable computer only." >&2; exit 2; }
install=$1 work=$2 before=${3-}
export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
here=$(cd "$(dirname "$0")/../.." && pwd)
state=$HOME/.local/state/marscom-install
lib=$HOME/.local/lib/greybeard-ale
bin=$lib/rx-sched/bin
pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }
# The programs and their times: a run that builds again changes them.
programs() { find "$lib" "$HOME/greybeard-ale/bin" -type f -printf '%p %s %T@\n' | LC_ALL=C sort; }
full_run() { "$install" "$@" || { tail -n 80 "$state"/run-*.log; fail "install.sh $* failed"; }; }

if [[ -n $before ]]; then
    echo "== m0. an installed station from before the modem programs"
    "$before/scripts/install.sh" || { tail -n 60 "$state"/run-*.log; fail "the earlier script failed"; }
    [[ ! -e $bin/m110a_rx ]] || fail "the earlier script installed the modem programs"
    full_run
    pass "upgrade"
fi

echo "== m1. the programs"
for f in m110a_rx m110d_rx m110d_tx m110a_tx_file modem_tx_wav m110_lan appc_rx appc_tx ale-rx ale-link s5066-node ale3g-gen ale3g-decode; do
    [[ -x $bin/$f ]] || fail "$bin/$f is not there"
done
for f in m110a_rx m110d_rx appc_rx modem_tx_wav m110d_tx appc_tx; do
    [[ -x $HOME/greybeard-ale/bin/$f ]] || fail "greybeard-ale/bin/$f is not there"
done
[[ -x $lib/m110a_tx_file && -x $lib/m110a-build/bin/m110a_tx ]] || fail "gale-tx's own places"
for f in reencode_check.py reencode_serial.py; do
    [[ -f $bin/$f && -f $HOME/greybeard-ale/bin/$f ]] || fail "the content check: $f"
done
[[ -f $lib/rx-sched/BUILD.json ]] || fail "BUILD.json"
[[ ! -e $HOME/.local/share/marscom-install/modems-build ]] || fail "the build folder stayed"
pass "programs at their places"

echo "== m2. software loopback with the installed programs"
python3 -I "$here/integration/scripts/loopback_modems.py" "$work/loopback" || fail "loopback"

echo "== m3. a second run builds and changes nothing"
programs >"$work/programs.before"
pid=$(systemctl show gale-rx -p MainPID --value)
full_run >/dev/null
programs | diff "$work/programs.before" - || fail "the second run changed a program"
[[ $(systemctl show gale-rx -p MainPID --value) == "$pid" ]] || fail "the controller was restarted"
"$install" --verify || fail "verify"
pass "second run"

echo "== m4. other pins build again"
echo '0 earlier pins' >"$state/modems.pins"
full_run --stage 9 >/dev/null
if programs | diff -q "$work/programs.before" - >/dev/null; then fail "nothing was built for other pins"; fi
[[ -x $bin/m110a_rx && $(cat "$state/modems.pins") != '0 earlier pins' ]] || fail "not installed again"
pass "rebuild on a pin change"
