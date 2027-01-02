#!/bin/bash
# Runs the DRAWS helpers with no Pi, no hat and no radio (DRAWS_DRY_RUN=1).
# Checks: keying refused without the enable file, a WAV converts and the
# key/play/unkey sequence runs in order, an over-long WAV is refused before
# keying, the recorder writes an 8 kHz mono file, the port finder picks the
# port with audio; the upstream helpers draws-send and draws-pull through a
# fake ssh (copy verified before keying, keying refused without the enable
# file, only verified recordings deleted); draws-setfreq against a fake
# rigctld (only F, f, m sent, read-back checked, a frequency off the
# authorised channel list refused with exit 8); draws-chanload through the
# fake ssh (the list checked, copied, verified, installed whole); and
# (tests/findcat-test.py) the CAT finder, (tests/chanlist-test.py) the channel
# list, (tests/rtp-test.py) the RTP sender and receiver. Set TMPDIR first:
# every scratch file goes under it.
# Needs bash, sox, soxi, flock, setsid, awk, sha256sum, python3.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT

sed -e "s|^TX_ENABLE_FILE=.*|TX_ENABLE_FILE=$T/tx-enabled|" \
    -e "s|^TX_ENABLE_RADIO=.*|TX_ENABLE_RADIO=test-radio|" \
    -e "s|^TX_ENABLE_HOST=.*|TX_ENABLE_HOST=test-host|" \
    -e "s|^TX_ENABLE_OWNER=.*|TX_ENABLE_OWNER=$(id -un)|" \
    -e "s|^TX_SPOOL=.*|TX_SPOOL=$T/tx|" \
    -e "s|^RX_SPOOL=.*|RX_SPOOL=$T/rx|" \
    -e "s|^RX_FILE_SECONDS=.*|RX_FILE_SECONDS=2|" \
    -e "s|^TX_MAX_SECONDS=.*|TX_MAX_SECONDS=5|" \
    "$HERE/config/station.env" > "$T/station.env"
# The authorised channel list draws-setfreq reads (made-up dials).
printf '# test list\n1234560 TEST1 test-svc\n' > "$T/channels"
export DRAWS_ENV="$T/station.env" DRAWS_DRY_RUN=1 DRAWS_LOCK="$T/tx.lock" TMPDIR="$T" DRAWS_CHANNELS="$T/channels"

fail() { echo "FAIL: $*"; exit 1; }
# A current dummy-load interlock in the enable file (gale-key's format; the
# interlock rules are tests/interlock-test.sh's).
enable() {
    local now; now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    printf 'marker = DUMMY_LOAD_CONFIRMED\nradio = test-radio\nhost = test-host\ndate = %s\nwritten = %s\n' \
        "${now%%T*}" "$now" > "$T/tx-enabled"
    chmod 0644 "$T/tx-enabled"
}
pass() { echo "ok   $*"; }

# A stand-in burst: 2 s of 1800 Hz at 8 kHz mono, like gale-tx's format.
sox -q -n -r 8000 -c 1 -b 16 "$T/burst.wav" synth 2 sine 1800 vol 0.5
sox -q -n -r 8000 -c 1 -b 16 "$T/long.wav" synth 9 sine 1800 vol 0.5

# 1. Keying refused without the enable file.
if "$HERE/bin/draws-ptt" on 2>/dev/null; then fail "ptt on without enable file"; fi
pass "draws-ptt on refused without the enable file"
if "$HERE/bin/draws-txwav" "$T/burst.wav" 2>/dev/null; then fail "txwav without enable file"; fi
pass "draws-txwav refused without the enable file"

# 2. Unkey always allowed.
[[ "$("$HERE/bin/draws-ptt" off)" == "DRY: pinctrl set 12 op dl" ]] || fail "ptt off"
pass "draws-ptt off drives BCM12 low"

enable

# 3. Over-long WAV refused before keying.
out="$("$HERE/bin/draws-txwav" "$T/long.wav" 2>&1 || true)"
[[ "$out" == *"limit is 5s"* ]] || fail "long wav not refused: $out"
[[ "$out" != *"op dh"* ]] || fail "long wav keyed"
pass "over-long WAV refused, never keyed"

# 4. Normal send: key, play, unkey, in that order, then a JSON line.
out="$("$HERE/bin/draws-txwav" "$T/burst.wav")"
while IFS= read -r l; do echo "     $l"; done <<<"$out"
seq="$(echo "$out" | grep -v '"event":"tx"' | grep -n -E 'op dh|aplay|op dl' | cut -d: -f2- | sed -E 's/.*(op dh|aplay|op dl).*/\1/' | tr '\n' ' ')"
[[ "$seq" == "op dh aplay op dl " ]] || fail "sequence was: $seq"
echo "$out" | tail -1 | grep -q '"event":"tx"' || fail "no tx record"
echo "$out" | grep -q '(48000 Hz, 1 ch)' || fail "not converted to 48 kHz mono"
pass "key, play, unkey in order; tx record written"

# 4b. A second send straight after the first is not blocked by the watchdog.
"$HERE/bin/draws-txwav" "$T/burst.wav" >/dev/null || fail "back-to-back send refused"
pass "back-to-back sends allowed"
echo "$out" | tail -1 | grep -q '"player":"aplay"' || fail "dry run without a held player: not aplay: $(tail -1 <<<"$out")"
pass "a dry run without DRAWS_TXPLAY_SOCK plays with aplay, and the tx line says so"

