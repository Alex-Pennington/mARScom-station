#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Prove scripts/install.sh on a disposable computer (docs/install-from-scratch.md, section 6).
# It installs packages and changes the system: never run it on a computer that you keep.
#   MARSCOM_DISPOSABLE=1 integration/scripts/test_install.sh [CHROME]
# MARSCOM_VALUES_FIRST=1: the first run has the station values (invented), and only they are proven.
# MARSCOM_V1=FILE: first run FILE, version 1 of the script (no controller), and prove the upgrade.
set -euo pipefail
[[ ${MARSCOM_DISPOSABLE-} == 1 ]] || { echo "Set MARSCOM_DISPOSABLE=1 on a disposable computer only." >&2; exit 2; }
chrome=${1-}
export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
here=$(cd "$(dirname "$0")/../.." && pwd)
work=$(mktemp -d "$HOME/install-test.XXXXXX")
mkdir "$work/a folder with a space"
cp -r "$here/scripts" "$here/tools" "$here/plans" "$work/a folder with a space/"
mkdir -p "$work/a folder with a space/integration/tools"  # the idle CPU sampler
cp "$here/integration/tools/health_sample.py" "$work/a folder with a space/integration/tools/"
values=$work/values
conf=$HOME/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf
install="$work/a folder with a space/scripts/install.sh"
bin=$HOME/.local/bin data=$HOME/.local/share/phoenix-nest-mars state=$HOME/.local/state/marscom-install

pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }

# What a run can change. The logs, the live data of the core and the files of the CI runner stay out.
snapshot() {
    {
        find "$HOME" /etc /usr/local /opt /srv /var/lib/gale-key /var/lib/gale-rx -xdev \
            \( -path "$work" -o -path "$state" -o -path "$data" -o -path "$HOME/work" -o -path "$HOME/actions-runner" \
               -o -path "$HOME/runners" -o -path "$HOME/.local/share/greybeard-ale" -o -path "$HOME/greybeard-ale" \
               -o -path "$HOME/.local/state/greybeard-ale" -o -path "$HOME/.local/state/greybeard-health" \
               -o -name __pycache__ \) -prune -o ! -type d -printf '%p %s %T@\n' 2>/dev/null || true
        dpkg-query -W -f='${Package} ${Version} ${db:Status-Status}\n'
        systemctl list-unit-files --no-legend | awk '$2 != "transient"'  # the runner's own scopes come and go
    } | sort
}

# One request to the controller's socket, and its reply.
controller() {
    python3 -I -c 'import socket, sys
s = socket.socket(socket.AF_UNIX)
s.settimeout(10)
s.connect("/run/gale-rx/control.sock")
s.sendall(sys.argv[1].encode() + b"\n")
sys.stdout.write(s.makefile().readline())' "$1"
}
# What every process of the controller holds open.
controller_fds() {
    local pid
    pid=$(systemctl show gale-rx -p MainPID --value)
    [[ $pid != 0 ]] || fail "the controller has no process"
    for pid in $pid $(cat /proc/"$pid"/task/*/children 2>/dev/null); do
        sudo find "/proc/$pid/fd" -type l -printf '%l\n' 2>/dev/null || true
    done
}
no_device_open() {
    local links
    links=$(controller_fds)
    grep -q '^socket:' <<<"$links" || fail "the controller's open files were not read"
    if grep -E '^/dev/(tty|serial|snd|scu17|rfcomm)' <<<"$links"; then fail "the controller opened a device"; fi
    if grep -x arecord /proc/[0-9]*/comm 2>/dev/null; then fail "a recorder runs"; fi
}

# The CI computers have no sound support, and a controller with a radio does not start without its card.
# A drop-in starts the installed controller with only its card folder moved to an invented one.
CARD_DROPIN=/etc/systemd/system/gale-rx.service.d/test-card.conf
stand_in_card() {  # CARD
    mkdir -p "$work/asound/$1"
    echo "$1" >"$work/asound/$1/id"
    printf '%s\n' 'import sys' "sys.path.insert(0, '$HOME/.local/share/marscom-install/station/tools')" 'import gale_rx' \
        "gale_rx.asound_dir = lambda: '$work/asound'" 'sys.exit(gale_rx.main(sys.argv[1:]))' >"$work/card.py"
    sudo mkdir -p "${CARD_DROPIN%/*}"
    printf '%s\n' '[Service]' 'ExecStart=' "ExecStart=/usr/bin/python3 -I $work/card.py run" | sudo tee "$CARD_DROPIN" >/dev/null
    sudo systemctl daemon-reload
}
no_stand_in_card() {
    sudo rm "$CARD_DROPIN"
    sudo systemctl daemon-reload
}

echo "== 7a. the device check, while the listed process opens and closes files"
mkfifo "$work/idle"
bash -c 'exec 9<>"$1"; while :; do exec 7</dev/null; exec 7<&-; read -rt 0.001 <&9; done' _ "$work/idle" \
    </dev/null >/dev/null 2>&1 &
churn=$!
(
    eval "$(sed -n '/^family() {/,/^}/p;/^holds_no_device() {/,/^}/p' "$install")"
    eval 'systemctl() { echo "$churn"; }'  # eval: the stand-in is for this subshell alone
    for _ in {1..300}; do holds_no_device || fail "a descriptor that closed during the listing failed the check"; done
    listed() {  # listed TIMES MESSAGE: find says MESSAGE that many times, then lists nothing
        times=$1 message=$2
        echo 0 >"$work/finds"
        sudo() {
            local n
            n=$(($(cat "$work/finds") + 1))
            echo "$n" >"$work/finds"
            ((n > times)) || { echo "$message" >&2; return 1; }
        }
        holds_no_device
    }
    gone="find: '/proc/$churn/fd/7': No such file or directory"
    listed 2 "$gone" || fail "two vanished entries, then a complete listing, did not pass"
    ! listed 9 "$gone" || fail "a listing that is never complete passed"
    (($(cat "$work/finds") == 3)) || fail "not three reads"
    for bad in "find: '/proc/$churn/fd': Permission denied" "$gone"$'\n'"find: '/proc/$churn/fd/8': Permission denied" \
               'sudo: a password is required'; do
        ! listed 1 "$bad" || fail "a listing with another error passed: $bad"
    done
    sudo() { echo /dev/snd/invented; }
    ! holds_no_device || fail "an open sound device passed"
)
kill "$churn"
pass "device check"

# Invented values only.
make_values() {
    mkdir -p "$values/channels" "$values/identity/amateur" "$values/peer/amateur"
    printf 'station = TEST-A\ndb-dir = /old/place\n' >"$values/appliance.conf"
    printf 'name,service\nTEST-B,amateur\n' >"$values/book.csv"
    printf 'name,service\n14BALE,amateur\n' >"$values/core-channels.csv"
    printf 'ptt-line = RTS\n' >"$values/core-settings.conf"
    printf 'TESTA\n' >"$values/identity/amateur/own_address.txt"
    printf '0x0000101\n' >"$values/identity/amateur/own_5066_address.txt"
    printf 'TESTB 0x0000102\n' >"$values/peer/amateur/peer_5066_addresses.txt"
    python3 -I -c 'import json, sys
t = json.load(open(sys.argv[1]))
del t["channels"][0]
json.dump(t, open(sys.argv[2], "w"))' "$here/plans/channels/amateur.json" "$values/channels/amateur.json"
    echo '{}' >"$values/radios.json"
    mkdir -p "$values/health"
    echo '{}' >"$values/health/idle-cpu.json"
    mkdir -p "$values/chrony"
    echo 'server 192.0.2.10 iburst prefer minpoll 2 maxpoll 4' >"$values/chrony/timesync.conf"
    # The other files of an existing station folder: checked for form, reported, never installed.
    mkdir -p "$values/network" "$values/plans" "$values/test" "$values/draws" "$values/pi"
    printf '/usr/bin/true --station TEST-C \\\n  --api-port 1\n' >"$values/core.argv"
    printf 'word = invented\n' >"$values/network/lan.conf"
    printf 'invented\n' >"$values/plans/invented.plan"
    printf '# invented\nNAME=invented\n' >"$values/test/invented.env"
    printf 'NAME="invented words"\n' >"$values/draws/upstream.env"
    printf 'host.invalid ssh-ed25519 AAAA\n' >"$values/draws/pi_known_hosts"
    printf 'allow invented\n' >"$values/pi/chrony-allow.conf"
    # A tuner adapter that is not there: the tuner is off or unplugged.
    printf '%s\n' 'port = /dev/serial/by-id/usb-Invented_Adapter_TUNER000-if00-port0' 'usb-vendor = aaaa' \
        'usb-product = bbbb' 'usb-serial = TUNER000' >"$values/ldg-tuner.conf"
}
cli() { "$bin/appliance-cli" api "$@"; }
no_values_in_log() {
    if grep -hE 'TEST-?[ABC]|0x000010[12]' "$state"/run-*.log; then fail "the log holds a value"; fi
}
prove_values() {
    echo "== values: bad values are refused before any change"
    local bad
    snapshot >"$work/before"
    for bad in unknown call table link time folder argv env hosts tuner ptt; do
        rm -rf "$work/bad"
        cp -r "$values" "$work/bad"
        case $bad in
            unknown) echo x >"$work/bad/surprise.sh" ;;
            call) echo 'station = not a call' >"$work/bad/appliance.conf" ;;
            table) echo '{}' >"$work/bad/channels/amateur.json" ;;
            link) ln -s /etc/passwd "$work/bad/book2.csv" ;;
            time) echo 'allow all' >"$work/bad/chrony/timesync.conf" ;;
            folder) echo x >"$work/bad/network/other.conf" ;;
            argv) echo "/usr/bin/true 'no end" >"$work/bad/core.argv" ;;
            env) echo 'no equals sign' >"$work/bad/draws/upstream.env" ;;
            hosts) echo 'short' >"$work/bad/draws/pi_known_hosts" ;;
            tuner) sed -i -e 's/aaaa/10c4/' -e 's/bbbb/ea70/' "$work/bad/ldg-tuner.conf" ;;
            ptt) rm "$work/bad/core-settings.conf"
                 cp "$here/examples/plans/radios.json" "$work/bad/radios.json" ;;
        esac
        if "$install" --station-files "$work/bad" >"$work/bad.txt" 2>&1; then fail "accepted: $bad"; fi
        grep -q 'Nothing was changed' "$work/bad.txt" || { cat "$work/bad.txt"; fail "no plain refusal: $bad"; }
    done
    snapshot >"$work/after"
    diff "$work/before" "$work/after" || fail "a refused run changed something"
    pass "bad values"

    echo "== values: first run"
    "$install" --station-files "$values" | tee "$work/values.txt" || { tail -n 60 "$state"/run-*.log; fail "the values run failed"; }
    ! grep -E 'TEST-?[ABC]|0x000010[12]' "$work/values.txt" || fail "a value is on the screen"
    grep -q '"TESTA"' <<<"$(cli identity_get service=amateur)" || fail "the own address is not set"
    grep -q 'TEST-B' <<<"$(cli book_list)" || fail "the book entry is not there"
    grep -q '14BALE' <<<"$(cli channels_list)" || fail "the channel is not there"
    grep -q 'RTS' <<<"$(cli keying_settings)" || fail "the PTT line setting is not there"
    cmp "$values/channels/amateur.json" /etc/greybeard-ale/channels/amateur.json || fail "the channel table"
    cmp "$values/identity/amateur/own_5066_address.txt" "$HOME/greybeard-ale/local/amateur/own_5066_address.txt" ||
        fail "the 5066 address"
    cmp "$values/chrony/timesync.conf" /etc/chrony/conf.d/greybeard-timesync.conf || fail "the time server file"
    cmp "$values/health/idle-cpu.json" "$HOME/.config/greybeard-ale/idle-cpu.json" || fail "the limits file"
    grep -q 'no transmitter on this computer keyed by gale-key' "$work/values.txt" ||
        fail "a radio table with no transmitter was not reported"
    systemctl --user is-enabled -q ldg-tuner || fail "the tuner daemon is not enabled"
    systemctl --user is-active -q ldg-tuner || fail "the tuner daemon is not active"
    grep -qF 'not installed by this version (manual): draws (2), network (1), pi (1), plans (1)' "$work/values.txt" ||
        fail "the manual files are not reported"
    grep -qF 'not used: core.argv (1), test (1)' "$work/values.txt" || fail "the unused files are not reported"
    ! grep -rq 'invented' /etc/greybeard-ale "$HOME/greybeard-ale" || fail "a file that is not installed was installed"
    pass "first run with values"

    echo "== values: a folder with only core.argv says that the station call is missing, and takes a core's settings"
    mkdir -p "$work/argv-only" "$work/full-conf"
    cp "$values/core.argv" "$work/argv-only/"
    "$install" --station-files "$work/argv-only" | tee "$work/argv.txt" || fail "a folder with only core.argv was refused"
    grep -q "station call is missing.*'station = CALL' in appliance.conf" "$work/argv.txt" || fail "no plain line"
    printf '%s\n' 'station = TEST-A' 'help-unit = x' 'modem-rx = x' 'modem-rx-fallback = x' 'amateur-words = x' \
        >"$work/full-conf/appliance.conf"
    "$install" --station-files "$work/full-conf" >/dev/null || fail "a setting of the message core was refused"
    pass "call missing, core settings"

    echo "== values: a second run changes nothing"
    local pid rx_pid
    pid=$(systemctl --user show appliance-core -p MainPID --value)
    rx_pid=$(systemctl show gale-rx -p MainPID --value)
    snapshot >"$work/before"
    "$install" --station-files "$values" | tee "$work/values2.txt"
    snapshot >"$work/after"
    diff "$work/before" "$work/after" || fail "the second run changed something"
    [[ $(systemctl --user show appliance-core -p MainPID --value) == "$pid" ]] || fail "the core was restarted"
    [[ $(systemctl show gale-rx -p MainPID --value) == "$rx_pid" ]] || fail "the controller was restarted"
    ! grep -E 'set [1-9]|changed it [1-9]' "$work/values2.txt" || fail "the second run set or kept a value"
    pass "second run with values"

    echo "== tuner: off or absent, the controller's transmit request to it is refused"
    python3 -I -c 'import json, os, socket, sys, time
