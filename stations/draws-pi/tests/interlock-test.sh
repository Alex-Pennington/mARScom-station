#!/bin/bash
# The dummy-load interlock in draws-txwav and draws-ptt (gale-key's
# check_interlock rules, less the time checks: the interlock does not expire
# by time, greybeard-ale ROADMAP section 4.1 rule 8). Drives `draws-txwav
# --check` with made-up interlock files; draws-txwav's keying path with bad
# files, through a fake draws-ptt that fails the test if it is ever called; and
# draws-ptt on and off, through a fake pinctrl on PATH that only logs. Nothing
# keys: no audio device and no GPIO is opened. Set TMPDIR first: every scratch
# file goes under it. INTERLOCK_TEST_BIN runs another copy of bin/ (the
# mutation check). Needs bash, python3, date (GNU).
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN="${INTERLOCK_TEST_BIN:-$HERE/bin}"
TXWAV="$BIN/draws-txwav"
PTT_BIN="$BIN/draws-ptt"
T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT

ME="$(id -un)"
F="$T/tx-enabled"
sed -e "s|^TX_ENABLE_FILE=.*|TX_ENABLE_FILE=$F|" \
    -e "s|^TX_ENABLE_RADIO=.*|TX_ENABLE_RADIO=test-radio|" \
    -e "s|^TX_ENABLE_HOST=.*|TX_ENABLE_HOST=test-host|" \
    -e "s|^TX_ENABLE_OWNER=.*|TX_ENABLE_OWNER=$ME|" \
    "$HERE/config/station.env" > "$T/station.env"
cp "$T/station.env" "$T/station.env.good"
# The fake PTT for draws-txwav: any call at all is a failure.
printf '#!/bin/bash\necho "$*" >> "%s/ptt.log"\nexit 1\n' "$T" > "$T/fake-ptt"
chmod +x "$T/fake-ptt"
export DRAWS_ENV="$T/station.env" DRAWS_PTT="$T/fake-ptt" DRAWS_DRY_RUN=1 \
    DRAWS_LOCK="$T/tx.lock" TMPDIR="$T"

n_ok=0
fail() { echo "FAIL: $*"; exit 1; }
pass() { echo "ok   $*"; n_ok=$((n_ok + 1)); }

# write DATE WRITTEN [EXTRA LINE...]: an interlock file, mode 0644. An empty
# DATE or WRITTEN leaves that line out.
write() {
    local d="$1" w="$2"; shift 2
    { echo "marker = DUMMY_LOAD_CONFIRMED"; echo "radio = test-radio"; echo "host = test-host"
      [[ -n "$d" ]] && echo "date = $d"
      [[ -n "$w" ]] && echo "written = $w"
      for l in "$@"; do echo "$l"; done; } > "$F"
    chmod 0644 "$F"
}
# at STAMP: write a file whose date and written are STAMP (date -u -d syntax).
at() { local w; w="$(date -u -d "$1" +%Y-%m-%dT%H:%M:%SZ)"; write "${w%%T*}" "$w"; }
holds() {
    local out rc=0; out="$("$TXWAV" --check 2>&1)" || rc=$?
    [[ $rc == 0 ]] || fail "$1: refused (rc=$rc): $out"
    pass "$1"
}
refused() {
    local out rc=0; out="$("$TXWAV" --check 2>&1)" || rc=$?
    [[ $rc == 3 ]] || fail "$2: rc=$rc, not 3: $out"
    [[ "$out" == *"keying is off"*"$1"* ]] || fail "$2: reason not '$1': $out"
    pass "$2 (refused: $1)"
}

# Holds, whatever the clock says: no expiry by time.
cp "$HERE/tests/interlock-fixture.txt" "$F"; chmod 0644 "$F"
holds "the fixture (gale-key's interlock_text plus attested and by)"
at now;              holds "fresh"
at "-61 min";        holds "61 min old (no 1 h limit)"
at "-1 day";         holds "yesterday's (no UTC-day limit)"
at "-30 days";       holds "30 days old"
at "+1 day";         holds "dated tomorrow (no future-skew limit)"

