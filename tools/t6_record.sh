#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Record one choice 6 run on Gangleri and Har for the video (docs/t6-video.md): both kiosks' frames, each station's
# receive audio, each station's own state records, and the menu's output with times, all on this host's clock.
#
#   tools/t6_record.sh [--menu-checkout DIR] [RUN_DIR]
#
# Run it on saga. The menu refuses any checkout but saga's main (scripts/test-menu.sh, self_update), so the run is the
# menu's own, from a detached checkout of saga/main (--menu-checkout, default RUN_DIR/../main-run, made when absent), and
# only the capture side comes from this branch: frames-tap.mjs is loaded into the node walks by NODE_OPTIONS, and the Python walks (agent_walk.py KioskCDP) run tools/frames_tap.py of the menu checkout (so main must carry it) when GALE_FRAMES_DIR is set.
# Between walks, and in the legs with none, tools/frames_record.py of this branch takes the frames, one a second for each station, and
# writes frames/capture-events.jsonl: when capture stopped and started, and why (tools/capture_events.py). A walk always has
# the kiosk first; tools/frames_gate.mjs, loaded into the node walks, waits for the recorder to let go.
# The stations get main's station code from the menu's own --fresh steps, never this branch's.
# T6_NO_T0_T1=1 is set: the video is the station part, and T0 and T1 show nothing on a station (Alex, 2026-12-11).
# The taps are read-only (tools/rtp_tap.py, tools/state_tap.py): they are piped to the station over ssh and write nothing there.
# Output in RUN_DIR: frames/ (frames.jsonl, capture-events.jsonl, gangleri/*.jpg, har/*.jpg), audio-*.rtp, state-*.jsonl, leg.log (the menu's
# lines, stamped), meta.json (start, end, the stations' clock offsets, the exit code). Exit: the menu's.
set -uo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
menu=
[[ ${1:-} == --menu-checkout ]] && { menu=$2; shift 2; }
run=${1:-$here/.t/t6-video/$(date -u +%Y%m%dT%H%M%SZ)}
mkdir -p "$run/frames"
run=$(cd "$run" && pwd)
export TMPDIR=${TMPDIR:-$here/.t/tmp}
mkdir -p "$TMPDIR"
if [[ -z $menu ]]; then
  menu=$(dirname "$run")/main-run
  [[ -e $menu/scripts/test-menu.sh ]] || { git -C "$here" fetch -q saga main && git -C "$here" worktree add -q --detach "$menu" saga/main; } || exit 2
fi
# the walks' node_modules come from this checkout's own install
[[ -e $menu/apps/gale-web/node_modules ]] || ln -s "$here/apps/gale-web/node_modules" "$menu/apps/gale-web/node_modules"

SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15)
offsets() {   # station clock minus this host's, by the smallest round trip of five
  local h best= bo= t0 t1 ts rt
  for h in gangleri har; do
    best=9; bo=0
    for _ in 1 2 3 4 5; do
      t0=$(date +%s.%N); ts=$("${SSH[@]}" "$h" 'date +%s.%N'); t1=$(date +%s.%N)
      rt=$(python3 -c "print($t1-$t0)");
      if python3 -c "import sys; sys.exit(0 if $rt < $best else 1)"; then best=$rt; bo=$(python3 -c "print($ts-($t0+$t1)/2)"); fi
    done
    printf '%s %s %s\n' "$h" "$bo" "$best"
  done
}
off0=$(offsets)
pids=()
tapnames=()
tap() { "${SSH[@]}" "$1" "python3 -I - $2" < "$here/tools/$3" > "$4" 2> "$4.err" & pids+=($!); tapnames+=("$(basename "$4")"); }
tap gangleri "239.192.85.9 5008 lo" rtp_tap.py "$run/audio-gangleri.rtp"
tap har "239.192.85.7 5004 eno1" rtp_tap.py "$run/audio-har.rtp"
tap gangleri "" state_tap.py "$run/state-gangleri.jsonl"
tap har "" state_tap.py "$run/state-har.jsonl"
python3 -I "$here/tools/frames_record.py" "$run/frames" gangleri har 2> "$run/frames-record.err" & pids+=($!); tapnames+=(frames-record)
sleep 4   # the taps read what is there first; that baseline is before the start
start=$(date +%s.%N)

cd "$menu" || exit 2
env T6_NO_T0_T1=1 NODE_OPTIONS="--import $here/tools/frames_gate.mjs --import $here/apps/gale-web/e2e-roundtrip/frames-tap.mjs" GALE_FRAMES_DIR="$run/frames" \
    GALE_FRAMES_NAMES=gangleri,har GALE_FRAMES_MS="${GALE_FRAMES_MS:-1000}" \
    nice -n 5 bash scripts/test-menu.sh 6 2>&1 | python3 -I "$here/tools/t6_video.py" stamp > "$run/leg.log"
rc=${PIPESTATUS[0]}
end=$(date +%s.%N)
sleep 3
# each tap's ssh exit status: a tap that ended before this point (not killed by the kill below) is named in meta.json
taps_done=()
for i in "${!pids[@]}"; do kill -0 "${pids[$i]}" 2>/dev/null || taps_done+=("${tapnames[$i]}"); done
kill "${pids[@]}" 2>/dev/null
tapexit=()
for i in "${!pids[@]}"; do wait "${pids[$i]}" 2>/dev/null; tapexit+=("${tapnames[$i]}=$?"); done
off1=$(offsets)
python3 -I - "$run/meta.json" "$start" "$end" "$rc" "$off0" "$off1" "$(git -C "$menu" rev-parse HEAD)" "${taps_done[*]:-}" "${tapexit[*]:-}" <<'PY'
import json, sys
p, start, end, rc, o0, o1, head, ended_early, tapexit = sys.argv[1:]
def parse(t):
    return {l.split()[0]: {'offset_s': float(l.split()[1]), 'rtt_s': float(l.split()[2])} for l in t.splitlines() if l.strip()}
json.dump({'start': float(start), 'end': float(end), 'exit': int(rc), 'clock_before': parse(o0), 'clock_after': parse(o1),
           'menu_head': head, 'taps_ended_before_the_run_did': ended_early.split(),
           'tap_exit': {k: int(v) for k, v in (x.split('=') for x in tapexit.split())}}, open(p, 'w'), indent=1)
PY
echo "exit $rc" >> "$run/leg.log"
exit "$rc"
