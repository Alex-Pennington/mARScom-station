#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Prove scripts/install.sh --fresh on a disposable computer (docs/install-from-scratch.md, "A fresh run"),
# with invented values and a stand-in SDRplay driver. It installs packages and changes the system: never run it
# on a computer that you keep.
#   MARSCOM_DISPOSABLE=1 integration/scripts/test_install_fresh.sh
set -euo pipefail
[[ ${MARSCOM_DISPOSABLE-} == 1 ]] || { echo "Set MARSCOM_DISPOSABLE=1 on a disposable computer only." >&2; exit 2; }
export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
here=$(cd "$(dirname "$0")/../.." && pwd)
work=$(mktemp -d "$HOME/fresh-test.XXXXXX")
values=$work/values
install=$here/scripts/install.sh
bin=$HOME/.local/bin data=$HOME/.local/share/phoenix-nest-mars state=$HOME/.local/state/marscom-install
base=$HOME/.local/share/marscom-install recv=$HOME/greybeard-ale lib=$HOME/.local/lib/greybeard-ale
store=/srv/greybeard-store conf=$HOME/.config/phoenix-nest-mars/appliance.conf
tree=$base/station

pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }
# snapshot, make_values and cli are those of test_install.sh.
eval "$(sed -n '/^snapshot() {/,/^}/p;/^make_values() {/,/^}/p;/^cli() /p;/^stand_in_card() {/,/^}/p' \
    "$here/integration/scripts/test_install.sh")"
# shellcheck disable=SC2034  # stand_in_card reads it
CARD_DROPIN=/etc/systemd/system/gale-rx.service.d/test-card.conf

mkdir -p "$work/stand-in"
echo 'int sdrplay_api_stand_in;' >"$work/stand-in/lib.c"
cat >"$work/stand-in/driver.run" <<'RUN'
#!/bin/sh
# A stand-in for the vendor's installer: only its --noexec --target DIR.
[ "$1" = --noexec ] && [ "$2" = --target ] || exit 1
mkdir -p "$3/amd64" "$3/inc"
cc -shared -fPIC -o "$3/amd64/libsdrplay_api.so.3.15" "$(dirname "$0")/lib.c"
printf '#!/bin/sh\nexec sleep infinity\n' >"$3/amd64/sdrplay_apiService"
RUN
MARSCOM_SDRPLAY_SHA=$(sha256sum <"$work/stand-in/driver.run" | cut -d' ' -f1)
export MARSCOM_SDRPLAY_SHA MARSCOM_RECEIVER_CMAKE=-DGALE_SDRPLAY=OFF
make_values
driver=(--sdrplay-run "$work/stand-in/driver.run" --accept-sdrplay-licence)

fresh() {  # fresh OUT EXPECTED [option...]: no terminal, asks nothing
    local out=$1 want=$2 rc=0
    shift 2
    "$install" --fresh --station-files "$values" --screen none "$@" </dev/null >"$out" 2>&1 || rc=$?
    cat "$out"
    ((rc == want)) || { tail -n 80 "$state"/run-*.log 2>/dev/null; fail "exit $rc, not $want"; }
}
refused() {  # refused WHAT [install option...]
    local what=$1 rc=0
    shift
    snapshot >"$work/before"
    "$install" --fresh "$@" </dev/null >"$work/refused.txt" 2>&1 || rc=$?
    cat "$work/refused.txt"
    ((rc == 2)) || fail "$what: exit $rc, not 2"
    grep -q '^REFUSED: .*Nothing was changed' "$work/refused.txt" || fail "$what: no plain refusal"
    snapshot >"$work/after"
    diff "$work/before" "$work/after" || fail "$what: a refused run changed something"
    pass "refused: $what"
}
eng_marker() {
    sudo mkdir -p /run/greybeard-eng
    sudo touch /run/greybeard-eng/active
}

echo "== f1. refused runs on a clean computer, and a dry run"
good=(--station-files "$values" --screen none "${driver[@]}")
refused "no station files"
mkdir -p "$work/bad" && echo x >"$work/bad/surprise.sh"
refused "invalid station files" --station-files "$work/bad" "${driver[@]}"
refused "no SDRplay driver" --station-files "$values"
refused "a single stage" "${good[@]}" --stage 4
MARSCOM_INDEX_REF=no-such-ref refused "pins that cannot be read" "${good[@]}"
eng_marker
refused "a test in progress" "${good[@]}"
sudo rm /run/greybeard-eng/active
snapshot >"$work/before"
"$install" --fresh "${good[@]}" --dry-run </dev/null | tee "$work/dry.txt"
snapshot >"$work/after"
diff "$work/before" "$work/after" || fail "the dry run changed something"
grep -q '^Plan of a fresh run:' "$work/dry.txt" && grep -q 'Dry run: nothing was changed' "$work/dry.txt" || fail "no plan"
[[ ! -e $base ]] || fail "the dry run made the install folder"
pass "dry run"