# Refused: absent, malformed, or not believed.
rm -f "$F"
refused "no interlock file" "missing"
: > "$F"; chmod 0644 "$F"
refused "names marker" "empty (a touched file)"
write 2026-11-30 ""
refused "no written" "no written line"
write 2026-11-30 "2026-11-30 11:55"
refused "no written" "malformed written"
write "" 2026-11-30T11:55:00Z
refused "no date" "no date line"
write 30/11/2026 2026-11-30T11:55:00Z
refused "no date" "malformed date"
write 2026-11-29 2026-11-30T11:55:00Z
refused "not one write" "date and written on different days"
write 2026-11-30 2026-11-30T11:55:00Z "garbage line"
refused "unreadable" "malformed line (not key = value)"
printf '\xff\xfe\n' > "$F"; chmod 0644 "$F"
refused "unreadable" "not UTF-8"
write 2026-11-30 2026-11-30T11:55:00Z; chmod 0200 "$F"
if [[ "$(id -u)" != 0 ]]; then refused "unreadable" "unreadable by this user"; fi
write 2026-11-30 2026-11-30T11:55:00Z; sed -i 's/^marker = .*/marker = PTT_CONFIRMED/' "$F"
refused "names marker" "another marker"
write 2026-11-30 2026-11-30T11:55:00Z; sed -i 's/^radio = .*/radio = other/' "$F"
refused "names radio" "another radio"
write 2026-11-30 2026-11-30T11:55:00Z; sed -i 's/^host = .*/host = other/' "$F"
refused "names host" "another host"
write 2026-11-30 2026-11-30T11:55:00Z; chmod 0664 "$F"
refused "writable by others" "group-writable"
write 2026-11-30 2026-11-30T11:55:00Z; mv "$F" "$T/real"; ln -s "$T/real" "$F"
refused "not a plain file" "a symlink to a good file"
rm -f "$F"; mv "$T/real" "$F"
holds "good file again"
sed -i "s|^TX_ENABLE_OWNER=.*|TX_ENABLE_OWNER=root|" "$T/station.env"
if [[ "$(id -u)" != 0 ]]; then refused "not owned by root" "owner is not TX_ENABLE_OWNER"; fi
cp "$T/station.env.good" "$T/station.env"; sed -i "s|^TX_ENABLE_RADIO=.*|TX_ENABLE_RADIO=|" "$T/station.env"
refused "TX_ENABLE_RADIO is not set" "blank TX_ENABLE_RADIO (as shipped)"
cp "$T/station.env.good" "$T/station.env"; sed -i "s|^TX_ENABLE_HOST=.*|TX_ENABLE_HOST=|" "$T/station.env"
refused "TX_ENABLE_HOST is not set" "blank TX_ENABLE_HOST (as shipped)"
cp "$T/station.env.good" "$T/station.env"

# draws-txwav's keying path refuses before PTT.
: > "$T/burst.wav"
key() { local rc=0; "$TXWAV" "$T/burst.wav" >/dev/null 2>&1 || rc=$?; echo "$rc"; }
rm -f "$F"
rc="$(key)"; [[ $rc == 3 ]] || fail "keying path, missing: rc=$rc"
pass "keying path refuses with no file (exit 3)"
write 2026-11-30 2026-11-30T11:55:00Z; sed -i 's/^host = .*/host = other/' "$F"
rc="$(key)"; [[ $rc == 3 ]] || fail "keying path, another host: rc=$rc"
pass "keying path refuses a file naming another host (exit 3)"
write 2026-11-30 "garbled"
rc="$(key)"; [[ $rc == 3 ]] || fail "keying path, malformed written: rc=$rc"
pass "keying path refuses a malformed file (exit 3)"
# A verified upload must still reach the same refusal before any PTT call.
mkdir "$T/tx"
cat > "$T/upstream.env" <<UP
DRAWS_PI_HOST=fake-pi
PI_TX_SPOOL=$T/tx
PI_TXWAV=$TXWAV
UP
cat > "$T/fake-ssh" <<'FAKE'
#!/bin/bash
echo session >> "$TMPDIR/sessions"
export DRAWS_DRY_RUN=1
exec bash -c "${!#}"
FAKE
chmod +x "$T/fake-ssh"
rc=0
DRAWS_UPSTREAM_ENV="$T/upstream.env" DRAWS_SSH="$T/fake-ssh" DRAWS_DRY_RUN=0 \
    "$HERE/bin/draws-send" --ale-answer "$T/burst.wav" >"$T/out" 2>"$T/err" || rc=$?