# 4c. The held player (draws-txplay, on a simulated device): the file is handed over
# before PTT on, starts PTT_LEAD_MS after it by the device's queue, and the tx line
# carries when its first frame reached the DAC.
sed -i -e 's/^PTT_LEAD_MS=.*/PTT_LEAD_MS=100/' "$T/station.env"
DRAWS_TXPLAY_NULL=1 DRAWS_TXPLAY_SOCK="$T/txplay.sock" "$HERE/bin/draws-txplay" > "$T/txplay.log" 2>&1 &
TXPLAY_SRV=$!
trap 'kill "$TXPLAY_SRV" 2>/dev/null; rm -rf "$T"' EXIT
for _ in $(seq 50); do [[ -S "$T/txplay.sock" ]] && break; sleep 0.1; done
[[ -S "$T/txplay.sock" ]] || fail "draws-txplay made no socket: $(cat "$T/txplay.log")"
held() { DRAWS_TXPLAY_SOCK="$T/txplay.sock" "$HERE/bin/draws-txwav" "$@"; }
utc_ms() { python3 -I -c 'import datetime, sys; print(round(datetime.datetime.strptime(sys.argv[1], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=datetime.timezone.utc).timestamp() * 1000))' "$1"; }
out="$(held "$T/burst.wav" 2>"$T/held.err")"
while IFS= read -r l; do echo "     $l"; done <<<"$out"
seq="$(echo "$out" | grep -v '"event":"tx"' | grep -E 'op dh|held player|aplay|op dl' | sed -E 's/.*(op dh|held player|aplay|op dl).*/\1/' | tr '\n' ' ')"
[[ "$seq" == "op dh held player op dl " ]] || fail "held sequence was: $seq"
! grep -q "playing with aplay" "$T/held.err" || fail "held send fell back: $(cat "$T/held.err")"
rec="$(echo "$out" | tail -1)"
grep -q '"player":"held"' <<<"$rec" || fail "held: tx line: $rec"
on="$(sed -E 's/.*"ptt_on":"([^"]+)".*/\1/' <<<"$rec")"; ps="$(sed -E 's/.*"play_start":"([^"]+)".*/\1/' <<<"$rec")"
d=$(( $(utc_ms "$ps") - $(utc_ms "$on") ))
(( d >= 100 && d < 400 )) || fail "held: play start $d ms after PTT on (lead 100)"
po="$(sed -E 's/.*"ptt_order":"([^"]+)".*/\1/' <<<"$rec")"
[[ "$po" =~ ^[0-9-]+T ]] || fail "held: no ptt_order on the tx line: $rec"
(( $(utc_ms "$po") <= $(utc_ms "$on") )) || fail "held: ptt_order $po after ptt_on $on"
grep -q '"lead_ms":100,' <<<"$rec" || fail "held: the tx line does not carry lead_ms 100: $rec"
# PTT drops with the last sample (141B 5.3.5.2): ptt_off within 50 ms of play_start + audio_s (was ~PTT_TAIL_MS 100 + 20 later).
pf="$(sed -E 's/.*"ptt_off":"([^"]+)".*/\1/' <<<"$rec")"; as="$(sed -E 's/.*"audio_s":([0-9.]+),.*/\1/' <<<"$rec")"
late=$(( $(utc_ms "$pf") - $(utc_ms "$ps") - $(python3 -I -c 'import sys; print(round(float(sys.argv[1]) * 1000))' "$as") ))
(( late >= -20 && late < 50 )) || fail "held: PTT off $late ms after the audio's end (limit 50)"
pass "held: ptt_order $po taken before PTT is asked on, ptt_on $on once draws-ptt on returned, lead_ms 100 on the tx line"
grep -q '"event":"txplay-play","frames":96000,"lead_ms":100' "$T/txplay.log" || fail "held: the player did not play the 2 s whole: $(cat "$T/txplay.log")"
pass "held player: file handed over before PTT on, played whole, audio $d ms after PTT on (lead 100), play_start on the tx line"

# 4c'. The go? before PTT on (greybeard-ale#95), with the held player: asked after the file is handed over and
# before PTT on, so the lead (PTT on to audio) is the same as without it.
out="$(echo go | DRAWS_TXWAV_GO=1 held "$T/burst.wav" 2>"$T/held.err")"
grep -qx "draws-txwav: go?" <<<"$out" || fail "go: no go? asked: $out"
asked="$(grep -n -E 'go\?|op dh' <<<"$out" | cut -d: -f1 | tr '\n' ' ')"
[[ "$(grep -n 'go?' <<<"$out" | cut -d: -f1)" -lt "$(grep -n 'op dh' <<<"$out" | cut -d: -f1)" ]] || fail "go: asked after PTT on: $asked"
rec="$(echo "$out" | tail -1)"
ga="$(sed -E 's/.*"go_at":"([^"]+)".*/\1/' <<<"$rec")"; on="$(sed -E 's/.*"ptt_on":"([^"]+)".*/\1/' <<<"$rec")"
ps="$(sed -E 's/.*"play_start":"([^"]+)".*/\1/' <<<"$rec")"
[[ "$ga" =~ ^[0-9-]+T ]] || fail "go: no go_at on the tx line: $rec"
(( $(utc_ms "$ga") <= $(utc_ms "$on") )) || fail "go: go_at $ga after ptt_on $on"
dg=$(( $(utc_ms "$ps") - $(utc_ms "$on") ))
(( dg >= 100 && dg < 400 )) || fail "go: play start $dg ms after PTT on (lead 100)"
pass "go? asked and answered before PTT on (go_at $ga, ptt_on $on); audio $dg ms after PTT on, as without it ($d ms)"
rc=0; out="$(echo stop | DRAWS_TXWAV_GO=1 held "$T/burst.wav" 2>"$T/held.err")" || rc=$?
[[ $rc == 4 && "$out" != *"op dh"* ]] || fail "stop: rc=$rc $out"
grep -q "no go before PTT on" "$T/held.err" || fail "stop: why not said: $(cat "$T/held.err")"
pass "go? answered stop: exit 4, PTT never raised"
t0=$(date +%s%N); rc=0
out="$(DRAWS_TXWAV_GO=1 "$HERE/bin/draws-txwav" "$T/burst.wav" 2>"$T/held.err" < <(sleep 8))" || rc=$?
ms=$(( ($(date +%s%N) - t0) / 1000000 ))
[[ $rc == 4 && "$out" != *"op dh"* ]] || fail "no answer: rc=$rc $out"
(( ms < 4500 )) || fail "no answer: waited $ms ms (GO_WAIT_S is 2 s)"
pass "go? unanswered: exit 4 within GO_WAIT_S ($ms ms with the conversion), PTT never raised"

# 4d. No player: aplay, logged.
out="$(DRAWS_TXPLAY_SOCK="$T/no-such.sock" "$HERE/bin/draws-txwav" "$T/burst.wav" 2>"$T/held.err")"
grep -q '"player":"aplay"' <<<"$(tail -1 <<<"$out")" || fail "no player: tx line: $(tail -1 <<<"$out")"
grep -q "playing with aplay: no held player" "$T/held.err" || fail "no player: fallback not logged: $(cat "$T/held.err")"
pass "no held player: draws-txwav falls back to aplay and logs why"

# 4e. A busy player refuses; draws-txwav falls back before anything is keyed.
python3 -I -c 'import socket, sys, time; s = socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); time.sleep(4)' "$T/txplay.sock" &
busy=$!
sleep 0.3
out="$(held "$T/burst.wav" 2>"$T/held.err" || true)"
wait "$busy" || true
grep -q "playing with aplay: the held player did not take the file: busy" "$T/held.err" || fail "busy player: $(cat "$T/held.err")"
grep -q '"player":"aplay"' <<<"$(tail -1 <<<"$out")" || fail "busy player: tx line: $(tail -1 <<<"$out")"
pass "a busy held player refuses the file; draws-txwav plays with aplay and logs why"

# 4f. --ale-answer: PTT on skips draws-ptt's second check, only while the tx lock is held.
cat > "$T/fake-ptt-args" <<'FAKE'
#!/bin/bash
echo "$*" >> "$PTT_ARGS_LOG"
FAKE
chmod +x "$T/fake-ptt-args"
export PTT_ARGS_LOG="$T/ptt-args.log"
: > "$PTT_ARGS_LOG"
DRAWS_PTT="$T/fake-ptt-args" "$HERE/bin/draws-txwav" "$T/burst.wav" >/dev/null 2>&1
DRAWS_PTT="$T/fake-ptt-args" "$HERE/bin/draws-txwav" --ale-answer "$T/burst.wav" >/dev/null 2>&1
[[ "$(grep -c '^on$' "$PTT_ARGS_LOG")" == 1 && "$(grep -c '^on --checked$' "$PTT_ARGS_LOG")" == 1 ]] || fail "ptt args: $(cat "$PTT_ARGS_LOG")"
for bad in "--ale-answer" "--ale-answer --ale-answer $T/burst.wav" "--other $T/burst.wav"; do
    rc=0
    # shellcheck disable=SC2086  # word splitting is the point
    "$HERE/bin/draws-txwav" $bad >/dev/null 2>&1 || rc=$?
    [[ $rc == 2 ]] || fail "txwav took '$bad' (rc=$rc)"
done
rm -f "$T/tx-enabled"
if "$HERE/bin/draws-txwav" --ale-answer "$T/burst.wav" >/dev/null 2>&1; then fail "--ale-answer keyed without the enable file"; fi
if "$HERE/bin/draws-ptt" on --checked >/dev/null 2>&1; then fail "draws-ptt on --checked keyed with no transmission holding the lock"; fi
( exec 9>"$DRAWS_LOCK"; flock 9; sleep 2 ) &
sleep 0.3
out="$("$HERE/bin/draws-ptt" on --checked 2>&1 || true)"
wait $!
[[ "$out" == "DRY: pinctrl set 12 op dh" ]] || fail "draws-ptt on --checked under the lock: $out"
if "$HERE/bin/draws-ptt" on --checked extra >/dev/null 2>&1; then fail "draws-ptt on took an extra word"; fi
enable
pass "--ale-answer: draws-txwav still checks; draws-ptt on --checked skips its second check only while the tx lock is held; plain sends run both"

# 4g. draws-txwav killed (-9) while the held player plays: the client goes, the player
# drops the file; the watchdog still unkeys.
sox -q -n -r 8000 -c 1 -b 16 "$T/mid.wav" synth 3 sine 1800 vol 0.5
# shellcheck disable=SC2016  # the fake's own $1 and $PTT_LOG
printf '#!/bin/bash\necho "$1" >> "$PTT_LOG"\n' > "$T/fake-ptt"
chmod +x "$T/fake-ptt"
export PTT_LOG="$T/ptt.log"
: > "$PTT_LOG"
DRAWS_PTT="$T/fake-ptt" DRAWS_TXPLAY_SOCK="$T/txplay.sock" "$HERE/bin/draws-txwav" "$T/mid.wav" >/dev/null 2>&1 &
pid=$!
sleep 1.2
[[ "$(tail -1 "$PTT_LOG")" == on ]] || fail "held: not keyed before kill"
kill -9 "$pid"; wait "$pid" 2>/dev/null || true
for _ in $(seq 30); do grep -q '"event":"txplay-drop","why":"the client went away"' "$T/txplay.log" && break; sleep 0.1; done
grep -q '"event":"txplay-drop","why":"the client went away","frames":144000' "$T/txplay.log" || fail "held: the player did not drop the file: $(tail -3 "$T/txplay.log")"
sleep 4.5
[[ "$(tail -1 "$PTT_LOG")" == off ]] || fail "watchdog did not unkey after kill -9 of a held send"
pass "draws-txwav killed mid-burst: the held player drops the file, the watchdog unkeys"
kill "$TXPLAY_SRV"; wait "$TXPLAY_SRV" 2>/dev/null || true
grep -q '"event":"txplay-stop"' "$T/txplay.log" || fail "draws-txplay did not stop cleanly"
[[ ! -e "$T/txplay.sock" ]] || fail "draws-txplay left its socket"
pass "draws-txplay stops on TERM and removes its socket"

# 5. Recorder: one 2 s file, 8 kHz mono.
f="$("$HERE/bin/draws-rxrec" --once)"
[[ -f "$f" ]] || fail "no rx file"
[[ "$(soxi -r "$f")" == 8000 && "$(soxi -c "$f")" == 1 ]] || fail "rx file not 8 kHz mono"
pass "recorder wrote $(basename "$f") at 8 kHz mono"

# 6. Watchdog: kill -9 the sender while keyed; PTT must still drop at TX_MAX_SECONDS.
cat > "$T/fake-ptt" <<'FAKE'
#!/bin/bash
echo "$1" >> "$PTT_LOG"
FAKE
chmod +x "$T/fake-ptt"
export PTT_LOG="$T/ptt.log"
sed -i -e 's/^PTT_LEAD_MS=.*/PTT_LEAD_MS=4000/' -e 's/^TX_MAX_SECONDS=.*/TX_MAX_SECONDS=8/' "$T/station.env"
DRAWS_PTT="$T/fake-ptt" "$HERE/bin/draws-txwav" "$T/burst.wav" >/dev/null 2>&1 &
pid=$!
sleep 1
[[ "$(tail -1 "$PTT_LOG")" == on ]] || fail "not keyed before kill"
kill -9 "$pid"; wait "$pid" 2>/dev/null || true
sleep 8.5
[[ "$(tail -1 "$PTT_LOG")" == off ]] || fail "watchdog did not unkey after kill -9"
pass "watchdog unkeyed after the sender was killed"

# 7. Port finder: picks the port with audio, writes DRAWS_PORT, refuses a tie.
for side in right left; do
    DRAWS_FAKE_SIDE=$side FINDPORT_SECONDS=1 "$HERE/bin/draws-findport" --write "$T/station.env" >/dev/null
    grep -qx "DRAWS_PORT=$side" "$T/station.env" || fail "findport did not pick $side"
done
if DRAWS_FAKE_SIDE=none FINDPORT_SECONDS=1 "$HERE/bin/draws-findport" --write "$T/station.env" >/dev/null 2>&1; then
    fail "findport picked a port with no audio on either"
fi
grep -qx "DRAWS_PORT=left" "$T/station.env" || fail "findport changed DRAWS_PORT on a tie"
pass "port finder picks the port with audio, refuses when it cannot tell"

# 8. Right port: PTT follows DRAWS_PORT to BCM23.
sed -i 's/^DRAWS_PORT=.*/DRAWS_PORT=right/' "$T/station.env"
[[ "$("$HERE/bin/draws-ptt" off)" == "DRY: pinctrl set 23 op dl" ]] || fail "right port ptt pin"
pass "right port: PTT on BCM23"

# The upstream helpers (draws-send, draws-pull) reach the Pi through a fake
# ssh that runs the remote command here, in a shell of its own. The fake Pi's
# side always runs dry (DRAWS_DRY_RUN=1), so its draws-ptt prints the pinctrl
# line it would run: "op dh" in any output means something keyed.
sed -i -e 's/^PTT_LEAD_MS=.*/PTT_LEAD_MS=150/' -e 's/^TX_MAX_SECONDS=.*/TX_MAX_SECONDS=5/' "$T/station.env"
mkdir -p "$T/tx" "$T/rx" "$T/up"
cat > "$T/fake-ssh" <<'FAKE'
#!/bin/bash
# Drops ssh's options, logs the host and command, runs the command here.
while [[ "${1:-}" == -* ]]; do case "$1" in -o|-i) shift 2 ;; *) shift ;; esac; done
echo "$1 :: ${*:2}" >> "$SSH_LOG"; shift
export DRAWS_DRY_RUN=1
[[ -n "${FAKEBIN:-}" ]] && export PATH="$FAKEBIN:$PATH"
if [[ -n "${CORRUPT_TEE:-}" && "$*" == *"tee "* ]]; then
    head -c 10 | bash -c "$*"; exit
fi
if [[ -n "${CORRUPT_COPY:-}" && "$*" == *"head -c "* ]]; then
    { printf X; tail -c +2; } | bash -c "$*"; exit
fi
if [[ -n "${FAIL_SEND:-}" && "$*" == *"draws-txwav"* ]]; then
    cat >/dev/null
    echo draws-verified
    exit 255
fi
if [[ -n "${CORRUPT_CAT:-}" && "$*" == "cat -- "*"$CORRUPT_CAT" ]]; then
    bash -c "$*" | head -c 100; exit 0
fi
exec bash -c "$*"
FAKE
chmod +x "$T/fake-ssh"
cat > "$T/upstream.env" <<UP
DRAWS_PI_HOST=fake-pi
DRAWS_PI_SSH_OPTS="-i $T/fake-key -o HostKeyAlias=fake-alias"
PI_TX_SPOOL=$T/tx
PI_RX_SPOOL=$T/rx
PI_TXWAV=$HERE/bin/draws-txwav
LOCAL_RX_DIR=$T/up
UP
# A fake sudo for the fake Pi: drops -n; chown is logged, not run (no root here).
# mktemp's file is root's 0600 on the Pi: here it is made unreadable to this user, and only a
# tee or sha256sum run through this sudo can open it (its mode is put back after), so a
# redirect by the caller's own shell fails here as it does on the Pi.
mkdir -p "$T/fakebin" "$T/pi-etc"
cat > "$T/fakebin/sudo" <<'FAKE'
#!/bin/bash
[[ "${1:-}" == -n ]] && shift
echo "sudo $*" >> "$SSH_LOG"
case "$1" in
    chown) exit 0 ;;
    mktemp) f="$("$@")" || exit; chmod 000 "$f"; echo "$f"; exit 0 ;;
    tee|sha256sum)
        f="${*: -1}"; m="$(stat -c %a "$f")"; chmod u+rw "$f"
        "$@"; rc=$?; chmod "$m" "$f"; exit $rc ;;
esac
exec "$@"
FAKE
chmod +x "$T/fakebin/sudo"
echo "PI_CHANNELS=$T/pi-etc/channels" >> "$T/upstream.env"
export DRAWS_UPSTREAM_ENV="$T/upstream.env" SSH_LOG="$T/ssh.log"
: > "$SSH_LOG"
rm -f "$T/tx-enabled"

# 9. draws-send.
out="$("$HERE/bin/draws-send" "$T/burst.wav")"
[[ "$(grep -c '^DRY: ' <<<"$out")" == 1 ]] || fail "send dry run: $out"
[[ ! -s "$SSH_LOG" && -z "$(ls -A "$T/tx")" ]] || fail "send dry run reached the Pi"
grep -q "draws-txwav send-[0-9TZ]*-[0-9]*-burst.wav" <<<"$out" || fail "send dry run does not name the file: $out"
[[ "$(grep -c -- "-i $T/fake-key -o HostKeyAlias=fake-alias fake-pi" <<<"$out")" == 1 ]] || fail "send dry run does not use the settings file's ssh options: $out"
pass "draws-send dry run prints one ssh command and touches nothing"

rc=0; out="$(DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-send" "$T/burst.wav" 2>&1)" || rc=$?
[[ $rc == 3 && "$out" == *"keying is off"* && "$out" != *"op dh"* ]] || fail "send without the enable file: rc=$rc $out"
[[ -z "$(ls -A "$T/tx")" ]] || fail "send left a file in the spool: $(ls -A "$T/tx")"
pass "draws-send without the enable file: draws-txwav's refusal (exit 3) comes back, nothing keyed, spool empty"