# Each program of the record is there, was built in this run and is not a planted one.
names=(appliance-core appliance-cli 'web screen' ale-rx ale-link s5066-node appc_rx appc_tx m110a_rx m110d_rx m110d_tx
       m110a_tx modem_tx_wav m110_lan m110a_tx_file ale3g-gen ale3g-decode ale-engine ale-scan 'controller tree' tuner)
programs=("$bin/appliance-core" "$bin/appliance-cli" "$base/web/index.html" "$tree/tools/gale_rx.py"
          "$lib/m110a-build/bin/m110a_tx" "$recv/build/ale-engine" "$recv/build/ale-scan")
for n in ale-rx ale-link s5066-node appc_rx appc_tx m110a_rx m110d_rx m110d_tx modem_tx_wav m110_lan m110a_tx_file \
         ale3g-gen ale3g-decode; do programs+=("$lib/rx-sched/bin/$n"); done
all_built() {  # all_built SINCE_EPOCH
    local n p
    for n in "${names[@]}"; do
        cut -f1 "$state/fresh-programs.record" | grep -qxF "$n" || fail "not in the record: $n"
    done
    for p in "${programs[@]}"; do
        [[ -s $p ]] || fail "missing: $p"
        (($(stat -c %Y "$p") >= $1)) || fail "older than the run: $p"
        ! grep -q PLANTED-PROGRAM "$p" || fail "a planted program stayed: $p"
    done
    ! grep -q 'RECORDS BREACH' "$work"/run.txt || fail "a records breach"
    "$install" --verify || fail "verify"
    systemctl --user is-active -q appliance-core ale-engine ale-scan marscom-health.timer && systemctl is-active -q gale-rx ||
        fail "a service does not run"
}

echo "== f2. a fresh run on a clean computer"
start=$(date +%s)
fresh "$work/run.txt" 0 "${driver[@]}"
all_built "$start"
grep -q '"TESTA"' <<<"$(cli identity_get service=amateur)" || fail "the station values are not set"
[[ ! -e $state/fresh.units && ! -e $state/fresh.records ]] || fail "the run's notes stayed"
pass "clean computer"

echo "== f3. operator data, a marked record, a planted old program of each kind, a disabled keying unit"
cli identity_set service=amateur addresses=TESTC >/dev/null
printf 'name,service\nTEST-Z,amateur\n' >"$work/book.csv"
cli book_import "csv=$(cat "$work/book.csv")" source=test >/dev/null
grep -q TEST-Z <<<"$(cli book_list)" || fail "the operator's book entry was not taken"
echo | sudo tee -a /etc/greybeard-ale/channels/amateur.json >/dev/null
echo '# operator-mark' >>"$conf"
marked=$store/greybeard-ale/$(hostname -s)/marked
echo marked-record >"$marked"
mkdir -p "$recv/local/amateur/captures" "$base/captures"
echo recording >"$recv/local/amateur/captures/kept.wav"
echo recording >"$base/captures/kept.wav"
sudo install -d -m 755 /var/lib/gale-key
echo marker | sudo tee /var/lib/gale-key/DUMMY_LOAD_CONFIRMED >/dev/null
# With an [Install] section, so that systemd reads it as disabled and not as static.
printf '[Service]\nExecStart=/bin/sleep infinity\n[Install]\nWantedBy=multi-user.target\n' |
    sudo tee /etc/systemd/system/gale-key-approver.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl start gale-key-approver
approver=$(systemctl show gale-key-approver -p MainPID --value)
sudo systemctl disable -q gale-rx
held_files=("$marked" /etc/greybeard-ale/channels/amateur.json "$recv/local/amateur/captures/kept.wav"
            "$base/captures/kept.wav")
sha256sum "${held_files[@]}" >"$work/held.sha"
for p in "${programs[@]}"; do
    rm -f "$p"
    printf '#!/bin/sh\n# PLANTED-PROGRAM\nexit 1\n' >"$p"
    chmod 755 "$p"
    touch -d '2001-01-01' "$p"