path = os.environ["XDG_RUNTIME_DIR"] + "/ldg-tuner/control.sock"
for _ in range(30):
    if os.path.exists(path):
        break
    time.sleep(1)
def ask(cmd, args=None):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(40)
    s.connect(path)
    s.sendall((json.dumps({"id": 1, "cmd": cmd, **({"args": args} if args else {})}) + "\n").encode())
    r = json.loads(s.makefile().readline())
    print(cmd, r["ok"], (r.get("error") or {}).get("code"))
    return r
ask("tuner_channel", {"freq_hz": 7000000, "ant_rx": 1, "ant_tx": 1})
sys.exit(ask("tuner_pre_tx")["ok"] is not False)' || fail "tuner_pre_tx did not refuse with no tuner"
    pass "tuner absent"

    echo "== tuner: a stopped daemon leaves no socket, and a later run does not switch it on again"
    local sock=$XDG_RUNTIME_DIR/ldg-tuner/control.sock unit=$HOME/.config/systemd/user/ldg-tuner.service
    local without=$work/no-tuner-values v
    [[ -S $sock ]] || fail "the daemon has no socket"
    systemctl --user disable --now ldg-tuner
    [[ ! -e $sock ]] || fail "the socket stayed after the stop"
    rm -rf "$without"
    cp -r "$values" "$without"
    rm "$without/ldg-tuner.conf"
    sed -i '/^ExecStopPost=/d' "$unit"  # as an earlier run left it: the next run with the file changes it
    for v in "$without" "$values"; do
        "$install" --station-files "$v" >"$work/off.txt" || { cat "$work/off.txt"; fail "a run with the tuner off failed"; }
        ! systemctl --user is-enabled -q ldg-tuner || fail "the run enabled the tuner daemon again"
        ! systemctl --user is-active -q ldg-tuner || fail "the run started the tuner daemon again"
    done
    grep -q '^ExecStopPost=' "$unit" || fail "the unit was not updated"
    systemctl --user daemon-reload
    systemctl --user enable --now ldg-tuner
    pass "tuner off stays off"

    echo "== values: a value that the operator changed is kept"
    cli identity_set service=amateur addresses=TESTC >/dev/null
    "$install" --station-files "$values" | tee "$work/values3.txt"
    grep -q 'own address: set 0, already there 0, kept as you changed it 1' "$work/values3.txt" || fail "not reported as kept"
    grep -q '"TESTC"' <<<"$(cli identity_get service=amateur)" || fail "the operator's address was replaced"
    pass "operator value kept"

    echo "== values: tune, key and send are still refused"
    local request reply
    for request in '{"cmd":"tune","service":"amateur","channel":"14BALE"}' '{"cmd":"key"}' \
                   '{"cmd":"step","step":"dummy_load"}' '{"cmd":"grant","mode":"routing"}'; do
        reply=$(controller "$request")
        grep -q '"ok": false' <<<"$reply" && grep -q 'no radio is connected' <<<"$reply" || fail "not refused: $request"
    done
    "$bin/appliance-cli" send --to TEST-B "INSTALL TEST" || true
    sleep 3
    no_device_open
    [[ ! -e /var/lib/gale-key ]] || fail "gale-key state is there"
    "$install" --stage 10 || fail "the lock check failed"
    no_values_in_log
    pass "locked with values"
    prove_radio
}
prove_radio() {
    echo "== radio: the step on a fake root (radio on, radio off, ports not there)"
    STATION_TREE=$HOME/.local/share/marscom-install/station python3 -IB "$here/tests/test_install_radio.py" ||
        fail "the radio step"

    echo "== radio: a transmitter whose USB ports are not there leaves the controller with no radio"
    cp "$here/examples/plans/radios.json" "$values/radios.json"
    # On the container: a group rule with a password beside NOPASSWD, so that "sudo -v" asks and "sudo -n" runs.
    if [[ $(id -un) == op-7 ]]; then
        echo "%$(id -gn) ALL=(ALL:ALL) ALL" | sudo tee /etc/sudoers.d/00-marscom-test >/dev/null
        sudo -k
        ! sudo -n -v 2>/dev/null && sudo -n true || fail "the sudo rules do not give the case to test"
    fi
    "$install" --station-files "$values" | tee "$work/absent.txt" || { tail -n 60 "$state"/run-*.log; fail "the run failed"; }
    sudo -n rm -f /etc/sudoers.d/00-marscom-test
    grep -q 'USB serial ports or sound card are not there' "$work/absent.txt" || fail "not said"
    grep -q 'Radio .*controller runs, no radio connected' "$work/absent.txt" || fail "stage 8 result"
    ! systemctl cat gale-key >/dev/null 2>&1 || fail "gale-key was installed"
    [[ ! -e /etc/greybeard-ale/radios.json && ! -e $state/radio-side.done ]] || fail "the radio side was installed"
    no_device_open
    no_values_in_log
    pass "radio not there"
    prove_head
}
# A value of the Pi's stream file, as installed.
rtp_value() { sed -n "s/^$1=//p" /etc/draws-station/rtp.env | tail -n 1 | tr -d "\"'"; }
# The two live decoders of a radio on a Pi: enabled, running, and on the stream that rtp.env names.
live_on_pi() {
    local u unit group port iface
    group=$(rtp_value RTP_DEST) port=$(rtp_value RTP_PORT) iface=$(rtp_value RTP_IFACE)
    [[ -n $group && -n $port ]] || fail "rtp.env names no stream"
    for u in gale-live-110a gale-live-110d; do
        unit=/etc/systemd/system/$u.service
        systemctl is-enabled -q "$u" || fail "$u is not enabled"
        grep -q -- "--group $group --port $port ${iface:+--iface $iface }--status " "$unit" || fail "$u: not rtp.env's stream"
        grep -q -- '--radio draws857' "$unit" || fail "$u: not the radio"
        grep -qx 'After=network-online.target gale-rx.service draws-rtprecv.service' "$unit" || fail "$u: its order"
    done
    sleep 3
    for u in gale-live-110a gale-live-110d; do
        [[ $(systemctl show "$u" -p NRestarts --value) == 0 ]] && systemctl is-active -q "$u" ||
            { sudo journalctl -u "$u" -n 40; fail "$u does not run"; }
    done
}
# The 5066 node's settings and the Appendix A transmitter: installed, never enabled or started.
arq_side() {  # SPOOL RADIO
    local bins=$HOME/.local/lib/greybeard-ale/rx-sched/bin unit=/etc/systemd/system/gale-appa-tx.service line
    for line in "s5066-node = $bins/s5066-node" 's5066-air = radio' "appa-tx-spool = $1"; do
        grep -qxF "$line" "$conf" || fail "not in gale-rx.conf: $line"
    done
    grep -qF -- "--port 3400 --spool $1" "$unit" || fail "gale-appa-tx: not the spool"
    grep -qF -- "$2 --port" "$unit" || fail "gale-appa-tx: not the radio"
    ! systemctl is-enabled -q gale-appa-tx || fail "gale-appa-tx is enabled"
    ! systemctl is-active -q gale-appa-tx || fail "gale-appa-tx was started"
}
# A stand-in Pi: an sshd of its own on loopback, invented keys and files.
prove_head() {
    local pi=$work/pi port=2222 reply
    echo "== radio head: a transmitter on a Raspberry Pi that is switched off"
    command -v /usr/sbin/sshd >/dev/null || sudo apt-get install -y --no-install-recommends openssh-server >/dev/null
    mkdir -p "$pi" "$values/draws"
    ssh-keygen -q -t ed25519 -N '' -f "$pi/host_key"
    echo "[127.0.0.1]:$port $(cut -d' ' -f1,2 "$pi/host_key.pub")" >"$values/draws/pi_known_hosts"
    printf '%s\n' "DRAWS_PI_HOST=\"$(id -un)@127.0.0.1\"" "DRAWS_PI_SSH_OPTS=\"-p $port\"" \
        'PI_TX_SPOOL=/var/spool/invented' 'PI_TXWAV=/usr/local/bin/draws-txwav' >"$values/draws/upstream.env"
    cp "$here/examples/plans/radios-bravo.json" "$values/radios.json"
    rm -f "$state/radio-side.started"
    stand_in_card Draws857
    "$install" --station-files "$values" | tee "$work/head.txt" ||
        { tail -n 60 "$state"/run-*.log; sudo journalctl -u gale-rx -n 40; fail "the run with the Pi off failed"; }
    grep -q 'it does not answer' "$work/head.txt" || fail "the Pi that is off was not reported"
    grep -q 'its lock was NOT CHECKED' "$work/head.txt" || fail "the lock was reported as checked"
    grep -q '^  ssh-ed25519 .* marscom-station$' "$work/head.txt" || fail "no public key line"
    ! grep -q 'PRIVATE KEY' "$work/head.txt" || fail "a private key is on the screen"
    ! grep -q 'TRANSMIT IS NOT LOCKED' "$work/head.txt" || fail "not locked"
    grep -q 'Radio .*controller with the radio' "$work/head.txt" || fail "stage 8 result"
    systemctl is-active -q gale-rx && systemctl is-enabled -q draws-rtprecv || fail "the units"
    ! systemctl cat gale-key >/dev/null 2>&1 || fail "gale-key was installed"
    ! grep -q '^radio *=' "$conf" || fail "gale-rx.conf still says that there is no radio"
    grep -qx 'core-unit = appliance-core.service' "$conf" || fail "no core-unit"
    # Stage 9 on this station: the programs, ale-link and the live decoders on the Pi's stream, with no sender.
    local bins=$HOME/.local/lib/greybeard-ale/rx-sched/bin u
    [[ -x $bins/ale-link && -x $HOME/greybeard-ale/bin/m110a_rx ]] || fail "the modem programs"
    grep -qxF "ale-link = $bins/ale-link" "$conf" || fail "no ale-link in gale-rx.conf"
    grep -qx 'live-socket = /run/gale-rx/live.sock' "$conf" || fail "no live-socket"
    ! grep -qE '^(ale-)?audio-source *=' "$conf" || fail "the recorder's source was set"
    [[ ! -e /etc/systemd/system/gale-rtp-send.service ]] || fail "a sender was installed"
    arq_side /run/greybeard/tx/appa-tx/spool.wav draws857
    live_on_pi

    reply=$(controller '{"cmd":"status"}')
    python3 -I -c 'import json, sys
r = json.loads(sys.argv[1])
assert r["ok"] and not r.get("no_radio") and r["grants"] == [] and "arq_ctl" not in r["arq"].get("why", ""), r' "$reply" ||
        fail "the status is not that of a station with its radio on a Pi"

    echo "== radio head: a second run changes nothing"
    local rx_pid
    rx_pid=$(systemctl show gale-rx -p MainPID --value)
    snapshot >"$work/before"
    "$install" --station-files "$values" >"$work/head2.txt" || { cat "$work/head2.txt"; fail "the second run failed"; }
    snapshot >"$work/after"
    diff "$work/before" "$work/after" || fail "the second run changed something"
    [[ $(systemctl show gale-rx -p MainPID --value) == "$rx_pid" ]] || fail "the controller was restarted"

    echo "== radio head: a station installed before its live decoders gets them"
    for u in gale-live-110a gale-live-110d; do
        sudo systemctl disable --now -q "$u"
        sudo rm "/etc/systemd/system/$u.service"
    done
    sudo systemctl daemon-reload
    rm "$state/live.stamp"
    sed -i '/^live-socket *=/d' "$conf"
    "$install" --stage 9 >"$work/head3.txt" || { cat "$work/head3.txt"; fail "the upgrade failed"; }
    grep -qx 'live-socket = /run/gale-rx/live.sock' "$conf" || fail "no live-socket after the upgrade"
    live_on_pi

    echo "== radio head: the stream file, with no interface and with no multicast group"
    sudo cp -p /etc/draws-station/rtp.env "$pi/rtp.env"
    sudo sed -i 's/^RTP_IFACE=.*/RTP_IFACE=/' /etc/draws-station/rtp.env
    "$install" --stage 9 >"$work/noiface.txt" || { cat "$work/noiface.txt"; fail "an empty RTP_IFACE failed"; }
    ! grep -q -- '--iface' /etc/systemd/system/gale-live-110[ad].service || fail "an interface that rtp.env does not name"
    live_on_pi
    sudo sed -i 's/^RTP_DEST=.*/RTP_DEST=192.0.2.1/' /etc/draws-station/rtp.env
    if "$install" --stage 9 >"$work/baddest.txt" 2>&1; then fail "a destination that is no multicast group passed"; fi
    grep -q 'gives no receive stream' "$work/baddest.txt" || { cat "$work/baddest.txt"; fail "the bad stream was not said"; }
    sudo cp -p "$pi/rtp.env" /etc/draws-station/rtp.env
    "$install" --stage 9 >"$work/head4.txt" || { cat "$work/head4.txt"; fail "the restored stream file failed"; }
    live_on_pi

    echo "== radio head: the Pi is switched on, and takes the key after the key step"
    printf '%s\n' "Port $port" "ListenAddress 127.0.0.1" "HostKey $pi/host_key" "PidFile $pi/sshd.pid" \
        "AuthorizedKeysFile $pi/authorized_keys" "StrictModes no" "UsePAM yes" "PasswordAuthentication no" >"$pi/sshd_config"
    sudo install -d -m 755 /run/sshd
    sudo /usr/sbin/sshd -f "$pi/sshd_config"
    "$install" --stage 10 >"$work/nokey.txt" || { cat "$work/nokey.txt"; fail "the lock check failed"; }
    grep -q 'does not take this station' "$work/nokey.txt" || { cat "$work/nokey.txt"; fail "the missing key was not said"; }
    grep '^  ssh-ed25519 ' "$work/nokey.txt" | sed 's/^  //' >"$pi/authorized_keys"
    echo 'TX_ENABLE_FILE=/etc/draws-station/tx-enabled' | sudo tee /etc/draws-station/station.env >/dev/null
    "$install" --stage 10 | tee "$work/pion.txt" || fail "the lock check failed with the Pi on"
    grep -q "takes this station's key" "$work/pion.txt" || fail "the login is not reported"
    grep -q 'tx-enabled file is absent' "$work/pion.txt" || fail "the Pi's lock was not read"
    [[ ! -e /etc/draws-station/tx-enabled ]] || fail "the install made the transmit-enable file"

    echo "== radio head: the lock check fails when an order could transmit"
    if MARSCOM_TEST_AFTER_START='echo invented | sudo tee /etc/draws-station/tx-enabled >/dev/null' \
        "$install" --stage 10; then fail "the lock check passed a tx-enabled file that appeared on the Pi"; fi
    "$install" --stage 10 | tee "$work/piset.txt" || fail "the lock check failed a Pi that was set up before the run"
    grep -q "set up to transmit before this run (steps confirmed: the Pi's tx-enabled file)" "$work/piset.txt" ||
        fail "the Pi's tx-enabled file was not said"
    sudo rm /etc/draws-station/tx-enabled
    printf 'sleep 300\n' >"$pi/draws-send"
    bash "$pi/draws-send" &
    local sender=$!
    if "$install" --stage 10; then fail "the lock check passed while draws-send runs"; fi
    kill "$sender"
    "$install" --stage 10 || fail "the lock check failed again"
    if grep -hE '127\.0\.0\.1:2222|AAAA' "$state"/run-*.log | grep -v 'ssh-ed25519 .* marscom-station'; then
        fail "the log holds a value"
    fi

    sudo kill "$(sudo cat "$pi/sshd.pid")"
    sudo systemctl disable --now gale-rx draws-rtprecv gale-live-110a gale-live-110d
    sudo rm /etc/systemd/system/gale-live-110[ad].service /etc/systemd/system/gale-appa-tx.service
    sudo systemctl daemon-reload
    rm -f "$state/live.stamp" "$state/appa.stamp"
    sudo rm -rf /etc/greybeard-ale/radios.json /etc/draws-station
    no_stand_in_card
    rm -f "$state/radio-head" "$state/radio-side.done" "$state/radio-side.started" "$state/modems.radio"
    pass "radio head"
}