enable
mv "$T/tx" "$T/tx-away"
rc=0; out="$(DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-send" "$T/burst.wav" 2>&1)" || rc=$?
mv "$T/tx-away" "$T/tx"
[[ $rc == 10 && "$out" == *"nothing was keyed"* && "$out" != *"op dh"* ]] || fail "copy failure: rc=$rc $out"
pass "draws-send with no spool: exit 10, never keyed"

: > "$SSH_LOG"
rc=0; out="$(CORRUPT_COPY=1 DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-send" "$T/burst.wav" 2>&1)" || rc=$?
[[ $(grep -c "^fake-pi :: " "$SSH_LOG") == 1 && "$out" != *draws-copy-end* ]] || fail "bad copy session or stamp"
[[ $rc == 10 && "$out" == *"does not match"* && "$out" != *"op dh"* ]] || fail "send with a bad copy: rc=$rc $out"
[[ -z "$(ls -A "$T/tx")" ]] || fail "bad copy left in the spool: $(ls -A "$T/tx")"
pass "draws-send with a copy that does not verify: exit 10, never keyed, copy deleted"

rc=0; out="$(FAIL_SEND=1 DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-send" "$T/burst.wav" 2>&1)" || rc=$?
[[ $rc == 11 && "$out" == *"MAY HAVE GONE OUT"* ]] || fail "send-stage ssh failure: rc=$rc $out"
pass "draws-send: ssh failing during the send order is exit 11 (may have keyed), not the copy stage's 10"