[[ $rc == 3 && $(cat "$T/sessions") == session && -z $(ls -A "$T/tx") ]] || fail "verified send refusal: rc=$rc"
grep -q '^draws-copy-end ' "$T/err" || fail "upload did not verify"
pass "one-session send refuses malformed interlock after verification (exit 3)"
[[ ! -e "$T/ptt.log" ]] || fail "PTT was called: $(cat "$T/ptt.log")"
pass "PTT never called"

# draws-ptt: on runs the same check; off never checks.
# A fake pinctrl, first on PATH, logs instead of driving a GPIO.
mkdir -p "$T/fakebin"
printf '#!/bin/bash\necho "$*" >> "%s/pinctrl.log"\n' "$T" > "$T/fakebin/pinctrl"
chmod +x "$T/fakebin/pinctrl"
export PATH="$T/fakebin:$PATH"
[[ "$(command -v pinctrl)" == "$T/fakebin/pinctrl" ]] || fail "the fake pinctrl is not the one on PATH"
PL="$T/pinctrl.log"
# ptt ARG: run draws-ptt for real (not dry), with only the fake pinctrl to drive.
ptt() { local rc=0; DRAWS_DRY_RUN=0 "$PTT_BIN" "$@" >/dev/null 2>"$T/ptt.err" || rc=$?; echo "$rc"; }
asserted() { [[ -e "$PL" ]] && grep -q "op dh" "$PL"; }
PIN="$(grep '^PTT_GPIO_LEFT=' "$T/station.env" | cut -d= -f2)"

# ptt_refused WHAT: draws-ptt on exits 3, says why, never sets the pin high.
ptt_refused() {
    local rc; rc="$(ptt on)"; [[ $rc == 3 ]] || fail "ptt on, $1: rc=$rc"
    ! asserted || fail "ptt on, $1: PTT asserted"
    grep -q "keying is off" "$T/ptt.err" || fail "ptt on, $1: no reason: $(cat "$T/ptt.err")"
    pass "draws-ptt on refuses $1 (exit 3), PTT never asserted"
}
rm -f "$F" "$PL"
ptt_refused "with no file"
: > "$F"; chmod 0644 "$F"
ptt_refused "a touched file"
write 2026-11-30 "garbled"
ptt_refused "a malformed file"
write 2026-11-30 2026-11-30T11:55:00Z; sed -i 's/^host = .*/host = other/' "$F"
ptt_refused "a file naming another host"
at now; mkdir -p "$T/lone"; cp "$PTT_BIN" "$T/lone/draws-ptt"
rc=0; DRAWS_DRY_RUN=0 "$T/lone/draws-ptt" on >/dev/null 2>&1 || rc=$?
[[ $rc == 3 ]] || fail "ptt on without draws-txwav beside it: rc=$rc"
! asserted || fail "ptt on without draws-txwav: PTT asserted"
pass "draws-ptt on refuses when draws-txwav (the check) is not beside it, even with a good file"

rc="$(ptt off)"; [[ $rc == 0 ]] || fail "ptt off with a good file: rc=$rc"
rm -f "$F"
rc="$(ptt off)"; [[ $rc == 0 ]] || fail "ptt off, missing: rc=$rc"
write 2026-11-30 "garbled"
rc="$(ptt off)"; [[ $rc == 0 ]] || fail "ptt off, malformed: rc=$rc"
sed -i "s|^TX_ENABLE_RADIO=.*|TX_ENABLE_RADIO=|" "$T/station.env"
rc="$(ptt off)"; [[ $rc == 0 ]] || fail "ptt off, blank radio: rc=$rc"
cp "$T/station.env.good" "$T/station.env"
[[ "$(grep -c "^set $PIN op dl$" "$PL")" == 4 ]] || fail "ptt off did not drive the pin low 4 times: $(cat "$PL")"
! asserted || fail "PTT asserted during the off cases"
pass "draws-ptt off always works (good, missing, malformed, blank TX_ENABLE_RADIO): pin low, never high"

rm -f "$PL"
at "-1 day"
rc="$(ptt on)"; [[ $rc == 0 ]] || fail "ptt on, a day-old file: rc=$rc $(cat "$T/ptt.err")"
[[ "$(cat "$PL")" == "set $PIN op dh" ]] || fail "ptt on, a day-old file: pinctrl log: $(cat "$PL")"
rm -f "$F"
pass "draws-ptt on with a day-old file sets the fake pin high (no expiry by time)"

echo "$n_ok ok, 0 FAIL"