if [[ -n ${MARSCOM_VALUES_FIRST-} ]]; then
    "$install" --to 2 >/dev/null  # python3, for make_values and the check of the values
    make_values
    prove_values
    echo "ALL CHECKS PASSED"
    exit 0
fi

if [[ -n ${MARSCOM_V1-} ]]; then
    echo "== 0. version 1 of the script, then a station call"
    cp "$MARSCOM_V1" "$work/v1-install.sh"
    bash "$work/v1-install.sh" || { tail -n 60 "$state"/run-*.log; fail "version 1 failed"; }
    ! systemctl cat gale-rx >/dev/null 2>&1 || fail "version 1 installed a controller"
    "$bin/appliance-cli" setup TEST-A
    for _ in {1..30}; do
        "$bin/appliance-cli" api setup_status 2>/dev/null | grep -q '"setup_needed": *false' && break
        sleep 1
    done
    pass "version 1 is installed"
fi

# Station values with a time server only (invented: a documentation address).
export TIME_VALUES=$work/time-values
mkdir -p "$TIME_VALUES/chrony"
echo 'server 192.0.2.10 iburst prefer minpoll 2 maxpoll 4' >"$TIME_VALUES/chrony/timesync.conf"

# Stand-ins, as on a desktop: a CI computer has no display manager and only some of the units.
quiet_units=(cups.service cups.socket cups.path cups-browsed.service bluetooth.service kerneloops.service
             switcheroo-control.service accounts-daemon.service networkd-dispatcher.service anacron.timer
             fwupd-refresh.timer man-db.timer motd-news.timer plocate-updatedb.timer)