: > "$SSH_LOG"
out="$(DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-send" "$T/burst.wav")"
[[ $(grep -c "^fake-pi :: " "$SSH_LOG") == 1 && "$out" != *draws-verified* ]] || fail "send session or stdout"
seq="$(echo "$out" | grep -v '"event":"tx"' | grep -n -E 'op dh|aplay|op dl' | cut -d: -f2- | sed -E 's/.*(op dh|aplay|op dl).*/\1/' | tr '\n' ' ')"
[[ "$seq" == "op dh aplay op dl " ]] || fail "send sequence was: $seq"
echo "$out" | grep -q '"file":"send-[0-9TZ]*-[0-9]*-burst.wav"' || fail "send: no tx record for the sent file"
[[ -z "$(ls -A "$T/tx")" ]] || fail "sent file left in the spool"
pass "draws-send with the enable file: copied, verified, keyed, played, unkeyed by draws-txwav; spool empty"
: > "$SSH_LOG"
out="$(DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-send" --ale-answer "$T/burst.wav" 2>/dev/null)"
grep -q "draws-txwav --ale-answer send-[0-9TZ]*-[0-9]*-burst.wav" "$SSH_LOG" || fail "send --ale-answer: the order: $(cat "$SSH_LOG")"
[[ "$(grep -c -- --ale-answer "$SSH_LOG")" == 1 ]] || fail "send --ale-answer reached more than the send order"
echo "$out" | grep -q '"file":"send-[0-9TZ]*-[0-9]*-burst.wav"' || fail "send --ale-answer: no tx record"
out="$("$HERE/bin/draws-send" --ale-answer "$T/burst.wav")"
grep -q "draws-txwav --ale-answer send-" <<<"$out" || fail "send --ale-answer dry run: $out"
for bad in "--ale-answer" "--other $T/burst.wav" "--ale-answer --ale-answer $T/burst.wav"; do
    rc=0
    # shellcheck disable=SC2086  # word splitting is the point
    "$HERE/bin/draws-send" $bad >/dev/null 2>&1 || rc=$?
    [[ $rc == 2 ]] || fail "draws-send took '$bad' (rc=$rc)"