done
mkdir -p "$base/modems-build" "$HOME/.cache/phoenix-nest-mars/build"
touch "$base/modems-build/planted" "$HOME/.cache/phoenix-nest-mars/build/planted" "$base/src/planted"
data_held() {
    sha256sum -c "$work/held.sha" || fail "a held file changed"
    grep -qx '# operator-mark' "$conf" || fail "the operator's line is gone"
    [[ $(sudo cat /var/lib/gale-key/DUMMY_LOAD_CONFIRMED) == marker ]] || fail "the step marker changed"
    grep -q '"TESTC"' <<<"$(cli identity_get service=amateur)" || fail "the operator's address was replaced"
    grep -rqa TEST-Z "$(dirname "$data")"/core-backups/*-fresh/db-dir || fail "the old database is not held"
}

echo "== f4. refused on an installed computer"
eng_marker
refused "a test in progress, installed" "${good[@]}"
sudo rm /run/greybeard-eng/active
printf 'sleep 300\n' >"$work/draws-send"
bash "$work/draws-send" &
sender=$!
refused "a transmission in progress" "${good[@]}"
kill "$sender"

echo "== f5. a second fresh run over the installation"
start=$(date +%s)
fresh "$work/run.txt" 0
all_built "$start"
data_held
[[ ! -e $base/modems-build/planted && ! -e $HOME/.cache/phoenix-nest-mars/build/planted && ! -e $base/src/planted ]] ||
    fail "an old build folder or source stayed"
grep -q 'core database: [1-9][0-9]* file' "$work/run.txt" || fail "the database was not moved"
! grep -q TEST-Z <<<"$(cli book_list)" || fail "the database is not new"
[[ $(systemctl show gale-key-approver -p MainPID --value) != "$approver" ]] || fail "the approver was not restarted"
[[ $(systemctl is-enabled gale-key-approver 2>/dev/null || true) == disabled ]] || fail "a keying unit was enabled"
[[ $(systemctl is-enabled gale-rx || true) == disabled ]] || fail "gale-rx was enabled"
! systemctl cat gale-key >/dev/null 2>&1 || fail "gale-key was installed"
grep -q 'Restarts gale-key-approver' "$work/run.txt" || fail "the restart was not said"
pass "second run"

echo "== f6. a run that is killed, then a new run"
rc=0
MARSCOM_TEST_AFTER_REMOVE='kill -KILL $PPID' "$install" --fresh --station-files "$values" --screen none </dev/null || rc=$?
((rc == 137)) || fail "the run was not killed (exit $rc)"
[[ ! -e $bin/appliance-core && -e $state/fresh.units && -e $state/fresh.records ]] || fail "not killed after the removal"
! systemctl --user is-active -q appliance-core || fail "the core runs"
start=$(date +%s)
fresh "$work/run.txt" 0
all_built "$start"
grep -q '"TESTC"' <<<"$(cli identity_get service=amateur)" || fail "the operator's address was replaced"
sha256sum -c "$work/held.sha" || fail "a held file changed"
pass "killed run, then a new run"

echo "== f7. a record that goes away during a run"
MARSCOM_TEST_AFTER_REMOVE="rm '$marked'" fresh "$work/breach.txt" 1
grep -q '^RECORDS BREACH: store: 1 file(s) gone' "$work/breach.txt" || fail "no breach line"
grep -q "$marked" "$state/fresh.records.breach" || fail "the name is not in the file"
systemctl --user is-active -q appliance-core && systemctl is-active -q gale-rx || fail "a service does not run"
pass "breach"

echo "== f8. a fresh run on a station with a radio (on a Pi that is off): the radio side stays"
command -v ssh-keygen >/dev/null || sudo apt-get install -y --no-install-recommends openssh-client >/dev/null
sudo systemctl enable -q gale-rx
# The stand-ins of f3 go: with a step marker, a new transmitter would be "looser than at the start". The notes
# of the failed run of f7 go with them.
sudo systemctl stop gale-key-approver
sudo rm -rf /etc/systemd/system/gale-key-approver.service /var/lib/gale-key
sudo systemctl daemon-reload
rm -f "$state/fresh.units" "$state/fresh.tx"
ssh-keygen -q -t ed25519 -N '' -f "$work/pi_host_key"
echo "[127.0.0.1]:2222 $(cut -d' ' -f1,2 "$work/pi_host_key.pub")" >"$values/draws/pi_known_hosts"
printf '%s\n' "DRAWS_PI_HOST=\"$(id -un)@127.0.0.1\"" 'DRAWS_PI_SSH_OPTS="-p 2222"' \
    'PI_TX_SPOOL=/var/spool/invented' 'PI_TXWAV=/usr/local/bin/draws-txwav' >"$values/draws/upstream.env"
cp "$here/examples/plans/radios-bravo.json" "$values/radios.json"
stand_in_card Draws857
"$install" --station-files "$values" >"$work/radio.txt" 2>&1 || { cat "$work/radio.txt"; fail "the radio was not installed"; }
rxconf=$HOME/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf
has_radio() {
    [[ -e /etc/greybeard-ale/radios.json && -e $state/radio-side.done ]] || fail "no radio side"
    ! grep -qE '^radio *= *none' "$rxconf" || fail "gale-rx.conf says radio = none"
    systemctl is-active -q gale-rx gale-live-110a gale-live-110d || fail "the radio's services do not run"
    ! systemctl cat gale-key >/dev/null 2>&1 || fail "gale-key was installed"
}
has_radio
start=$(date +%s)
fresh "$work/run.txt" 0
has_radio
grep -q 'Radio .*controller with the radio' "$work/run.txt" || fail "stage 8 result"
(($(stat -c %Y "$tree/tools/gale_rx.py") >= start)) || fail "the controller tree was not built again"
! grep -q 'RECORDS BREACH' "$work/run.txt" || fail "a records breach"
pass "radio kept"

if grep -E 'TEST-?[ABCZ]|0x000010[12]' "$work"/run.txt "$work"/breach.txt "$state"/run-*.log; then
    fail "a value is on the screen or in a log"
fi
echo "ALL CHECKS PASSED"