fake() {
    printf '%s\n' '[Service]' 'ExecStart=/bin/sleep infinity' '[Install]' 'WantedBy=multi-user.target' |
        sudo tee "/etc/systemd/system/$1" >/dev/null
}
desktop_state() {
    local u
    systemctl get-default
    for u in "${quiet_units[@]}"; do echo "$u $(systemctl is-enabled "$u" 2>/dev/null || true)"; done
    for u in kerneloops.service display-manager.service; do echo "$u $(systemctl is-active "$u" || true)"; done
}
desktop_is_off() {
    local u
    [[ $(systemctl get-default) == multi-user.target ]] || fail "the default target is $(systemctl get-default)"
    for u in "${quiet_units[@]}"; do
        [[ $(systemctl is-enabled "$u" 2>/dev/null) != enabled ]] || fail "$u is enabled"
    done
    ! systemctl is-active -q kerneloops.service || fail "kerneloops.service runs"
}
! systemctl cat display-manager.service >/dev/null 2>&1 || fail "this test needs a computer with no display manager"
fake display-manager.service
systemctl cat kerneloops.service >/dev/null 2>&1 || fake kerneloops.service
sudo systemctl daemon-reload
sudo systemctl enable --now kerneloops.service
sudo systemctl start display-manager.service
sudo systemctl set-default graphical.target
desktop_state >"$work/desktop"

# A CI computer may come with a chrony set up by its provider, which the script keeps.
HAD_CHRONY=$(dpkg-query -W -f='${db:Status-Status}' chrony 2>/dev/null || true)
export HAD_CHRONY