done
pass "draws-send --ale-answer: only the send order carries it, to draws-txwav; a bad option is exit 2"

# Capture both sides of the Pi conversion. The original send handed the
# entire input to draws-txwav. Use repeatable SoX dither only in this test.
mkdir "$T/capture"
cat > "$T/capture/sox" <<'FAKE'
#!/bin/bash
set -eu
cp -- "$2" "$TMPDIR/received.wav"
"$REAL_SOX" "$@"
cp -- "${11}" "$TMPDIR/converted.wav"
FAKE
chmod +x "$T/capture/sox"
sox -q "$T/burst.wav" -r 48000 -c 1 -b 16 "$T/native.wav"
for wav in "$T/native.wav" "$T/burst.wav"; do
    rm -f "$T/received.wav" "$T/converted.wav"
    sox -R -q "$wav" -r 48000 -c 1 -b 16 -e signed-integer "$T/reference.wav" rate -v 48000
    SOX_OPTS=-R REAL_SOX="$(command -v sox)" FAKEBIN="$T/capture" DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" \
        "$HERE/bin/draws-send" --ale-answer "$wav" >/dev/null 2>"$T/send.err"
    [[ $(grep -c draws-copy-end "$T/send.err") == 1 ]] || fail "copy stamp count"
    grep -Exq 'draws-copy-end [0-9]{10}\.[0-9]{6}' "$T/send.err" || fail "bad copy stamp"
    cmp "$wav" "$T/received.wav" || fail "changed spool bytes for $wav"
    cmp "$T/reference.wav" "$T/converted.wav" || fail "changed conversion for $wav"
done
pass "draws-send: identical input and converted WAV bytes at 48 and 8 kHz"

# 9b. The go file (greybeard-ale#95): with DRAWS_SEND_GO, draws-send has draws-txwav ask go? just before PTT on and
# answers go only while that file is there. Its other output passes through; the go? line does not.
: > "$SSH_LOG"
touch "$T/go"
out="$(DRAWS_SEND_GO="$T/go" DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-send" --ale-answer "$T/burst.wav")"
[[ $(grep -c "^fake-pi :: " "$SSH_LOG") == 1 ]] || fail "go session count"
grep -q "DRAWS_TXWAV_GO=1 .*draws-txwav --ale-answer send-" "$SSH_LOG" || fail "send go: the order: $(cat "$SSH_LOG")"
seq="$(echo "$out" | grep -v '"event":"tx"' | grep -E 'op dh|aplay|op dl' | sed -E 's/.*(op dh|aplay|op dl).*/\1/' | tr '\n' ' ')"
[[ "$seq" == "op dh aplay op dl " ]] || fail "send go: sequence was: $seq"
! grep -q "go?" <<<"$out" || fail "send go: the go? line was passed on: $out"
echo "$out" | tail -1 | grep -q '"go_at":"' || fail "send go: no go_at on the tx line: $(tail -1 <<<"$out")"
[[ -z "$(ls -A "$T/tx")" ]] || fail "send go: spool not empty"
pass "draws-send with its go file there: go? answered go, keyed, the tx line passed on with go_at"
rm -f "$T/go"
rc=0; out="$(DRAWS_SEND_GO="$T/go" DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-send" --ale-answer "$T/burst.wav" 2>&1)" || rc=$?
[[ $rc == 4 && "$out" != *"op dh"* && "$out" == *"no go before PTT on"* ]] || fail "send no go: rc=$rc $out"
[[ -z "$(ls -A "$T/tx")" ]] || fail "send no go: spool not empty: $(ls -A "$T/tx")"
pass "draws-send with its go file gone: go? answered stop, exit 4, never keyed, spool empty"
: > "$SSH_LOG"
DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-send" "$T/burst.wav" >/dev/null 2>&1
! grep -q DRAWS_TXWAV_GO "$SSH_LOG" || fail "send without a go file asked for go?: $(cat "$SSH_LOG")"
pass "draws-send without DRAWS_SEND_GO: no go? asked, as before"