echo "== 1. a dry run changes nothing"
snapshot >"$work/before"
"$install" --dry-run | tee "$work/dry.txt"
snapshot >"$work/after"
diff "$work/before" "$work/after" || fail "the dry run changed something"
grep -q 'would run: sudo systemctl enable gale-rx' "$work/dry.txt" || fail "the dry run printed no command"
[[ ! -e $HOME/.local/share/greybeard-ale && ! -e $HOME/greybeard-ale ]] || fail "the dry run made controller data"
grep -q 'would run: sudo systemctl set-default multi-user.target' "$work/dry.txt" || fail "the dry run did not name the target"
desktop_state | diff "$work/desktop" - || fail "the dry run changed the desktop"
pass "dry run"

echo "== 1a. a run in the desktop, the undo, --keep-desktop, and that both are remembered"
kept() {
    "$install" --stage 1 | tee "$work/kept.txt"
    grep -q 'The desktop is kept. To turn it off: .* --quiet' "$work/kept.txt" || fail "the script did not say so"
    desktop_state | diff "$work/desktop" - || fail "a later run changed the desktop"
}
DISPLAY=:0 "$install" --stage 1 | tee "$work/indesktop.txt"
desktop_is_off
[[ $(systemctl is-enabled ModemManager.service 2>/dev/null) == masked ]] || fail "ModemManager is not masked"
systemctl is-active -q display-manager.service || fail "the desktop that the script runs in was stopped"
grep -q 'goes away at the next start' "$work/indesktop.txt" || fail "the script did not say when the desktop goes"
"$install" --undo-quiet
desktop_state | diff "$work/desktop" - || fail "the undo did not restore the desktop"
[[ ! -e $state/quiet.record ]] || fail "the record is still there"
kept
"$install" --quiet --dry-run --stage 1 >"$work/quietdry.txt"
grep -q 'would run: sudo systemctl set-default' "$work/quietdry.txt" || fail "--quiet did not show the change"
[[ -e $state/keep-desktop ]] || fail "the dry run removed the choice"
rm "$state/keep-desktop"
"$install" --keep-desktop --stage 1
desktop_state | diff "$work/desktop" - || fail "--keep-desktop changed the desktop"
kept
pass "run in the desktop, undo, keep, both remembered"

echo "== 2. full run"
"$install" --quiet | tee "$work/full.txt" || { tail -n 60 "$state"/run-*.log; sudo journalctl -u gale-rx -n 40; fail "the full run failed"; }
grep -q 'Radio .*controller runs, no radio connected' "$work/full.txt" || fail "stage 8 did not say that the controller runs"
desktop_is_off
! systemctl is-active -q display-manager.service || fail "the display manager runs"
grep -q 'Receiver .*no GPS board: reader installed and off (done)' "$work/full.txt" || fail "stage 9 did not say what it did"
pass "full run"
echo "node $(/usr/bin/node --version), npm $(/usr/bin/npm --version)"
grep -h -A2 EBADENGINE "$state"/run-*.log | grep -E 'package|current' | head -n 12 || true

echo "== 3. unit active, API status ok, HTTP 200, setup form"
systemctl --user is-active appliance-core || fail "the unit is not active"
"$bin/appliance-cli" status || fail "status"
code=$(python3 -I -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:4101/").status)')
[[ $code == 200 ]] || fail "HTTP $code"
if [[ -n $chrome && -z ${MARSCOM_V1-} ]]; then
    cat >"$work/form.js" <<'JS'
const { chromium } = require(process.argv[2]);
(async () => {
  const browser = await chromium.launch({ executablePath: process.argv[3] });
  const page = await browser.newPage();
  await page.goto('http://127.0.0.1:4101/');
  await page.getByTestId('screen-first-run').waitFor({ timeout: 30000 });
  await page.getByTestId('setup-f-call').waitFor({ timeout: 30000 });
  console.log('setup form heading: ' + await page.getByRole('heading').innerText());
  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });
JS
    node "$work/form.js" "$HOME/.local/share/marscom-install/src/mARScom-web/node_modules/@playwright/test" "$chrome" ||
        fail "the setup form did not appear"
    pass "unit, status, HTTP 200, setup form in a headless browser"
else
    pass "unit, status, HTTP 200 (no browser on this target)"
fi

"$here/integration/scripts/test_modems.sh" "$install" "$work" || fail "the modem programs"

echo "== 3a. the controller runs with no radio and opens no device"
systemctl is-active gale-rx || fail "the controller is not active"
systemctl is-enabled gale-rx || fail "the controller is not enabled"
reply=$(controller '{"cmd":"status"}')
python3 -I -c 'import json, sys
r = json.loads(sys.argv[1])
assert r["ok"] and r["no_radio"] and r["radios"] == [], r
assert r["connected"] == {"radio": False, "sound_card": False, "receiver": False}, r
assert r["services"] == ["amateur"] and r["sis"]["sockets"] == [], r
print(r["why"])' "$reply" || fail "the status is not that of a station with no radio"
reply=$(controller '{"cmd":"scan_status"}')
grep -q '"receivers": \[\]' <<<"$reply" || fail "a receiver is reported: $reply"
no_device_open
pass "controller, no radio, no device"

echo "== 3b. every request that keys, tunes or orders a transmission is refused"
for request in '{"cmd":"claim","service":"amateur"}' '{"cmd":"tune","service":"amateur","channel":"14BALE"}' \
               '{"cmd":"prepare","kind":"standing:routing","service":"amateur"}' '{"cmd":"grant","mode":"routing"}' \
               '{"cmd":"step_prepare","step":"bench","service":"amateur"}' '{"cmd":"step","step":"dummy_load"}' \
               '{"cmd":"key"}' '{"cmd":"frontend"}' '{"cmd":"scan_hold"}' '{"cmd":"audio_set"}' '{"cmd":"radio"}'; do
    reply=$(controller "$request")
    echo "$request -> $reply"
    grep -q '"ok": false' <<<"$reply" && grep -q 'no radio is connected' <<<"$reply" || fail "not refused: $request"
done
[[ ! -e /var/lib/gale-key ]] || fail "gale-key state is there"
! systemctl cat gale-key gale-key-approver >/dev/null 2>&1 || fail "gale-key is installed"
python3 -IB "$HOME/.local/share/marscom-install/station/tools/radio_install.py" --list >/dev/null ||
    fail "radio_install.py does not run from the installed files"
pass "refused"

echo "== 4. a send with a made-up call is refused"
if "$bin/appliance-cli" api setup_status 2>/dev/null | grep -q '"setup_needed": *true'; then
    "$bin/appliance-cli" setup TEST-A
fi
for _ in {1..30}; do
    "$bin/appliance-cli" api setup_status 2>/dev/null | grep -q '"setup_needed": *false' && break
    sleep 1
done
sleep 2
rc=0
reply=$("$bin/appliance-cli" send --to TEST-B "INSTALL TEST" 2>&1) || rc=$?
echo "$reply (exit $rc)"
if ((rc == 0)) || grep -q '"ok": *true' <<<"$reply"; then fail "the send was accepted"; fi
# And with a service named: there is no service table, so it is refused too.
rc=0
reply=$("$bin/appliance-cli" api send to=TEST-B body="INSTALL TEST" service=amateur 2>&1) || rc=$?
echo "$reply (exit $rc)"
if ((rc == 0)) || grep -q '"ok": *true' <<<"$reply"; then fail "the send with a service was accepted"; fi
[[ -z $(find "$data" -name '*.wav') ]] || fail "a burst was written"
pass "send refused"

echo "== 4a. the core reports a controller that answers, and no radio"
for _ in {1..60}; do
    status=$("$bin/appliance-cli" api status)
    health=$("$bin/appliance-cli" api station_health)
    grep -q '"controller": *"answering"' <<<"$status" && grep -q 'radio table has no radio' <<<"$health" && break
    sleep 1
done
grep -o '"keying": *{[^}]*' <<<"$status" || true
grep -q '"controller": *"answering"' <<<"$status" || fail "the core does not report the controller as answering"
grep -q 'radio table has no radio' <<<"$health" || fail "the core does not report that there is no radio"
code=$(python3 -I -c 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:4101/").status)')
[[ $code == 200 ]] || fail "HTTP $code"
no_device_open
pass "the core and the web screen"

echo "== 4b. the idle CPU notice: no limits file, an invalid one, then one with invented limits"
limits=$HOME/.config/greybeard-ale/idle-cpu.json notice=$HOME/.local/state/greybeard-health/idle-cpu.json
systemctl --user is-active -q greybeard-health.timer || fail "the sample timer is not active"
grep -qxF "idle-cpu-file = $notice" "$HOME/.config/phoenix-nest-mars/appliance.conf" || fail "the core is not told"
[[ ! -e $limits ]] || fail "a limits file is there"
grep -q 'cannot be raised: there is no limits file' "$work/full.txt" || fail "the missing limits file was not said"
sample() { systemctl --user start greybeard-health.service || { journalctl --user -u greybeard-health -n 20; fail "the sample"; }; }
sample
grep -q '"process": *null' "$notice" || fail "a notice with no limits file"
mkdir -p "${limits%/*}"
echo '{}' >"$limits"
sample
grep -q '"process": *null' "$notice" || fail "a notice with an invalid limits file"
"$install" --stage 9 >"$work/badlimits.txt" || fail "the run with an invalid limits file"
grep -q 'cannot be raised: the limits file is not valid' "$work/badlimits.txt" || fail "the invalid limits file was not said"
printf '%s\n' '{"quiet_cpu_pct": 1, "excess_cpu_pct": 1, "process_cpu_pct": 40, "hold_s": 1, "clear_s": 600,' \
    ' "expected_units": [], "test_units": [], "controller_socket": "/run/gale-rx/control.sock"}' >"$limits"
yes >/dev/null &
busy=$!
sample
sleep 10
sample
kill "$busy"
grep -q '"process": *"yes"' "$notice" || { cat "$notice"; fail "the busy process is not named"; }
health=$("$bin/appliance-cli" api station_health 2>&1) || true  # a refusal is printed below
python3 -I -c 'import json, sys
def found(o):
    if isinstance(o, dict):
        return (o.get("idle_cpu") or {}).get("process") == "yes" or any(map(found, o.values()))
    return isinstance(o, list) and any(map(found, o))
sys.exit(not found(json.loads(sys.argv[1])))' "$health" ||
    { echo "$health"; cat "$notice"; date +%s; grep '^idle-cpu-file' "$HOME/.config/phoenix-nest-mars/appliance.conf"
      fail "the core does not show the notice"; }
"$install" --stage 9 >"$work/goodlimits.txt" || fail "the run with a limits file"
! grep -q 'cannot be raised' "$work/goodlimits.txt" || { cat "$work/goodlimits.txt"; fail "a reason was given"; }
rm "$limits"
pass "idle CPU notice"

echo "== 5. a second run changes nothing"
pid=$(systemctl --user show appliance-core -p MainPID --value)
rx_pid=$(systemctl show gale-rx -p MainPID --value)
conf_mark=$(stat -c '%s %Y' "$conf")
record_mark=$(sha256sum "$state/quiet.record")
snapshot >"$work/before"
"$install" | tee "$work/second.txt"
snapshot >"$work/after"
diff "$work/before" "$work/after" || fail "the second run changed something"
[[ $(systemctl --user show appliance-core -p MainPID --value) == "$pid" ]] || fail "the core was restarted"
[[ $(systemctl show gale-rx -p MainPID --value) == "$rx_pid" ]] || fail "the controller was restarted"
[[ $(stat -c '%s %Y' "$conf") == "$conf_mark" ]] || fail "gale-rx.conf changed"
grep -q 'Receiver .*(already there)' "$work/second.txt" || fail "stage 9 did work again"
[[ $(grep -c 'already there$' "$work/second.txt") == 7 ]] || fail "stages 1 to 6 and the call must be already there"
grep -q 'Radio .*controller runs, no radio connected (already there)' "$work/second.txt" || fail "stage 8 did work again"
[[ $(sha256sum "$state/quiet.record") == "$record_mark" ]] || fail "the second run changed the record"
desktop_is_off
pass "second run"

echo "== 5a. the undo after a full run, then off again"
"$install" --undo-quiet
desktop_state | diff "$work/desktop" - || fail "the undo did not restore the desktop"
kept
"$install" --quiet --stage 1
[[ ! -e $state/keep-desktop ]] || fail "--quiet left the choice"
desktop_is_off
! systemctl is-active -q display-manager.service || fail "the display manager runs"
pass "undo and again"
"$here/integration/scripts/test_receiver.sh" "$install" "$work" || fail "the receiver part"
# The first receiver adds the scan-lag settings, and the controller restarts once to read them.
grep -qxF 'defer-lag-s = 30' "$conf" || fail "no scan-lag setting"
grep -qxF "scanner-lag-file = /run/user/$(id -u)/ale-scan.lag.json" "$conf" || fail "no scan-lag file setting"
rx_pid=$(systemctl show gale-rx -p MainPID --value)

echo "== 6. a marked file in the data directory survives"
echo marked >"$data/marked-file"
mark=$(stat -c '%s %Y' "$data/marked-file")
"$install" >/dev/null
[[ $(stat -c '%s %Y' "$data/marked-file") == "$mark" && $(cat "$data/marked-file") == marked ]] ||
    fail "the marked file changed"
pass "marked file"

# A stand-in for the controller's recordings mover, and units that are not it.
prove_mover() {
    local args=(--private "$work" flush-buffer --keep "$work/invented.flac")
    mkdir -p "$work/mover"
    echo 'import time; time.sleep(300)' >"$work/mover/gale_rx.py"
    systemd-run --user --quiet --unit=gale-rx-mover --collect /usr/bin/python3 -I "$work/mover/gale_rx.py" "${args[@]}"
    "$install" --stage 10 | tee "$work/mover.txt" || fail "the lock check failed on the recordings mover"
    grep -q 'gale-rx-mover.service (user)' "$work/mover.txt" || fail "the mover is not reported"
    systemctl --user stop gale-rx-mover
    systemd-run --user --quiet --unit=gale-rx-mover --collect sleep 300
    if "$install" --stage 10; then fail "the lock check passed another command under the mover's name"; fi
    systemctl --user stop gale-rx-mover
    sudo systemd-run --quiet --unit=gale-rx-mover --collect /usr/bin/python3 -I "$work/mover/gale_rx.py" "${args[@]}"
    if "$install" --stage 10; then fail "the lock check passed a system unit of the mover's name"; fi
    sudo systemctl stop gale-rx-mover
    "$install" --stage 10 || fail "the lock check failed after the mover ended"
    args=(--private "$work" decode --no-ale "$work/invented.flac")
    systemd-run --user --quiet --unit=gale-rx-decode --collect /usr/bin/python3 -I "$work/mover/gale_rx.py" "${args[@]}"
    "$install" --stage 10 | tee "$work/decode.txt" || fail "the lock check failed on a decode"
    grep -q 'gale-rx-decode.service (user)' "$work/decode.txt" || fail "the decoder is not reported"
    systemctl --user stop gale-rx-decode
    systemd-run --user --quiet --unit=gale-rx-decode --collect /usr/bin/python3 -I "$work/mover/gale_rx.py" --private "$work" run
    if "$install" --stage 10; then fail "the lock check passed another command under the decoder's name"; fi
    systemctl --user stop gale-rx-decode
    sudo systemd-run --quiet --unit=gale-rx-decode --collect /usr/bin/python3 -I "$work/mover/gale_rx.py" "${args[@]}"
    if "$install" --stage 10; then fail "the lock check passed a system unit of the decoder's name"; fi
    sudo systemctl stop gale-rx-decode
}

echo "== 7. the lock check fails when a marker is present"
sudo mkdir -p /var/lib/gale-key
# Nothing was set up at the start: a marker that appears during the run fails it.
during() {  # during COMMAND: stage 10 with COMMAND run after the state at the start was read
    MARSCOM_TEST_AFTER_START=$1 "$install" --stage 10
}
marker=/var/lib/gale-key/DUMMY_LOAD_CONFIRMED
if during "sudo touch $marker"; then fail "the lock check passed a marker that appeared"; fi
# A station that was set up before the run passes it, a whole run too, and is not called locked.
"$install" | tee "$work/prepared.txt" || fail "a run on a prepared station failed"
grep -q 'set up to transmit before this run (steps confirmed: DUMMY_LOAD_CONFIRMED)' "$work/prepared.txt" ||
    fail "the prepared station was not said"
grep -q '10  Lock check .*transmit as before this run' "$work/prepared.txt" || fail "the result of stage 10"
! grep -qi 'is locked' "$work/prepared.txt" || fail "a prepared station was called locked"
if during "echo changed | sudo tee $marker >/dev/null"; then fail "the lock check passed a changed marker"; fi
if during "sudo touch /var/lib/gale-key/ON_AIR_ENABLED"; then fail "the lock check passed a second marker"; fi
sudo rm /var/lib/gale-key/ON_AIR_ENABLED
during "sudo rm $marker" || fail "the lock check failed a state that became tighter"
sudo rmdir /var/lib/gale-key
"$install" --stage 10 || fail "the lock check failed without a marker"
# Another keying unit, and a controller whose setting no longer says that it has no radio.
sudo systemd-run --quiet --unit=gale-key-test --collect sleep 300
if "$install" --stage 10; then fail "the lock check passed with a keying unit"; fi
sudo systemctl stop gale-key-test
cp "$conf" "$work/gale-rx.conf"
: >"$conf"
if "$install" --stage 10; then fail "the lock check passed a controller that is not set to no radio"; fi
cp "$work/gale-rx.conf" "$conf"
"$install" --stage 10 || fail "the lock check failed with the controller restored"
prove_mover
# A computer with a radio configured is not changed.
sudo sh -c 'echo "{}" >/etc/greybeard-ale/radios.json'
"$install" --stage 8 | tee "$work/radio.txt"
grep -q 'Radio .*a radio is configured: not changed' "$work/radio.txt" || fail "stage 8 did not leave a radio alone"
[[ $(systemctl show gale-rx -p MainPID --value) == "$rx_pid" ]] || fail "the controller was restarted"
sudo rm /etc/greybeard-ale/radios.json
pass "lock check"

# shellcheck source=/dev/null
. "$here/integration/scripts/test_install_kiosk.sh"

echo "== 7a. a station with a radio: gale-key may run, and only while it says that it is locked"
# A stand-in for gale-key's status; the radio table and the controller setting are a radio's.
cat >"$work/fake_key.py" <<'PY'
import os, socket, sys
s = socket.socket(socket.AF_UNIX)
s.bind("/run/gale-key/key.sock")
s.listen()
while True:
    c, _ = s.accept()
    c.recv(4096)
    with open(sys.argv[1], "rb") as f:
        c.sendall(f.read().strip() + b"\n")
    c.close()
PY
key_reply() {  # READY GRANTS ON_AIR
    printf '{"ok": true, "service": "gale-key", "keyed": false, "ready": %s, "grants": %s, "interlock": {"dummy_load": {"ok": false}, "ptt_line": {"ok": false}, "on_air": {"ok": %s}}}\n' "$@" >"$work/key.json"
}
row='{"radios": [{"radio": "a", "driver": "gale-rx", "transmit": true, "ptt": "PTT"}]}'
sudo sh -c "echo '${row/PTT/gale-key}' >/etc/greybeard-ale/radios.json"
sudo install -d -m 700 -o "$(id -un)" /run/gale-key
key_reply false '[]' false
sudo systemd-run --quiet --unit=gale-key --uid="$(id -un)" --collect /usr/bin/python3 -I "$work/fake_key.py" "$work/key.json"
for _ in {1..30}; do [[ -S /run/gale-key/key.sock ]] && break; sleep 1; done
"$install" --stage 10 | tee "$work/locked.txt" || fail "the lock check failed on a locked radio station"
grep -q 'Transmit is locked' "$work/locked.txt" || fail "the lock is not reported"
prove_mover
for bad in "true [] false" 'false [{"mode":"ale"}] false' "false [] true"; do
    read -r ready grants air <<<"$bad"
    key_reply "$ready" "$grants" "$air"
    cp "$work/key.json" "$work/bad.json"
    "$install" --stage 10 | tee "$work/set.txt" || fail "the lock check failed a station set up before the run: $bad"
    grep -q 'set up to transmit before this run' "$work/set.txt" || fail "not said: $bad"
    ! grep -q 'Transmit is locked' "$work/set.txt" || fail "called locked: $bad"
    key_reply false '[]' false
    cp "$work/key.json" "$work/good.json"
    if during "cp $work/bad.json $work/key.json"; then fail "the lock check passed what appeared during the run: $bad"; fi
    cp "$work/bad.json" "$work/key.json"
    during "cp $work/good.json $work/key.json" || fail "the lock check failed a state that became tighter: $bad"
done
key_reply false '[{"mode":"ale"}]' false
sed -i 's/"keyed": false/"keyed": true/' "$work/key.json"
if "$install" --stage 10; then fail "the lock check passed while gale-key keys"; fi
key_reply false '[]' false
sudo sh -c "echo '${row/PTT/draws-send}' >/etc/greybeard-ale/radios.json"
if "$install" --stage 10; then fail "the lock check passed a transmitter that gale-key does not key"; fi
sudo sh -c "echo '${row/PTT/gale-key}' >/etc/greybeard-ale/radios.json"
echo nonsense >"$work/key.json"
if "$install" --stage 10; then fail "the lock check passed a gale-key that does not answer"; fi
sudo systemctl stop gale-key
sudo rm -rf /run/gale-key /etc/greybeard-ale/radios.json
pass "lock check with a radio"

echo "== 7b. a controller with a radio serves the message core once core-unit is set"
# The radio table of a transmitter with no hardware behind it: the ports are not there.
cp "$conf" "$work/gale-rx.conf"
sudo install -D -m 644 "$here/examples/plans/radios.json" /etc/greybeard-ale/radios.json
sudo install -D -m 644 "$here/plans/radios/ft897d.json" /etc/greybeard-ale/radios/ft897d.json
stand_in_card CODEC
printf '%s\n' 'scu17-serial = TEST0000' 'preflight = no' >"$conf"
touch "$state/radio-side.done"
sis_log() { sudo journalctl -u gale-rx --since "$1" -o cat | grep -c "$2" || true; }
mark=$(date '+%Y-%m-%d %H:%M:%S')
sudo systemctl restart gale-rx
sleep 8
(($(sis_log "$mark" sis-refused) > 0)) ||
    { sudo journalctl -u gale-rx -n 40; fail "with no core-unit the core was not refused: this test proves nothing"; }
# The unit's start limit is used up, as after several runs of the script: its next restart must still run.
sudo systemctl reset-failed gale-rx 2>/dev/null || true
for _ in {1..5}; do sudo systemctl restart gale-rx || fail "the start limit is lower than this test takes it to be"; done
"$install" --stage 8 | tee "$work/coreunit.txt" || { sudo journalctl -u gale-rx -n 60; fail "the run failed"; }
grep -q 'core-unit is set' "$work/coreunit.txt" || fail "core-unit was not set"
grep -qx 'core-unit = appliance-core.service' "$conf" || fail "the line is not there"
rx_pid=$(systemctl show gale-rx -p MainPID --value)
new_log() { sudo journalctl -u gale-rx _PID="$rx_pid" -o cat | grep -c "$1" || true; }
for _ in {1..30}; do (($(new_log sis-connected) == 0)) || break; sleep 1; done
(($(new_log sis-connected) > 0)) || { sudo journalctl -u gale-rx -n 60; fail "the core was not accepted"; }
(($(new_log sis-refused) == 0)) || fail "the core is still refused"
"$install" --stage 8 >/dev/null || fail "the second run failed"
[[ $(systemctl show gale-rx -p MainPID --value) == "$rx_pid" ]] || fail "a second run restarted the controller"

echo "== 7c. a later run brings the program files of the radio side to this version"
tree=$HOME/.local/share/marscom-install/station
lib=$HOME/.local/lib/greybeard-ale/rx-sched
# As on a station whose stage 8 ran with an earlier version: a health check that does not know
# --recorder, and a health unit without it. One full run, as the operator does it.
health_unit=$HOME/.config/systemd/user/marscom-health.service
echo 'raise SystemExit("an earlier version")' >"$tree/tools/station_health.py"
# A stand-in for the scanner's unit: where it is, the health unit names the recorder.
scan_unit=$HOME/.config/systemd/user/ale-scan.service
mkdir -p "${scan_unit%/*}" "$HOME/greybeard-ale/local"
[[ ! -e $scan_unit ]] || fail "a scanner unit is there: this test would replace it"
printf '%s\n' '[Service]' 'ExecStart=/bin/true' >"$scan_unit"
[[ ! -f $health_unit ]] || sed -i 's/ --recorder [^ ]*//' "$health_unit"
systemctl --user daemon-reload
echo 'an earlier version' >"$state/radio.stamp"
mkdir -p "$lib"
echo '# an earlier version' >"$lib/gale_rx.py"
sudo install -D -m 755 /dev/null /usr/local/lib/greybeard-ale/gale_key.py
cp "$conf" "$work/conf.kept"
"$install" | tee "$work/refresh.txt" || { sudo journalctl -u gale-rx -n 60; fail "the run failed"; }
cmp "$here/tools/station_health.py" "$tree/tools/station_health.py" || fail "the tree was not updated"
grep -q -- '--recorder ale-engine.service' "$health_unit" ||
    fail "the health unit does not name the recorder"
systemctl --user start marscom-health.service || { journalctl --user -u marscom-health -n 30; fail "the health check failed"; }
cmp "$tree/tools/gale_rx.py" "$lib/gale_rx.py" || fail "the controller's copy was not updated"
cmp "$tree/tools/gale_key.py" /usr/local/lib/greybeard-ale/gale_key.py || fail "gale-key's copy was not updated"
grep -q 'gale-key: .* NOT restarted' "$work/refresh.txt" || fail "the restart of gale-key was not said"
! systemctl is-active -q gale-key || fail "gale-key was started"
# Stage 9 adds its lines for this USB transmitter; what was there stays as it was.
diff "$work/conf.kept" <(grep -vE '^(ale-link|audio-source|live-socket|s5066-node|s5066-air|appa-tx-spool) = ' "$conf") || fail "gale-rx.conf changed"
[[ $(systemctl show gale-rx -p MainPID --value) != "$rx_pid" ]] || fail "the controller was not restarted"
rx_pid=$(systemctl show gale-rx -p MainPID --value)
snapshot | grep -v '^/srv/' >"$work/before"  # the store: the live stream records from here on
"$install" --stage 8 >/dev/null || fail "the run after it failed"
snapshot | grep -v '^/srv/' >"$work/after"
diff "$work/before" "$work/after" || fail "the run after it changed something"
[[ $(systemctl show gale-rx -p MainPID --value) == "$rx_pid" ]] || fail "the run after it restarted the controller"
echo "== 7d. a transmitter on this computer by USB: ale-link, the RTP sender and the live decoders"
"$install" --stage 9 | tee "$work/live.txt" || { tail -n 60 "$state"/run-*.log; fail "the run failed"; }
for line in "ale-link = $lib/bin/ale-link" 'audio-source = rtp:239.192.85.9:5008:lo' 'live-socket = /run/gale-rx/live.sock'; do
    grep -qxF "$line" "$conf" || fail "not in gale-rx.conf: $line"
done
grep -qx 'core-unit = appliance-core.service' "$conf" || fail "a setting that was there is lost"
[[ $(stat -c %a "$conf") == 600 ]] || fail "gale-rx.conf's mode"
for u in gale-rtp-send gale-live-110a gale-live-110d; do
    systemctl is-enabled -q "$u" || fail "$u is not enabled"
done
arq_side /run/gale-appa-tx/spool.wav "$(python3 -I -c 'import json
print(next(r["radio"] for r in json.load(open("/etc/greybeard-ale/radios.json"))["radios"] if r.get("transmit")))')"
# The operator enables it: it runs, and the lock check passes it only while it is this script's unit.
sudo systemctl enable --now gale-appa-tx
sleep 10
systemctl is-active -q gale-appa-tx || { sudo journalctl -u gale-appa-tx -n 40; fail "the Appendix A transmitter"; }
"$install" --stage 10 || fail "the lock check failed with the Appendix A transmitter on a locked station"
sudo install -d /etc/systemd/system/gale-appa-tx.service.d
printf '[Service]\nNice=0\n' | sudo tee /etc/systemd/system/gale-appa-tx.service.d/x.conf >/dev/null
sudo systemctl daemon-reload
if "$install" --stage 10; then fail "the lock check passed a changed transmitter unit"; fi
sudo rm -rf /etc/systemd/system/gale-appa-tx.service.d
sudo systemctl daemon-reload
sudo systemctl disable --now gale-appa-tx
systemctl is-active -q gale-live-110a || { sudo journalctl -u gale-live-110a -n 40; fail "the live 110A decoder"; }
systemctl is-active -q gale-live-110d || { sudo journalctl -u gale-live-110d -n 40; fail "the live 110D decoder"; }
"$install" --stage 10 || fail "the lock check failed with the receive units"
sudo install -d /etc/systemd/system/gale-live-110d.service.d
printf '[Service]\nNice=0\n' | sudo tee /etc/systemd/system/gale-live-110d.service.d/x.conf >/dev/null
sudo systemctl daemon-reload
if "$install" --stage 10; then fail "the lock check passed a changed receive unit"; fi
sudo rm -rf /etc/systemd/system/gale-live-110d.service.d
sudo systemctl daemon-reload
# A burst as the radio's audio, sent by the sender's own program from a file in place of a card.
sudo systemctl stop gale-rtp-send
python3 -I "$here/integration/scripts/loopback_modems.py" "$work/live-burst" raw48 "$work/live.raw"
mark=$(date '+%Y-%m-%d %H:%M:%S')
python3 -I "$tree/tools/rtp_send.py" --group 239.192.85.9 --port 5008 --iface lo --input "$work/live.raw" --run-s 30 || true
for _ in {1..60}; do (($(sis_log "$mark" live-burst) == 0)) || break; sleep 1; done
(($(sis_log "$mark" live-burst) > 0)) ||
    { sudo journalctl -u gale-live-110a -u gale-rx -n 60; fail "the live decoder gave the controller no burst"; }
sudo journalctl -u gale-rx --since "$mark" -o cat | grep live-burst
pass "live decoder to the controller"
sleep 30  # the recording of that burst ends and is decoded
snapshot | grep -v '^/srv/' >"$work/before"
sudo systemctl start gale-rtp-send
rx_pid=$(systemctl show gale-rx -p MainPID --value)
live_pid=$(systemctl show gale-live-110a -p MainPID --value)
"$install" --stage 9 >/dev/null || fail "the run after it failed"
snapshot | grep -v '^/srv/' >"$work/after"
diff "$work/before" "$work/after" || fail "the run after it changed something"
[[ $(systemctl show gale-rx -p MainPID --value) == "$rx_pid" ]] || fail "the controller was restarted"
[[ $(systemctl show gale-live-110a -p MainPID --value) == "$live_pid" ]] || fail "the live decoder was restarted"
! systemctl is-active -q gale-key || fail "gale-key was started"
sudo systemctl disable --now gale-rtp-send gale-live-110a gale-live-110d
sudo rm /etc/systemd/system/gale-{rtp-send,live-110a,live-110d,appa-tx}.service
sudo systemctl daemon-reload
rm "$state/modems.radio" "$state/live.stamp" "$state/appa.stamp"
pass "receive chain of a USB transmitter"

sudo rm -rf /usr/local/lib/greybeard-ale
find "$lib" -maxdepth 1 -type f ! -name BUILD.json -delete  # the programs stay: stage 9 does not build them again
rm "$scan_unit"
systemctl --user daemon-reload
rm "$state/radio-side.done"  # stage 9 must not add the live units again
"$install" --stage 9 >/dev/null || fail "stage 9 failed without the stand-in scanner"
sudo rm -rf /etc/greybeard-ale/radios.json /etc/greybeard-ale/radios
cp "$work/gale-rx.conf" "$conf"
no_stand_in_card
sudo systemctl restart gale-rx
pass "core-unit"

make_values
prove_values

echo "== extra: refusals and the log"
mkdir "$work/a home"
if HOME="$work/a home" "$install" --dry-run; then fail "a home path with a space was accepted"; fi
mkdir "$work/otherhome" "$work/otherhome/.local" "$work/otherhome/.local/share" "$work/otherhome/.local/share/phoenix-nest-mars"
touch "$work/otherhome/.local/share/phoenix-nest-mars/records"
if HOME="$work/otherhome" "$install" --dry-run; then fail "unknown data was accepted"; fi
[[ -e $work/otherhome/.local/share/phoenix-nest-mars/records ]] || fail "unknown data was removed"
if grep -hE "TEST-A|TEST-B|$HOME" "$state"/run-*.log; then fail "the log holds a call or the home path"; fi
if grep -hoE '\b([0-9]{1,3}\.){3}[0-9]{1,3}\b' "$state"/run-*.log | grep -v '^127\.0\.0\.1$'; then
    fail "the log holds an address"
fi
pass "refusals and the log"
echo "ALL CHECKS PASSED"