# 9c. The timed go (greybeard-ale: a radio head's prepared RLSU reply): with DRAWS_SEND_GO_WAIT=1 as well, draws-send
# holds its answer to go? until the go file's first line is go. A stop line, the file gone, or GO_HOLD_S (1.5 s,
# under draws-txwav's GO_WAIT_S of 2 s) without a go is stop: exit 4, never keyed.
ms_now() { date +%s%3N; }
timed() {  # timed CONTENT [after_ms ACTION]: the go file holds CONTENT; ACTION (go, stop or gone) after_ms later
    printf '%s\n' "$1" > "$T/go"
    if [[ -n "${2:-}" ]]; then
        ( sleep "$(awk -v m="$2" 'BEGIN { printf "%.3f", m / 1000 }')"
          case "$3" in
              gone) rm -f "$T/go" ;;
              *) printf '%s\n' "$3" > "$T/go.new"; mv -f "$T/go.new" "$T/go" ;;
          esac ) &
    fi
    t0="$(ms_now)"; rc=0
    out="$(DRAWS_SEND_GO="$T/go" DRAWS_SEND_GO_WAIT=1 DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" \
        "$HERE/bin/draws-send" --ale-answer "$T/burst.wav" 2>&1)" || rc=$?
    took=$(( $(ms_now) - t0 ))
    wait
}
timed wait 600 go
[[ $rc == 0 && "$out" == *"op dh"* ]] || fail "timed go: not keyed: rc=$rc $out"
(( took >= 600 )) || fail "timed go: keyed $took ms after the order, before the go line was written at 600 ms"
! grep -q "go?" <<<"$out" || fail "timed go: the go? line was passed on: $out"
[[ -z "$(ls -A "$T/tx")" ]] || fail "timed go: spool not empty"
pass "draws-send timed go: go? held while the file said wait, keyed once it said go ($took ms)"
timed wait 600 stop
[[ $rc == 4 && "$out" != *"op dh"* && "$out" == *"no go before PTT on (stop)"* ]] || fail "timed stop: rc=$rc $out"
(( took >= 600 )) || fail "timed stop: answered at $took ms, before the stop line was written at 600 ms"
pass "draws-send timed go: a stop line is stop, exit 4, never keyed"
timed wait 600 gone
[[ $rc == 4 && "$out" != *"op dh"* && "$out" == *"no go before PTT on (stop)"* ]] || fail "timed gone: rc=$rc $out"
pass "draws-send timed go: the go file removed while held is stop, exit 4, never keyed"
timed wait
[[ $rc == 4 && "$out" != *"op dh"* && "$out" == *"no go before PTT on (stop)"* ]] || fail "timed hold: rc=$rc $out"
[[ -z "$(ls -A "$T/tx")" ]] || fail "timed hold: spool not empty: $(ls -A "$T/tx")"
pass "draws-send timed go: no go within GO_HOLD_S is draws-send's own stop ($took ms), exit 4, never keyed"
: > "$SSH_LOG"; rc=0
DRAWS_SEND_GO_WAIT=1 DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-send" "$T/burst.wav" >/dev/null 2>&1 || rc=$?
[[ $rc == 2 && ! -s "$SSH_LOG" ]] || fail "timed go without a go file: rc=$rc, ssh: $(cat "$SSH_LOG")"
pass "draws-send: DRAWS_SEND_GO_WAIT without DRAWS_SEND_GO is exit 2, nothing sent"
rm -f "$T/go"
rm -f "$T/tx-enabled"

# 10. draws-pull.
: > "$SSH_LOG"
# The dry-run recorder is faster than real time; names are to the second.
a="$("$HERE/bin/draws-rxrec" --once)"; sleep 1.1; b="$("$HERE/bin/draws-rxrec" --once)"
[[ "$a" != "$b" ]] || fail "two recordings got one name"
touch "$T/rx/.rx-20000101T000000Z.part.wav" "$T/rx/rx-not-a-recording.wav"
out="$("$HERE/bin/draws-pull")"
[[ "$(grep -c '^DRY: ' <<<"$out")" == 3 && ! -s "$SSH_LOG" ]] || fail "pull dry run: $out"
[[ -f "$a" && -f "$b" && -z "$(ls -A "$T/up")" ]] || fail "pull dry run moved files"
pass "draws-pull dry run prints its ssh steps and moves nothing"

rc=0; out="$(CORRUPT_CAT="$(basename "$b")" DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-pull" 2>&1)" || rc=$?
[[ $rc == 1 && ! -e "$a" && -f "$b" ]] || fail "pull with one bad copy: rc=$rc $out"
[[ -f "$T/up/$(basename "$a")" && ! -e "$T/up/$(basename "$b")" ]] || fail "pull: wrong files upstream: $(ls -A "$T/up")"
[[ -z "$(ls -A "$T/up" | grep -F .part)" ]] || fail "pull left a .part file upstream"
pass "draws-pull: the verified file moved and left the Pi; the bad copy stayed on the Pi (exit 1)"

out="$(DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-pull" 2>&1)"
[[ ! -e "$b" && -f "$T/up/$(basename "$b")" ]] || fail "pull second run: $out"
[[ -e "$T/rx/.rx-20000101T000000Z.part.wav" && -e "$T/rx/rx-not-a-recording.wav" ]] || fail "pull took a file that is not a finished recording"
[[ "$(soxi -r "$T/up/$(basename "$b")")" == 8000 ]] || fail "pulled file is not the 8 kHz recording"
grep -q "rm -f -- .*$(basename "$a")" "$SSH_LOG" || fail "pull did not delete what it copied"
if grep -q "rm -f -- .*rx-not-a-recording" "$SSH_LOG"; then fail "pull deleted a file it did not copy"; fi
pass "draws-pull: next run takes the rest; a file being written and a stray name are left alone"

# 11. draws-setfreq. Never keys, never sets the mode, refuses a bad read-back.
out="$("$HERE/bin/draws-setfreq" 1234560)"
[[ "$out" == $'DRY: pinctrl get 23 (must read lo)\nDRY: rigctld 127.0.0.1:4532 <- F 1234560\nDRY: rigctld 127.0.0.1:4532 <- f\nDRY: rigctld 127.0.0.1:4532 <- m' ]] || fail "setfreq dry run: $out"
pass "draws-setfreq dry run: reads the port's PTT pin (BCM23, right), then F, f, m and nothing else"
for bad in 1234565 12.3456 -10 0 "1234560 USB"; do
    # shellcheck disable=SC2086  # the last case is two words on purpose
    if "$HERE/bin/draws-setfreq" $bad 2>/dev/null >/dev/null; then fail "setfreq took '$bad'"; fi
done
pass "draws-setfreq takes only a whole number of Hz on a 10 Hz step"

fake_rig() {  # fake_rig NAME [ENV=VALUE...]: start a fake rigctld, set port_NAME
    local n="$1"; shift
    env "$@" python3 -I "$HERE/tests/fake-rigctld.py" "$T/rig-$n.port" "$T/rig.log" &
    FAKES+=("$!")
    for _ in $(seq 50); do [[ -s "$T/rig-$n.port" ]] && break; sleep 0.1; done
    printf -v "port_$n" '%s' "$(cat "$T/rig-$n.port")"
}
FAKES=()
trap 'kill "${FAKES[@]}" 2>/dev/null; rm -rf "$T"' EXIT
fake_rig good; fake_rig usb FAKE_MODE=USB; fake_rig off FAKE_OFFSET=10
export DRAWS_READBACK_WAIT=0
# A fake pinctrl: prints a line in pinctrl get's format with PTT_LEVEL.
cat > "$T/fake-pinctrl" <<'FAKE'
#!/bin/bash
[[ "$1" == get ]] || { echo "fake-pinctrl: only get" >&2; exit 9; }
echo "$1 $2" >> "$PINCTRL_LOG"
case "${PTT_LEVEL:-lo}" in
    garbage) echo "nonsense" ;;
    fail) exit 1 ;;
    *) printf '%2d: op dl pd | %s // GPIO%d = output\n' "$2" "${PTT_LEVEL:-lo}" "$2" ;;
esac
FAKE
chmod +x "$T/fake-pinctrl"
export DRAWS_PINCTRL="$T/fake-pinctrl" PINCTRL_LOG="$T/pinctrl.log"
# shellcheck disable=SC2154  # port_* are set by fake_rig
{
out="$(DRAWS_DRY_RUN=0 DRAWS_RIGCTLD_PORT=$port_good "$HERE/bin/draws-setfreq" 1234560)"
[[ "$out" == '{"event":"freq","set_hz":1234560,"read_hz":1234560,"mode":"PKTUSB","ok":true}' ]] || fail "setfreq good: $out"
rc=0; DRAWS_DRY_RUN=0 DRAWS_RIGCTLD_PORT=$port_usb "$HERE/bin/draws-setfreq" 1234560 >/dev/null 2>&1 || rc=$?
[[ $rc == 5 ]] || fail "setfreq accepted mode USB (rc=$rc)"
rc=0; DRAWS_DRY_RUN=0 DRAWS_RIGCTLD_PORT=$port_off "$HERE/bin/draws-setfreq" 1234560 >/dev/null 2>&1 || rc=$?
[[ $rc == 4 ]] || fail "setfreq accepted a read-back 10 Hz off (rc=$rc)"
( exec 9>"$DRAWS_LOCK"; flock 9; sleep 2 ) &
sleep 0.3
rc=0; DRAWS_DRY_RUN=0 DRAWS_RIGCTLD_PORT=$port_good "$HERE/bin/draws-setfreq" 1234560 >/dev/null 2>&1 || rc=$?
wait $!
[[ $rc == 6 ]] || fail "setfreq ran during a transmission (rc=$rc)"
before="$(wc -l < "$T/rig.log")"
for lvl in hi garbage fail; do
    rc=0; out="$(PTT_LEVEL=$lvl DRAWS_DRY_RUN=0 DRAWS_RIGCTLD_PORT=$port_good "$HERE/bin/draws-setfreq" 1234560 2>&1)" || rc=$?
    [[ $rc == 7 ]] || fail "setfreq with the PTT line '$lvl': rc=$rc $out"
done
[[ "$(wc -l < "$T/rig.log")" == "$before" ]] || fail "setfreq talked to rigctld with the PTT line not low"
[[ "$(sort -u "$PINCTRL_LOG")" == "get 23" ]] || fail "setfreq ran pinctrl other than 'get 23': $(sort -u "$PINCTRL_LOG")"
}
LC_ALL=C sort -u "$T/rig.log" | tr '\n' ' ' | grep -qx 'F 1234560 f m ' || fail "rigctld got something else: $(LC_ALL=C sort -u "$T/rig.log" | tr '\n' ' ')"
pass "draws-setfreq: read-back checked (wrong mode exit 5, wrong frequency exit 4), refused during a transmission (exit 6); rigctld only ever got F, f and m"
pass "draws-setfreq: refused with the PTT line high or unreadable (exit 7), before rigctld; pinctrl only ever ran 'get 23'"

# 11b. The authorised channel list: off the list, or no list, is exit 8 before anything else.
before="$(wc -l < "$T/rig.log")"; : > "$PINCTRL_LOG"
rc=0; out="$(DRAWS_DRY_RUN=0 DRAWS_RIGCTLD_PORT=$port_good "$HERE/bin/draws-setfreq" 1234570 2>&1)" || rc=$?
[[ $rc == 8 && "$out" == *"not on the authorised channel list"* && "$out" != *1234570* ]] || fail "setfreq off the list: rc=$rc $out"
rc=0; out="$(DRAWS_CHANNELS="$T/no-such-list" DRAWS_DRY_RUN=0 DRAWS_RIGCTLD_PORT=$port_good "$HERE/bin/draws-setfreq" 1234560 2>&1)" || rc=$?
[[ $rc == 8 && "$out" == *"missing or unreadable"* ]] || fail "setfreq with no list: rc=$rc $out"
rc=0; out="$(DRAWS_DRY_RUN=1 DRAWS_CHANNELS="$T/no-such-list" "$HERE/bin/draws-setfreq" 1234560 2>&1)" || rc=$?
[[ $rc == 8 && "$out" != *DRY* ]] || fail "setfreq dry run with no list: rc=$rc $out"
[[ "$(wc -l < "$T/rig.log")" == "$before" && ! -s "$PINCTRL_LOG" ]] || fail "setfreq talked to rigctld or pinctrl for a frequency off the list"
pass "draws-setfreq: a frequency off the authorised list, or no list, is exit 8, before pinctrl and rigctld, with no frequency in the message"

# The ALLOWED guard: loaded as a module, its rigctld client refuses any command
# outside F, f and m before anything is sent.
before="$(wc -l < "$T/rig.log")"
DRAWS_RIGCTLD_PORT=$port_good python3 -I - "$HERE/bin/draws-setfreq" <<'PY' || fail "ALLOWED guard"
import importlib.machinery, importlib.util, sys
loader = importlib.machinery.SourceFileLoader("setfreq", sys.argv[1])
spec = importlib.util.spec_from_loader("setfreq", loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)
rig = m.Rigctld()
for cmd, arg in (("T", 1), ("M", "USB 0"), ("w", r"\0xBE"), ("\\set_conf", None)):
    try:
        rig.ask(cmd, arg)
    except RuntimeError:
        continue
    sys.exit(f"ask({cmd!r}) was not refused")
rig.close()
PY
[[ "$(wc -l < "$T/rig.log")" == "$before" ]] || fail "a refused command reached rigctld"
pass "draws-setfreq's ALLOWED guard refuses T, M, w and set_conf before anything reaches rigctld"

# 11c. draws-chanload: the list is checked here, copied, verified and installed whole.
: > "$SSH_LOG"
export FAKEBIN="$T/fakebin"
printf '1234560 TEST1 test-svc\n1234570 TEST2 test-svc\n' > "$T/list-good"
out="$("$HERE/bin/draws-chanload" "$T/list-good")"
[[ "$(grep -c '^DRY: ' <<<"$out")" == 3 && ! -s "$SSH_LOG" && ! -e "$T/pi-etc/channels" ]] || fail "chanload dry run: $out"
for bad in '1234565 TEST1 s' '1234560 TEST1' 'x TEST1 s' '# only a comment'; do
    printf '%s\n' "$bad" > "$T/list-bad"
    rc=0; DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-chanload" "$T/list-bad" >/dev/null 2>&1 || rc=$?
    [[ $rc == 2 ]] || fail "chanload took a bad list '$bad' (rc=$rc)"
done
[[ ! -s "$SSH_LOG" ]] || fail "chanload reached the Pi with a bad list"
rc=0; out="$(CORRUPT_TEE=1 DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-chanload" "$T/list-good" 2>&1)" || rc=$?
[[ $rc == 1 && "$out" == *"does not match"* && ! -e "$T/pi-etc/channels" ]] || fail "chanload with a bad copy: rc=$rc $out"
[[ -z "$(ls -A "$T/pi-etc")" ]] || fail "chanload left its temporary file: $(ls -A "$T/pi-etc")"
out="$(DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-chanload" - < "$T/list-good")"
cmp -s "$T/list-good" "$T/pi-etc/channels" || fail "chanload: the Pi's list is not the list sent"
[[ "$out" == "installed 2 channel(s) as fake-pi:$T/pi-etc/channels (root:audio 0640, sha256 "* && "$out" != *1234560* ]] || fail "chanload: $out"
{ grep -q "sudo chown root:audio" "$SSH_LOG" && grep -q "sudo chmod 0640" "$SSH_LOG"; } || fail "chanload did not set owner and mode"
[[ "$(stat -c %a "$T/pi-etc/channels")" == 640 ]] || fail "chanload: list mode $(stat -c %a "$T/pi-etc/channels")"
DRAWS_CHANNELS="$T/pi-etc/channels" "$HERE/bin/draws-setfreq" 1234570 >/dev/null || fail "setfreq does not take the installed list"
unset FAKEBIN
pass "draws-chanload: refuses a bad or empty list before ssh, keeps the Pi's list on a bad copy, installs a verified list whole (0640) that draws-setfreq takes, prints no frequency"

# 12. No new helper keys without the enable file, and none keys by itself.
[[ ! -e "$T/tx-enabled" ]] || fail "enable file left over"
if grep -n -E 'draws-ptt|pinctrl|aplay' "$HERE/bin/draws-send" "$HERE/bin/draws-pull" "$HERE/bin/draws-chanload"; then
    fail "an upstream helper touches PTT or audio itself"
fi
# draws-setfreq reads the PTT line and nothing more: one pinctrl call, "get".
if grep -n -E 'draws-ptt|aplay|pinctrl set|"set"' "$HERE/bin/draws-setfreq"; then
    fail "draws-setfreq can drive PTT or audio"
fi
[[ "$(grep -c 'subprocess.run(\[PINCTRL, "get", pin\]' "$HERE/bin/draws-setfreq")" == 1 && "$(grep -c 'subprocess' "$HERE/bin/draws-setfreq")" == 3 ]] || fail "draws-setfreq runs something other than pinctrl get"

all="$(DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-send" "$T/burst.wav" 2>&1 || true)
$(DRAWS_DRY_RUN=0 DRAWS_SSH="$T/fake-ssh" "$HERE/bin/draws-pull" 2>&1 || true)
$(DRAWS_DRY_RUN=0 DRAWS_RIGCTLD_PORT=$port_good "$HERE/bin/draws-setfreq" 1234560 2>&1 || true)"
[[ "$all" != *"op dh"* ]] || fail "something keyed without the enable file: $all"
pass "no new helper drives PTT or audio (draws-setfreq only reads the line), and none keys without the enable file"

# The RTP program is receive only: no PTT, no CAT, no playback to the DRAWS.
if grep -n -E 'draws-ptt|pinctrl|rigctl|4532|draws_left_tx|draws_right_tx|tx-enabled' "$HERE/bin/draws-rtp"; then
    fail "draws-rtp touches PTT, CAT or the transmit path"
fi
pass "draws-rtp names no PTT, CAT or transmit device"
# The held player plays and nothing more: no PTT, no CAT, no DUMMY LOAD check of its own.
if grep -n -E 'draws-ptt|pinctrl|rigctl|4532|tx-enabled|TX_ENABLE' "$HERE/bin/draws-txplay"; then
    fail "draws-txplay touches PTT, CAT or the DUMMY LOAD attestation"
fi
pass "draws-txplay names no PTT, CAT or DUMMY LOAD attestation"

# 13. CAT finder (pseudo-terminals as fake ports).
if ! python3 -I "$HERE/tests/findcat-test.py" | sed 's/^/     /'; then fail "findcat tests"; fi
pass "CAT finder tests"

# 14. The authorised channel list, and the RTP sender and receiver.
if ! python3 -I -B "$HERE/tests/chanlist-test.py" 2>&1 | sed 's/^/     /'; then fail "channel list tests"; fi
pass "channel list tests"
if ! python3 -I -B "$HERE/tests/rtp-test.py" 2>&1 | sed 's/^/     /'; then fail "RTP tests"; fi
pass "RTP tests"

echo "all dry-run checks passed"
