#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Boot the terminal's factory image headless in QEMU with OVMF (UEFI) and check it.
#
#   scripts/test_image_qemu.sh [--image .tmp/image/gale-terminal.raw] [--cuts 3] [--mem MB] [--tcg]
#                              [--data-fail missing|corrupt|all]
#
# Runs as this user on munin (KVM, no root), on a sparse copy of the image under
# .tmp/test/RUN/, with no network device (the terminal must run with the network
# unplugged). The original image is never written.
#
# Before the first boot a replay fixture is written into the copy's data partition
# (debugfs, offline). tests/make_ale_wav.cpp (built here under .tmp/hostbuild) makes
# one ALE call, TO x2 then TIS x2, with seed 4: made-up station "G@6" calling "@8U".
# Each address holds the fill character @, so neither can be a callsign.
# tests/make_iq.py puts it twice on one made-up channel, at the test-only frequencies
# of tests/e2e_replay_test.py:52 (tuner 5000 kHz, dial 5050 kHz, 256 kS/s). On the
# box, ale-scan-launch plays it once through ale-scan --replay into the local
# ale-engine.
#
# With the message core in the image (scripts/build_image.sh --core, which leaves the
# same appliance-core binary beside the image), the fixture also holds the core's
# settings (local/appliance.conf, made-up station STA-B) and a core database made here
# with that binary: one ROUTINE message to made-up STA-C, held on this host (link-gate,
# no link), and a daily net, "FAKE IMAGE NET", that opens itself two minutes after the
# fixture is made. On the box the core sends the message (gale-tx is not in the image,
# so the attempts fail and the log says why) and opens the net.
#
# --tcg runs QEMU without KVM (accel=tcg), for a runner with no /dev/kvm; the waits
# are four times longer.
#
# A PRIVATE image, built with scripts/build_image.sh --sdrplay, has PRIVATE-SDRPLAY.txt
# beside it and the SDRplay API inside. Then the scanner's state after the replay is
# "no plan", not "no radio", and one more boot follows the run below, with a scan plan
# (the replay's test-only window) written into local/plans/scan.plan: the launcher
# starts sdrplay.service, ale-scan opens the API, finds no RSP2 (QEMU has none), and the
# launcher waits in "no radio: no RSP2 found". The self-check reports 45 s and 105 s
# after its first report show it stays there: one try, one start of the service, no
# restart. The RSP2 itself cannot be tested in QEMU.
#
# --data-fail runs the data partition's failure cases instead of the run below (no
# fixture, no power cuts): each boots once on a fresh copy damaged here. "missing"
# deletes gale-data's GPT entry (sfdisk --delete); "corrupt" zeroes its ext4 primary
# superblock; "all" runs both. Without the partition the self-check prints a console-only
# report (data_mounted: no) with the units' states and tty1's text (/dev/vcsa1).
#
# Each boot is read from the serial console: the image's gale-selfcheck unit prints
# a report there. Boot 1 waits for the replay to finish. Then the power is cut
# (QEMU killed) --cuts times, each followed by a boot. The last boot ends with an ACPI
# power-off, after which the data partition is checked with e2fsck -fn here.
#
# Checks:
#   boot          multi-user reached, system running, no failed unit
#   no login      no getty process and no "login:" on the serial console
#   tty1          gale-term (tools/gale_term.py) is the tty1 process, as user gale
#   root ro       / is dm-verity, mounted ro, and a write to it is refused
#   data rw       /var/lib/gale (ext4, partition gale-data) is mounted rw and takes a write
#   words         the replay's words are in local/words.jsonl and on gale-term's screen
#   no radio      after the replay, ale-scan stays active in its "no radio" state, and the
#                 image has no SDRplay API (no library linked, no sdrplay.service)
#   sdrplay       (private image) every boot: the image's SDRplay API matches the marker
#                 beside it. After the replay: ale-scan linked against the library in
#                 /usr/local/lib, sdrplay.service there, never enabled and never started,
#                 and the scanner in its "no plan" state
#   radio boot    (private image) with a plan: sdrplay.service started once and stopped,
#                 not failed; ale-scan "no RSP2 found"; the scanner active in "no radio:
#                 no RSP2 found" with no restart, one try, 45 s and 105 s on; gale-term
#                 shows NO RADIO and the why; no failed unit
#   power cut     after each cut: a clean boot, the boot record of the cut boot there,
#                 the word log unchanged, the LQA database passing integrity_check,
#                 the data partition mounted (the kernel replays its ext4 journal)
#   fsck          e2fsck -fn on the data partition after the final clean power-off
#   voice tools   every boot: gale_key.py and gale_voice.py --help exit 0 as gale (no port,
#                 no sound device opened); gale_voice finds c2enc and c2dec in /usr/bin (the
#                 codec2 package) and with them encodes 0.2 s of silence (5 frames) and
#                 decodes it again (a 3244-byte WAV), in a scratch directory, no sound device
#   core          (with the core) appliance-core active and answering on 127.0.0.1:4100
#                 as STA-B; gale-term shows its queue in Messages and Send opens on the
#                 core route, and tty1's own gale-term has --core-port 4100; the fixture
#                 message tried on the box; the net opened by the box's schedule; after
#                 each cut, the core database passes integrity_check and still holds the
#                 message; after the last boot, no WAV in the core's outbox
#   core db read  (with the core) the self-check's read of the core's database with the
#                 core not running (appliance.conf refused, so it never opens it): after
#                 a power cut under the running core (its -wal and -shm left), read-only;
#                 after a clean stop (no -wal), read-only and immutable. The read makes
#                 no file and leaves the database and its -wal as they were (names,
#                 sizes, mtimes, sha256); read-only, it may rebuild the -shm (reported);
#                 immutable, nothing in local/core changes
# Checks with --data-fail, per case:
#   damage        the copy's gale-data entry deleted, or its superblock zeroed
#   self-check    it ran without the partition and said so (data_mounted: no)
#   boot          multi-user reached, emergency.target and rescue.target inactive
#   wait          missing: the 30 s device timeout (TIME line, userspace 30-60 s);
#                 corrupt: no device wait (userspace under 30 s)
#   mount         missing: mount inactive, device never seen, no failed unit, system
#                 running; corrupt: mount failed (exit-code), device plugged, the kernel's
#                 "Can't find ext4 filesystem", var-lib-gale.mount the one failed unit
#   no login      no getty process and no "login:" on the serial console
#   tty1          gale-term --data-error is the tty1 process, as user gale, and tty1's text
#                 has "data partition not mounted: ..." with the case's why, and NO DATA
#   units         the units that need the partition inactive, never started (DEPEND on the
#                 console), no restarts; gale-term active on the active VT, no restarts
#   repart        systemd-repart did not run (condition false, no definitions)
#   screendump    the QEMU screendump of tty1 is not blank
#   after q       q on tty1 (QEMU sendkey), then the self-check's second report, 90 s
#                 after the first: gale-term restarted once (Restart=always) and tty1
#                 shows the same error screen; the units that need the partition still
#                 inactive with no restarts; system state and failed units unchanged; no
#                 getty, no login prompt; the screendump after q not blank
#   q again       q 5 times 2 s apart, then 24 times 0.5 s apart, each read in the
#                 self-check's next report: gale-term restarted and up, not
#                 start-limited; tty1 the data-error process with the same screen; the
#                 screendump not blank
# Writes serial logs, reports, gale-term's screen (--once, from the reports) and a
# QEMU screendump of tty1 (PNG) per boot into the run directory.
# Prints one line per check and "test_image_qemu: PASS (N checks)"; exit 0 when
# every check passes, 1 otherwise.
set -uo pipefail

IMAGE= DATA_FAIL= CUTS=3 MEM=2048 ACCEL=(-machine q35,accel=kvm -cpu host) TMUL=1
while [ $# -gt 0 ]; do
  case $1 in
    --image) IMAGE=$2; shift 2 ;;
    --cuts) CUTS=$2; shift 2 ;;
    --mem) MEM=$2; shift 2 ;;
    --tcg) ACCEL=(-machine q35,accel=tcg -cpu max); TMUL=4; shift ;;
    --data-fail) DATA_FAIL=$2; shift 2
      case $DATA_FAIL in missing|corrupt|all) ;; *) echo "--data-fail missing|corrupt|all" >&2; exit 2 ;; esac ;;
    -h|--help) sed -n '3,115p' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
REPO=$(cd "$(dirname "$0")/.." && pwd)
T=$REPO/.tmp
IMAGE=${IMAGE:-$T/image/gale-terminal.raw}
[ -f "$IMAGE" ] || { echo "no image $IMAGE (scripts/build_image.sh)" >&2; exit 2; }
CORE_BIN=$(dirname "$IMAGE")/appliance-core
[ -x "$CORE_BIN" ] || CORE_BIN=
SDR=0
[ -f "$(dirname "$IMAGE")/PRIVATE-SDRPLAY.txt" ] && SDR=1
OVMF_CODE=/usr/share/OVMF/OVMF_CODE_4M.fd OVMF_VARS=/usr/share/OVMF/OVMF_VARS_4M.fd
for f in "$OVMF_CODE" "$OVMF_VARS"; do [ -f "$f" ] || { echo "no $f (package ovmf)" >&2; exit 2; }; done
RUN=$T/test/$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$RUN" "$T/tmp"
export TMPDIR=$T/tmp
say() { echo "[test_image_qemu] $(date -u +%H:%M:%SZ) $*" >&2; }
PASS=0 FAILS=()
check() {  # WHAT OK(0/1)
  if [ "$2" = 0 ]; then PASS=$((PASS + 1)); echo "ok   $1"; else FAILS+=("$1"); echo "FAIL $1"; fi
}

# ---- One boot ---------------------------------------------------------------------------
QPID=
mon() {  # COMMAND: to the QEMU monitor
  python3 -I - "$RUN/mon.sock" "$1" <<'EOF'
import socket, sys, time
s = socket.socket(socket.AF_UNIX)
s.connect(sys.argv[1])
s.settimeout(5)
time.sleep(0.2)
try:
    s.recv(65536)
except OSError:
    pass
s.sendall((sys.argv[2] + "\n").encode())
time.sleep(1)
EOF
}
keys() {  # KEY COUNT GAP_S: sendkey KEY, COUNT times, GAP_S apart, on one monitor connection
  python3 -I - "$RUN/mon.sock" "$1" "$2" "$3" <<'EOF'
import socket, sys, time
s = socket.socket(socket.AF_UNIX)
s.connect(sys.argv[1])
s.settimeout(5)
time.sleep(0.2)
try:
    s.recv(65536)
except OSError:
    pass
t0 = time.monotonic()
for i in range(int(sys.argv[3])):
    s.sendall(("sendkey %s\n" % sys.argv[2]).encode())
    print("%.2f" % (time.monotonic() - t0))
    time.sleep(float(sys.argv[4]))
EOF
}
boot() {  # N: start QEMU; sets QPID, T_START
  rm -f "$RUN/mon.sock"
  qemu-system-x86_64 "${ACCEL[@]}" -smp 4 -m "$MEM" \
    -drive if=pflash,format=raw,readonly=on,file="$OVMF_CODE" \
    -drive if=pflash,format=raw,file="$RUN/ovmf_vars.fd" \
    -drive file="$RUN/disk.raw",if=virtio,format=raw,cache=writeback \
    -nic none -vga std -display none \
    -serial file:"$RUN/serial-$1.log" -monitor unix:"$RUN/mon.sock",server,nowait \
    -pidfile "$RUN/qemu.pid" -daemonize
  QPID=$(cat "$RUN/qemu.pid")
  T_START=$(date +%s.%N)
}
wait_for() {  # N PATTERN TIMEOUT_S: wait for PATTERN in boot N's serial log (TIMEOUT_S x TMUL)
  local i
  for i in $(seq $(($3 * TMUL))); do
    grep -qa -- "$2" "$RUN/serial-$1.log" 2>/dev/null && return 0
    kill -0 "$QPID" 2>/dev/null || return 1
    sleep 1
  done
  return 1
}
power_cut() { kill -9 "$QPID" 2>/dev/null; for _ in $(seq 20); do kill -0 "$QPID" 2>/dev/null || break; sleep 0.2; done; }
report() {  # N SEQ [TAG]: the report's KEY: VALUE lines (and screens) to RUN/report-TAG.txt (TAG: N)
  # The console carries each line as "[ uptime] gale-selfcheck[PID]: LINE".
  local o=${3:-$1}
  tr -d '\r' < "$RUN/serial-$1.log" | sed -E 's/^\[ *[0-9.]+\] gale-selfcheck\[[0-9]+\]: //' | awk -v s="seq=$2" '
    /GALE-SELFCHECK BEGIN/ && index($0, s) {on = 1; buf = ""}
    on {buf = buf $0 "\n"}
    /GALE-SELFCHECK END/ && index($0, s) && on {on = 0; last = buf}
    END {printf "%s", last}' > "$RUN/report-$o.txt"
  grep '^SCREEN| ' "$RUN/report-$o.txt" | sed 's/^SCREEN| //' > "$RUN/screen-$o.txt"
}
val() { sed -n "s/^$2: //p" "$RUN/report-$1.txt" | head -1; }   # N KEY
ppm_to_png() {  # PPM PNG
  python3 -I - "$1" "$2" <<'EOF'
import struct, sys, zlib
d = open(sys.argv[1], "rb").read()
parts, i = [], 0
while len(parts) < 4:                      # P6 W H MAX, whitespace separated
    while d[i:i+1].isspace(): i += 1
    j = i
    while not d[j:j+1].isspace(): j += 1
    parts.append(d[i:j]); i = j
i += 1
w, h = int(parts[1]), int(parts[2])
px = d[i:i + w * h * 3]
raw = b"".join(b"\0" + px[y * w * 3:(y + 1) * w * 3] for y in range(h))
def chunk(t, b): return struct.pack(">I", len(b)) + t + b + struct.pack(">I", zlib.crc32(t + b) & 0xffffffff)
open(sys.argv[2], "wb").write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                              + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))
print(len(set(px[k:k + 3] for k in range(0, len(px), 3 * 97))))   # distinct colours, sampled
EOF
}

core_checks() {  # N
  local n=$1 r
  check "boot $n: multi-user reached ($(val $n multi_user)), system $(val $n system_state)" \
    "$([ "$(val $n multi_user)" = active ] && [ "$(val $n system_state)" = running ]; echo $?)"
  check "boot $n: no failed unit ($(val $n failed_units))" \
    "$(grep -q '^failed_units:' "$RUN/report-$n.txt" && [ -z "$(val $n failed_units | tr -d ' ')" ]; echo $?)"
  check "boot $n: no getty, no login prompt on the console" \
    "$(grep -q '^getty:' "$RUN/report-$n.txt" && [ -z "$(val $n getty | tr -d ' ;')" ] && ! tr -d '\r' < "$RUN/serial-$n.log" | grep -qai 'login:'; echo $?)"
  r=$(val $n tty1)
  check "boot $n: tty1 is gale-term as gale ($(echo "$r" | cut -c1-70))" \
    "$(echo "$r" | grep -q '^gale python3 .*gale_term\.py' && [ "$(echo "$r" | tr ';' '\n' | grep -c .)" = 1 ]; echo $?)"
  check "boot $n: root read-only: $(val $n root_source), $(val $n root_options | cut -d, -f1), write $(val $n root_write), dm $(val $n verity)" \
    "$([ "$(val $n root_source)" = /dev/mapper/root ] && val $n root_options | grep -q '^ro' \
       && [ "$(val $n root_write)" = refused ] && [ "$(val $n verity)" = verity ]; echo $?)"
  check "boot $n: data writable: $(val $n data_source | awk '{print $1, $2}'), write $(val $n data_write)" \
    "$(val $n data_source | grep -Eq 'ext4 +rw' && [ "$(val $n data_write)" = ok ]; echo $?)"
  if [ -n "$CORE_BIN" ]; then
    check "boot $n: message core active ($(val $n unit_appliance-core | cut -d' ' -f1)), answering on 127.0.0.1:4100 as STA-B ($(val $n core_unit_status | cut -c1-50))" \
      "$(val $n unit_appliance-core | grep -q '^active' && val $n core_api | grep -q '"ok": true' \
         && val $n core_api | grep -q '"station": "STA-B"'; echo $?)"
    check "boot $n: core database $(val $n core_db)" "$(val $n core_db | grep -Eq '^STA-B.db ok messages=1 \((ro|ro,immutable)\)$'; echo $?)"
  fi
  if [ "$SDR" = 1 ]; then
    check "boot $n: the image has the SDRplay API, as the marker beside it says ($(val $n sdrplay); $(val $n sdrplay_private | cut -c1-30))" \
      "$(val $n sdrplay | grep -q '^SDRplay API [0-9]' && val $n sdrplay_private | grep -q '^PRIVATE image: SDRplay API from '; echo $?)"
  else
    check "boot $n: the image has no SDRplay API, as no marker beside it says (sdrplay: '$(val $n sdrplay)', ale-scan: '$(val $n scan_ldd)')" \
      "$([ -z "$(val $n sdrplay)" ] && [ -z "$(val $n scan_ldd)" ] && val $n unit_sdrplay | grep -q 'file= '; echo $?)"
  fi
  check "boot $n: keying and voice tools as gale: --help, Codec2 encodes and decodes silence ($(val $n voice_tools))" \
    "$([ "$(val $n voice_tools)" = "gale_key_help=0 gale_voice_help=0 c2enc=/usr/bin/c2enc c2dec=/usr/bin/c2dec found=True encode_frames=5 decode_rc=0 decode_bytes=3244" ]; echo $?)"
  check "boot $n: no network device in QEMU, the chain still up (gale-term $(val $n unit_gale-term | cut -d' ' -f1), engine $(val $n unit_ale-engine | cut -d' ' -f1), lqa $(val $n unit_ale-lqa | cut -d' ' -f1))" \
    "$([ -z "$(val $n network | tr -d ' ')" ] && for u in gale-term ale-engine ale-lqa; do val $n unit_$u | grep -q '^active' || exit 1; done; echo $?)"
}

shot() {  # N
  mon "screendump $RUN/tty1-$1.ppm"
  sleep 1
  if [ -f "$RUN/tty1-$1.ppm" ]; then
    local c; c=$(ppm_to_png "$RUN/tty1-$1.ppm" "$RUN/tty1-$1.png" 2>/dev/null)
    rm -f "$RUN/tty1-$1.ppm"
    echo "${c:-0}"
  else
    echo 0
  fi
}

# ---- --data-fail: the data partition missing, or not mountable ----------------------------
# Each case boots once, on a fresh copy of the image damaged here, and ends there: no
# fixture, no power cuts. The self-check runs without the partition and prints a
# console-only report (data_mounted: no) with the units' states and tty1's text.
userspace_s() {  # N: the userspace part of systemd-analyze, in seconds
  val "$1" boot_time | python3 -I -c '
import re, sys
m = re.search(r"\+ ((?:\d+min )?[\d.]+m?s) \(userspace\)", sys.stdin.read())
if not m: print(-1); sys.exit()
t = m.group(1); mn = re.match(r"(\d+)min (.*)", t); s = 0.0
if mn: s, t = 60 * int(mn.group(1)), mn.group(2)
print("%.1f" % (s + (float(t[:-2]) / 1000 if t.endswith("ms") else float(t[:-1]))))'
}
has_words() {  # N KEY WORD...: the report's value holds every WORD (systemctl show's own order)
  local v; v=" $(val "$1" "$2" | xargs) "; shift 2
  for w; do case $v in *" $w "*) ;; *) return 1 ;; esac; done
}
data_fail_case() {  # CASE: missing | corrupt
  local n=$1 r u bad
  say "data-fail $n: copying $IMAGE to $RUN/disk.raw (sparse)"
  rm -f "$RUN/disk.raw"
  cp --sparse=always "$IMAGE" "$RUN/disk.raw"
  cp "$OVMF_VARS" "$RUN/ovmf_vars.fd"
  local pn start
  read -r pn start < <(sfdisk -J "$RUN/disk.raw" | python3 -I -c '
import json, sys
t = json.load(sys.stdin)["partitiontable"]
p = [(i + 1, q["start"] * t.get("sectorsize", 512)) for i, q in enumerate(t["partitions"]) if q.get("name") == "gale-data"]
print(*p[0]) if len(p) == 1 else sys.exit("no gale-data partition")') \
    || { check "data-fail $n: gale-data partition found in the copy" 1; return; }
  case $n in
    missing)  # the partition entry removed from the GPT (its data left in place)
      sfdisk -q --delete "$RUN/disk.raw" "$pn" > "$RUN/sfdisk-$n.log" 2>&1
      check "data-fail $n: gale-data's entry (partition $pn) deleted from the copy's GPT" \
        "$(sfdisk -J "$RUN/disk.raw" | grep -q '"name": *"gale-data"'; [ $? = 1 ]; echo $?)" ;;
    corrupt)  # the ext4 primary superblock (bytes 1024-2047 of the partition) zeroed
      dd if=/dev/zero of="$RUN/disk.raw" bs=1024 count=1 seek=$((start / 1024 + 1)) conv=notrunc status=none
      check "data-fail $n: gale-data's ext4 superblock zeroed in the copy" \
        "$(dd if="$RUN/disk.raw" bs=1024 skip=$((start / 1024 + 1)) count=1 status=none | tr -d '\0' | wc -c | grep -qx 0; echo $?)" ;;
  esac
  boot "$n"
  local mu_s=-1
  if wait_for "$n" 'Reached target.*multi-user.target' 300; then
    mu_s=$(python3 -I -c "import time; print(f'{time.time() - $T_START:.1f}')")
  fi
  if ! wait_for "$n" 'GALE-SELFCHECK END.*seq=1' 120; then
    check "data-fail $n: self-check report on the serial console" 1
    shot "$n" > /dev/null; power_cut; return
  fi
  report "$n" 1
  sed -n 's/^TTY1| //p' "$RUN/report-$n.txt" > "$RUN/tty1-$n.txt"
  local us; us=$(userspace_s "$n")
  check "data-fail $n: self-check ran without the partition (data_mounted $(val $n data_mounted), unit $(val $n unit_gale-selfcheck | cut -d' ' -f1))" \
    "$([ "$(val $n data_mounted)" = no ] && val $n unit_gale-selfcheck | grep -q '^active'; echo $?)"
  check "data-fail $n: multi-user reached ($(val $n multi_user), ${mu_s} s after QEMU start), not emergency or rescue ($(val $n emergency))" \
    "$([ "$(val $n multi_user)" = active ] && [ "$(val $n emergency)" = 'inactive inactive' ] \
       && ! tr -d '\r' < "$RUN/serial-$n.log" | grep -qai 'emergency mode\|Reached target.*emergency\|Reached target.*rescue'; echo $?)"
  local tl=0; tr -d '\r' < "$RUN/serial-$n.log" | grep -qa 'Timed out waiting for device.*gale-data' && tl=1
  case $n in
    missing)
      check "data-fail $n: the boot waited out the 30 s device timeout (TIME line on the console; userspace ${us} s)" \
        "$([ $tl = 1 ] && python3 -I -c "import sys; sys.exit(not 30 <= $us < 60)"; echo $?)"
      check "data-fail $n: mount $(val $n data_mount| xargs), device $(val $n data_device | xargs) (never seen)" \
        "$(has_words $n data_mount inactive success && has_words $n data_device inactive dead; echo $?)"
      check "data-fail $n: system $(val $n system_state), failed units: none ($(val $n failed_units))" \
        "$([ "$(val $n system_state)" = running ] && [ -z "$(val $n failed_units | tr -d ' ')" ]; echo $?)" ;;
    corrupt)
      check "data-fail $n: no device wait (no TIME line; userspace ${us} s)" \
        "$([ $tl = 0 ] && python3 -I -c "import sys; sys.exit(not 0 <= $us < 30)"; echo $?)"
      check "data-fail $n: mount $(val $n data_mount | xargs), device $(val $n data_device | xargs); kernel: $(val $n ext4_kernel | cut -c1-50)" \
        "$(has_words $n data_mount failed exit-code && has_words $n data_device active plugged \
           && val $n ext4_kernel | grep -q "Can't find ext4 filesystem"; echo $?)"
      check "data-fail $n: system $(val $n system_state), the one failed unit is the mount ($(val $n failed_units))" \
        "$([ "$(val $n system_state)" = degraded ] && [ "$(val $n failed_units | xargs)" = var-lib-gale.mount ]; echo $?)" ;;
  esac
  check "data-fail $n: no getty, no login prompt on the console" \
    "$(grep -q '^getty:' "$RUN/report-$n.txt" && [ -z "$(val $n getty | tr -d ' ;')" ] && ! tr -d '\r' < "$RUN/serial-$n.log" | grep -qai 'login:'; echo $?)"
  r=$(val $n tty1)
  check "data-fail $n: tty1 is gale-term --data-error as gale ($(echo "$r" | cut -c1-60))" \
    "$(echo "$r" | grep -q '^gale python3 .*gale_term\.py --data-error data partition not mounted: ' \
       && [ "$(echo "$r" | grep -oE '(^|;)[a-z_][a-z0-9_-]* [^ ;]+ /' | wc -l)" = 1 ]; echo $?)"
  local why; why=$(grep -o 'data partition not mounted: .*' "$RUN/tty1-$n.txt" | head -1 | sed 's/ *$//')
  local want='not seen (dead)'; [ "$n" = corrupt ] && want='gale-data present'
  check "data-fail $n: tty1 shows it: \"$why\" (tty1-$n.txt)" \
    "$(echo "$why" | grep -q "^data partition not mounted: var-lib-gale.mount" && grep -q 'NO DATA' "$RUN/tty1-$n.txt" \
       && tr '\n' ' ' < "$RUN/tty1-$n.txt" | tr -s ' ' | grep -qF "$want"; echo $?)"
  bad=
  for u in ale-engine ale-scan ale-lqa gale-repair-captures appliance-core; do
    val $n unit_$u | grep -q '^inactive .* restarts=0$' || bad="$bad $u"
  done
  check "data-fail $n: the units that need the partition are inactive, never started, none restarting (engine: $(val $n unit_ale-engine))${bad:+; not:$bad}" \
    "$([ -z "$bad" ] && tr -d '\r' < "$RUN/serial-$n.log" | grep -qa 'DEPEND.*Dependency failed for.*ale-engine'; echo $?)"
  check "data-fail $n: gale-term active, not restarting ($(val $n unit_gale-term)), active VT $(val $n active_vt)" \
    "$(val $n unit_gale-term | grep -q '^active .* restarts=0$' && [ "$(val $n active_vt)" = tty1 ]; echo $?)"
  # Every journal line of the unit (the initrd's and the root's) says it was skipped.
  check "data-fail $n: systemd-repart did not run, so nothing re-creates the partition ($(val $n repart); journal: $(val $n repart_journal | cut -c1-90))" \
    "$(has_words $n repart inactive no defs=0 && [ -n "$(val $n repart_journal)" ] \
       && ! val $n repart_journal | tr ';' '\n' | grep . | grep -qv 'skipped because'; echo $?)"
  local c; c=$(shot "$n")
  check "data-fail $n: QEMU screendump of tty1 is not blank ($c colours sampled, tty1-$n.png)" "$([ "$c" -ge 2 ]; echo $?)"
  echo "data_fail_$n: multi_user_s=$mu_s userspace_s=$us boot_time=$(val $n boot_time)" >> "$RUN/summary.txt"
  echo "data_fail_$n: restart_policy (Restart/RestartUSec/StartLimitIntervalUSec/StartLimitBurst): $(val $n restart_policy)" >> "$RUN/summary.txt"
  data_fail_after "$n"
  power_cut
  rm -f "$RUN/disk.raw"
}

# After the first report: q on tty1 (QEMU's sendkey, to the active VT), then the
# self-check's second report, 90 s after the first. Whether anything restarts or loops
# after the report, and what tty1 shows after q.
data_fail_after() {  # CASE
  local n=$1 q=$1-after r bad u
  say "data-fail $n: q on tty1, then the self-check's second report (90 s after the first)"
  mon "sendkey q"
  if ! wait_for "$n" 'GALE-SELFCHECK END.*seq=2' 180; then
    check "data-fail $n: the self-check's second report on the serial console" 1; return
  fi
  report "$n" 2 "$q"
  sed -n 's/^TTY1| //p' "$RUN/report-$q.txt" > "$RUN/tty1-$q.txt"
  check "data-fail $n, after q: gale-term quit and was started again once, by Restart=always ($(val $q unit_gale-term)), active VT $(val $q active_vt)" \
    "$(val $q unit_gale-term | grep -q '^active success restarts=1$' && [ "$(val $q active_vt)" = tty1 ]; echo $?)"
  r=$(val $q tty1)
  check "data-fail $n, after q: tty1 is gale-term --data-error as gale again ($(echo "$r" | cut -c1-60))" \
    "$(echo "$r" | grep -q '^gale python3 .*gale_term\.py --data-error data partition not mounted: ' \
       && [ "$(echo "$r" | grep -oE '(^|;)[a-z_][a-z0-9_-]* [^ ;]+ /' | wc -l)" = 1 ]; echo $?)"
  check "data-fail $n, after q: tty1 shows the same error screen ($(grep -o 'data partition not mounted: .*' "$RUN/tty1-$q.txt" | head -1 | cut -c1-60), tty1-$q.txt)" \
    "$(grep -q 'NO DATA' "$RUN/tty1-$q.txt" && diff -q <(sed 's/[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z/HH:MM:SSZ/' "$RUN/tty1-$n.txt") \
         <(sed 's/[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z/HH:MM:SSZ/' "$RUN/tty1-$q.txt") > /dev/null; echo $?)"
  bad=
  for u in ale-engine ale-scan ale-lqa gale-repair-captures appliance-core; do
    val $q unit_$u | grep -q '^inactive .* restarts=0$' || bad="$bad $u"
  done
  check "data-fail $n, 90 s on: the units that need the partition still inactive, never restarted (scan: $(val $q unit_ale-scan))${bad:+; not:$bad}" \
    "$([ -z "$bad" ]; echo $?)"
  check "data-fail $n, 90 s on: system $(val $q system_state), failed units ($(val $q failed_units | xargs)) as at the first report" \
    "$([ "$(val $q system_state)" = "$(val $n system_state)" ] && [ "$(val $q failed_units | xargs)" = "$(val $n failed_units | xargs)" ] \
       && [ "$(val $q emergency)" = 'inactive inactive' ]; echo $?)"
  check "data-fail $n, after q: no getty, no login prompt on the console" \
    "$(grep -q '^getty:' "$RUN/report-$q.txt" && [ -z "$(val $q getty | tr -d ' ;')" ] && ! tr -d '\r' < "$RUN/serial-$n.log" | grep -qai 'login:'; echo $?)"
  local c; c=$(shot "$q")
  check "data-fail $n, after q: QEMU screendump of tty1 is not blank ($c colours sampled, tty1-$q.png)" "$([ "$c" -ge 2 ]; echo $?)"
  echo "data_fail_$n: after q: gale-term $(val $q unit_gale-term); journal: $(val $q journal_gale-term)" >> "$RUN/summary.txt"
  # q again and again: 5 presses 2 s apart (gale-term's restart delay), then 24 presses
  # 0.5 s apart. systemd's start limit (5 starts in 10 s) would stop gale-term and leave
  # tty1 without it. Each burst is read in the self-check's next report (60 s apart).
  data_fail_burst "$n" 3 5 2 "$q"
  data_fail_burst "$n" 4 24 0.5 "$n-q5"
}
data_fail_burst() {  # CASE SEQ COUNT GAP_S PREV_TAG: q COUNT times, GAP_S apart; then report SEQ
  local n=$1 seq=$2 cnt=$3 gap=$4 q=$1-q$3 prev r0 r1 at
  prev=$(val "$5" unit_gale-term | sed -n 's/.*restarts=//p')
  say "data-fail $n: q $cnt times, $gap s apart, then the self-check's report $seq"
  at=$(keys q "$cnt" "$gap" | tr '\n' ' ')
  if ! wait_for "$n" "GALE-SELFCHECK END.*seq=$seq" 150; then
    check "data-fail $n: the self-check's report $seq on the serial console" 1; return
  fi
  report "$n" "$seq" "$q"
  sed -n 's/^TTY1| //p' "$RUN/report-$q.txt" > "$RUN/tty1-$q.txt"
  r1=$(val $q unit_gale-term | sed -n 's/.*restarts=//p')
  echo "data_fail_$n: q x$cnt, $gap s apart (sent at s: $at): gale-term $(val $q unit_gale-term) (restarts before: $prev); journal: $(val $q journal_gale-term)" >> "$RUN/summary.txt"
  check "data-fail $n, q x$cnt ${gap} s apart: gale-term restarted $(( ${r1:-0} - ${prev:-0} )) times and is up, not start-limited ($(val $q unit_gale-term))" \
    "$(val $q unit_gale-term | grep -q '^active success restarts=' && [ "${r1:-0}" -gt "${prev:-0}" ] \
       && ! val $q journal_gale-term | grep -qi 'start request repeated too quickly\|start-limit'; echo $?)"
  r0=$(val $q tty1)
  check "data-fail $n, q x$cnt ${gap} s apart: tty1 is gale-term --data-error as gale, showing the error screen (tty1-$q.txt)" \
    "$(echo "$r0" | grep -q '^gale python3 .*gale_term\.py --data-error data partition not mounted: ' \
       && [ "$(echo "$r0" | grep -oE '(^|;)[a-z_][a-z0-9_-]* [^ ;]+ /' | wc -l)" = 1 ] \
       && diff -q <(sed 's/[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z/HH:MM:SSZ/' "$RUN/tty1-$n.txt") \
                  <(sed 's/[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z/HH:MM:SSZ/' "$RUN/tty1-$q.txt") > /dev/null; echo $?)"
  local c; c=$(shot "$q")
  check "data-fail $n, q x$cnt ${gap} s apart: QEMU screendump of tty1 is not blank ($c colours sampled, tty1-$q.png)" "$([ "$c" -ge 2 ]; echo $?)"
}

if [ -n "$DATA_FAIL" ]; then
  case $DATA_FAIL in all) DF=(missing corrupt) ;; *) DF=("$DATA_FAIL") ;; esac
  for n in "${DF[@]}"; do data_fail_case "$n"; done
  { echo "image: $IMAGE"; echo "run: $RUN"; } >> "$RUN/summary.txt"
  cat "$RUN/summary.txt" >&2
  if [ ${#FAILS[@]} = 0 ]; then echo "test_image_qemu: PASS ($PASS checks)"; exit 0; fi
  echo "test_image_qemu: FAIL (${#FAILS[@]} of $((PASS + ${#FAILS[@]})) checks)"
  exit 1
fi

# ---- The copy, and the fixture in its data partition --------------------------------
say "copying $IMAGE to $RUN/disk.raw (sparse)"
cp --sparse=always "$IMAGE" "$RUN/disk.raw"
cp "$OVMF_VARS" "$RUN/ovmf_vars.fd"
read -r DSTART DSIZE < <(sfdisk -J "$RUN/disk.raw" | python3 -I -c '
import json, sys
t = json.load(sys.stdin)["partitiontable"]
ss = t.get("sectorsize", 512)
p = [p for p in t["partitions"] if p.get("name") == "gale-data"]
print(p[0]["start"] * ss, p[0]["size"] * ss) if len(p) == 1 else sys.exit("no gale-data partition")') \
  || { echo "cannot find the data partition" >&2; exit 1; }
data_out() { dd if="$RUN/disk.raw" of="$RUN/data.img" bs=4M iflag=skip_bytes,count_bytes skip="$DSTART" count="$DSIZE" status=none; }
data_in() { dd if="$RUN/data.img" of="$RUN/disk.raw" bs=4M oflag=seek_bytes seek="$DSTART" conv=notrunc,sparse status=none; }

F=$RUN/fixture
mkdir -p "$F"
say "making the replay fixture (tests/make_iq.py, test-only frequencies)"
H=$T/hostbuild
if [ ! -x "$H/make_ale_wav" ]; then
  cmake -S "$REPO" -B "$H" -DCMAKE_BUILD_TYPE=Release >/dev/null && nice cmake --build "$H" --target openale_rx -j4 >/dev/null \
    && g++ -std=c++17 -O2 -I"$REPO/src" -I"$REPO/third_party/openALE/include" "$REPO/tests/make_ale_wav.cpp" \
         "$H/libopenale_rx.a" -lpthread -o "$H/make_ale_wav" 2>/dev/null \
    || { echo "cannot build tests/make_ale_wav.cpp" >&2; exit 1; }
fi
"$H/make_ale_wav" "$F/call.wav" 30 1 4 > "$F/call.words" || { echo "make_ale_wav failed" >&2; exit 1; }
python3 -I "$REPO/tests/make_iq.py" "$F/iq.cs16" --rate 256000 --center-khz 5000 --secs 16 --noise-dbfs -60 \
  "$F/call.wav:5050:-30:1" "$F/call.wav:5050:-30:8" >&2 || { echo "make_iq.py failed" >&2; exit 1; }
printf 'rate 256000\ndwell 4\nwindow 5000000 5050000\n' > "$F/replay.plan"
echo 5000000 > "$F/tuner_hz"
: > "$F/run"
data_out
/usr/sbin/debugfs -w "$RUN/data.img" -f - > "$RUN/debugfs.log" 2>&1 <<EOF
mkdir local
mkdir local/replay
cd local/replay
write $F/iq.cs16 iq.cs16
write $F/replay.plan replay.plan
write $F/tuner_hz tuner_hz
write $F/run run
EOF
/usr/sbin/debugfs -R 'ls -l /local/replay' "$RUN/data.img" 2>/dev/null | grep -q ' run' \
  || { echo "fixture not written into the data partition (see $RUN/debugfs.log)" >&2; exit 1; }

# The message core's fixture: its settings and a database made with the image's binary.
if [ -n "$CORE_BIN" ]; then
  say "making the message core's fixture with $CORE_BIN (made-up stations STA-B, STA-C)"
  C=$F/core
  mkdir -p "$C/db" "$C/captures"
  # No tx-cmd: the image fixes it, and appliance-core-launch refuses a file that sets it.
  printf 'station = STA-B\ntx-mode = 600S\nlink-gate = no\n' > "$F/appliance.conf"
  CP=$(python3 -I -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')
  # Held here by --link-gate with no link, so it is still queued when the box starts.
  "$CORE_BIN" --station STA-B --tx-mode 600S --tx-cmd /bin/false --captures "$C/captures" --db-dir "$C/db" \
    --api-port "$CP" --link-socket "$C/no-link.sock" --link-gate > "$C/core.log" 2>&1 &
  CPID=$!
  NET_AT=$(date -u -d '+2 min' +%H%M)
  NET_EPOCH=$(date -u -d "${NET_AT:0:2}:${NET_AT:2:2}" +%s)
  [ "$NET_EPOCH" -ge "$(( $(date +%s) - 60 ))" ] || NET_EPOCH=$((NET_EPOCH + 86400))  # past midnight
  python3 -I - "$REPO/tools" "$CP" "$NET_AT" > "$C/fixture.txt" 2>&1 <<'PYEOF'
import sys, time
sys.path.insert(0, sys.argv[1])
import gale_msg
port = int(sys.argv[2])
for _ in range(100):
    if gale_msg.status(port).get("ok"):
        break
    time.sleep(0.1)
else:
    sys.exit("the core did not answer")
r = gale_msg.send(port, "STA-C", "R", "FAKE IMAGE TEST MESSAGE")
print("send", r)
r2 = gale_msg.request(port, {"cmd": "sched_put", "name": "FAKE IMAGE NET", "days": "DAILY", "time": sys.argv[3],
                             "minutes": "60", "roster": "STA-C", "auto_open": "yes"})
print("sched_put", r2)
q = gale_msg.listing(port, 5)
print("list", q)
sys.exit(0 if r.get("ok") and r2.get("ok") and len(q.get("messages") or []) == 1 else 1)
PYEOF
  FRC=$?
  kill -TERM "$CPID"; wait "$CPID" 2>/dev/null
  [ "$FRC" = 0 ] && [ -f "$C/db/STA-B.db" ] || { echo "core fixture failed (see $C/fixture.txt, $C/core.log)" >&2; exit 1; }
  CORE_DBS=$(cd "$C/db" && ls STA-B.db*)
  {
    echo "cd /local"
    echo "write $F/appliance.conf appliance.conf"
    echo "mkdir core"
    echo "cd core"
    for f in $CORE_DBS; do echo "write $C/db/$f $f"; echo "sif $f uid 1000"; echo "sif $f gid 1000"; done
  } | /usr/sbin/debugfs -w "$RUN/data.img" -f - >> "$RUN/debugfs.log" 2>&1
  /usr/sbin/debugfs -R 'ls -l /local/core' "$RUN/data.img" 2>/dev/null | grep -q 'STA-B.db' \
    || { echo "core fixture not written into the data partition (see $RUN/debugfs.log)" >&2; exit 1; }
fi
data_in

# ---- Boot 1: first boot, the replay ----------------------------------------------------
say "boot 1 (first boot, replay fixture on the data partition)"
boot 1
if ! wait_for 1 'GALE-SELFCHECK BEGIN.*seq=1' 300; then
  check "boot 1: self-check report on the serial console" 1
  power_cut; echo "test_image_qemu: FAIL (no report; see $RUN/serial-1.log)"; exit 1
fi
BOOT_S=$(python3 -I -c "import time; print(f'{time.time() - $T_START:.1f}')")
wait_for 1 'GALE-SELFCHECK END.*seq=1' 120
report 1 1
# A replay still playing when the first report was made gets a second report.
if val 1 replay | grep -qw run; then
  say "boot 1: replay playing; waiting for the second report"
  wait_for 1 'GALE-SELFCHECK END.*seq=2' 660
  report 1 2
fi
say "boot 1: report in $BOOT_S s after QEMU start; $(val 1 boot_time)"
core_checks 1
W1=$(val 1 words) S1=$(val 1 words_sha256)
check "boot 1: replay played once ($(val 1 replay | tr -s ' '))" "$(val 1 replay | grep -q 'done\.' && ! val 1 replay | grep -qw run; echo $?)"
check "boot 1: words from the replay in local/words.jsonl ($W1)" "$([ "${W1:-0}" -gt 0 ]; echo $?)"
# gale-term shows addresses without the @ fill: G@6 -> @8U reads "G6 -> 8U".
NC=$(grep -cE ' G6 -> 8U +call +5050\.000 ' "$RUN/screen-1.txt")
check "boot 1: both replayed calls on gale-term's screen, G6 -> 8U on 5050.000 (details view, --once: $NC rows)" \
  "$([ "$NC" = 2 ]; echo $?)"
if [ "$SDR" = 0 ]; then
  check "boot 1: ale-scan active in its no-radio state ($(val 1 scan_status))" \
    "$(val 1 unit_ale-scan | grep -q '^active' && [ "$(val 1 scan_status)" = 'no radio: SDRplay API not in this image' ]; echo $?)"
  check "boot 1: the scanner log says no radio, for gale-term ($(val 1 scan_log_last))" "$(val 1 scan_log_last | grep -q '^stopped; no radio'; echo $?)"
else
  check "boot 1: ale-scan linked against the image's SDRplay library ($(val 1 scan_ldd))" \
    "$(val 1 scan_ldd | grep -q '^libsdrplay_api\.so\.3 => /usr/local/lib/libsdrplay_api\.so\.3 '; echo $?)"
  check "boot 1: sdrplay.service in the image, never enabled, not started without a plan ($(val 1 unit_sdrplay); starts $(val 1 sdrplay_starts))" \
    "$(val 1 unit_sdrplay | grep -q '^inactive .* file=/usr/lib/systemd/system/sdrplay.service state=static$' && [ "$(val 1 sdrplay_starts)" = 0 ]; echo $?)"
  check "boot 1: ale-scan active, past no radio, in its no-plan state ($(val 1 scan_status); restarts $(val 1 unit_ale-scan | sed 's/.*restarts=//'))" \
    "$(val 1 unit_ale-scan | grep -q '^active .* restarts=0$' && [ "$(val 1 scan_status)" = 'no plan: no local/plans/scan.plan' ]; echo $?)"
  check "boot 1: the scanner log says no plan, for gale-term ($(val 1 scan_log_last))" "$(val 1 scan_log_last | grep -q '^stopped; no plan: '; echo $?)"
fi
# Replay words carry ale-scan's replay clock (t0 1700000000), which lqa_db.py skips by
# design (MIN_UNIX, tools/lqa_db.py:34), so the database holds no transmission here.
check "boot 1: LQA database made, $(val 1 lqa_integrity) (replay words are not air: none expected)" \
  "$(val 1 lqa_integrity | grep -q '^ok transmissions='; echo $?)"
if [ -n "$CORE_BIN" ]; then
  check "boot 1: gale-term reads the core: Messages header $(grep -o 'MESSAGES[^+]*core q[0-9]* s[0-9]* a[0-9]* f[0-9]* in[0-9]*' "$RUN/screen-1.txt" | head -1 | cut -c1-60)" \
    "$(grep -q 'MESSAGES.*core q[0-9]' "$RUN/screen-1.txt"; echo $?)"
  check "boot 1: Send opens on the core route ($(grep -o 'route    core[^<]*< c: file' "$RUN/screen-1.txt" | head -1))" \
    "$(grep -q 'route    core  < c: file (gale-tx)' "$RUN/screen-1.txt"; echo $?)"
  # The screen above is the self-check's own gale-term, drawn with its own --core-port.
  # The real tty1 process must have it too.
  check "boot 1: tty1's gale-term runs with --core-port 4100 ($(val 1 tty1 | grep -o -- '--core-port [0-9]*' | head -1))" \
    "$(val 1 tty1 | grep -q -- '--core-port 4100\b'; echo $?)"
  check "boot 1: the fixture message tried on the box ($(val 1 core_list | cut -c1-60); log: $(val 1 core_log | tr '|' '\n' | grep -m1 'attempt' | cut -c1-60))" \
    "$(val 1 core_list | grep -q 'STA-C .*FAKE IMAGE TEST MESSAGE' && val 1 core_log | grep -q 'attempt'; echo $?)"
fi
C=$(shot 1)
check "boot 1: QEMU screendump of tty1 is not blank ($C colours sampled, tty1-1.png)" "$([ "$C" -ge 2 ]; echo $?)"
FIRST_BOOT_S=$BOOT_S
BOOTS_S=()

# ---- Power cuts ----------------------------------------------------------------------------
n=1
for c in $(seq "$CUTS"); do
  say "power cut $c (kill -9 QEMU during boot $n)"
  power_cut
  n=$((n + 1))
  if [ "$c" = "$CUTS" ] && [ -n "$CORE_BIN" ]; then  # the box's net opens at NET_AT: boot past it
    while [ "$(date +%s)" -lt $((NET_EPOCH + 10)) ]; do sleep 5; done
  fi
  boot $n
  if ! wait_for $n "GALE-SELFCHECK END.*seq=1" 300; then
    check "boot $n (after power cut $c): self-check report" 1
    power_cut; continue
  fi
  BOOTS_S+=("$(python3 -I -c "import time; print(f'{time.time() - $T_START:.1f}')")")
  report $n 1
  core_checks $n
  check "boot $n (after cut $c): boot record of the cut boot kept ($(val $n prev_boot_record | cut -c1-30)), $(val $n boots_logged) boots logged" \
    "$(val $n prev_boot_record | grep -q '^present' && [ "$(val $n boots_logged)" = $n ]; echo $?)"
  check "boot $n (after cut $c): word log intact ($(val $n words) words, as boot 1: $W1)" \
    "$([ -n "$W1" ] && [ "$(val $n words)" = "$W1" ] && [ "$(val $n words_sha256)" = "$S1" ]; echo $?)"
  check "boot $n (after cut $c): LQA database $(val $n lqa_integrity)" "$(val $n lqa_integrity | grep -q '^ok '; echo $?)"
  check "boot $n (after cut $c): data partition mounted ($(val $n data_mount)); kernel: $(val $n ext4_kernel | grep -o 'recovery complete' | head -1)" \
    "$(val $n data_mount | grep -qw active && val $n data_mount | grep -qw success; echo $?)"
  shot $n > /dev/null
done

if [ -n "$CORE_BIN" ]; then
  check "boot $n: the box's schedule opened FAKE IMAGE NET at ${NET_AT}Z (net: $(val $n core_net); log: $(val $n core_log_net | cut -c1-60))" \
    "$(val $n core_net | grep -q '^open NET-' && val $n core_log_net | grep -q '^scheduled net FAKE IMAGE NET opened as NET-'; echo $?)"
fi

# ---- The self-check's read of the core's database, with the core not running ------------
# appliance.conf with tx-cmd set (bad), or with the transmit route set to the 5066 node
# (bad-link: link = s5066): appliance-core-launch refuses it ("bad settings") and never
# starts the core, so the self-check is the only thing that opens the database.
set_conf() {  # good|bad|bad-link: local/appliance.conf in RUN/data.img
  local f=$F/appliance.conf
  if [ "$1" = bad ]; then f=$F/appliance-bad.conf; { cat "$F/appliance.conf"; echo "tx-cmd = /bin/false"; } > "$f"; fi
  if [ "$1" = bad-link ]; then f=$F/appliance-bad-link.conf; { cat "$F/appliance.conf"; echo "link = s5066"; } > "$f"; fi
  # After a power cut the journal holds the last writes. Replay it first, as the
  # kernel's mount would: replayed after debugfs's write, it puts the old file back.
  /usr/sbin/e2fsck -y -E journal_only "$RUN/data.img" >> "$RUN/debugfs.log" 2>&1
  printf 'cd /local\nrm appliance.conf\nwrite %s appliance.conf\n' "$f" | /usr/sbin/debugfs -w "$RUN/data.img" -f - >> "$RUN/debugfs.log" 2>&1
  check "appliance.conf set to the $1 settings in the data partition" \
    "$(/usr/sbin/debugfs -R 'cat /local/appliance.conf' "$RUN/data.img" 2>/dev/null | cmp -s - "$f"; echo $?)"
}
core_down_boot() {  # N WHAT MODE KEY: boot N with the core refused for KEY; the self-check's read of its database
  local n=$1 what=$2 mode=$3 key=$4 b a
  boot "$n"
  if ! wait_for "$n" "GALE-SELFCHECK END.*seq=1" 300; then
    check "boot $n ($what): self-check report" 1; return
  fi
  report "$n" 1
  b=$(val "$n" core_files_before) a=$(val "$n" core_files_after)
  echo "boot_$n ($what): core_files_before: $b" >> "$RUN/summary.txt"
  echo "boot_$n ($what): core_files_after:  $a" >> "$RUN/summary.txt"
  check "boot $n ($what): the core not started ($(val $n core_unit_status | cut -c1-50))" \
    "$(val $n core_unit_status | grep -q "^bad settings: $key is set"; echo $?)"
  check "boot $n ($what): the self-check read the database, $mode ($(val $n core_db))" \
    "$(val $n core_db | grep -qxF "STA-B.db ok messages=1 ($mode)"; echo $?)"
  if [ "$mode" = ro ]; then
    check "boot $n ($what): the killed core's -wal and -shm there before the read ($(echo "$b" | tr ';' '\n' | awk '{print $1}' | xargs))" \
      "$(echo "$b" | grep -q 'STA-B.db-wal ' && echo "$b" | grep -q 'STA-B.db-shm '; echo $?)"
  else
    check "boot $n ($what): no -wal or -shm before the read ($(echo "$b" | tr ';' '\n' | awk '{print $1}' | xargs))" \
      "$(! echo "$b" | grep -q 'STA-B.db-'; echo $?)"
  fi
  # Names, sizes, mtimes and sha256. The read makes no file and leaves the database and
  # its -wal as they were. Read-only (a -wal there), it may rebuild the -shm, the WAL
  # index (measured after a power cut: 4096 bytes before, 32768 after): reported, allowed.
  # Read-only and immutable, nothing at all changes.
  local keep_b keep_a shm_b shm_a
  keep_b=$(echo "$b" | tr ';' '\n' | sed 's/^ //' | grep -v '^STA-B.db-shm ')
  keep_a=$(echo "$a" | tr ';' '\n' | sed 's/^ //' | grep -v '^STA-B.db-shm ')
  shm_b=$(echo "$b" | tr ';' '\n' | sed -n 's/^ *STA-B.db-shm //p') shm_a=$(echo "$a" | tr ';' '\n' | sed -n 's/^ *STA-B.db-shm //p')
  if [ "$mode" = ro ]; then
    check "boot $n ($what): the read made no file and left the database and its -wal as they were (names, sizes, mtimes, sha256); -shm before: ${shm_b:-none}, after: ${shm_a:-none}" \
      "$([ -n "$b" ] && [ "$keep_b" = "$keep_a" ] && [ -n "$shm_b" ] && [ -n "$shm_a" ]; echo $?)"
  else
    check "boot $n ($what): local/core the same after the read (files, sizes, mtimes, sha256)" \
      "$([ -n "$b" ] && [ "$b" = "$a" ]; echo $?)"
  fi
}
if [ -n "$CORE_BIN" ]; then
  # A killed core: the power cut under the running core leaves its -wal and -shm, as
  # a SIGKILL would. (There is no shell on the box to send one.)
  say "power cut under the running core (boot $n); next boot with the core refused"
  power_cut
  data_out; set_conf bad; data_in
  n=$((n + 1))
  core_down_boot $n "killed core" ro tx-cmd
fi

# ---- The last boot: clean power-off, then fsck here ------------------------------------
say "ACPI power-off of boot $n"
mon system_powerdown
for _ in $(seq 120); do kill -0 "$QPID" 2>/dev/null || break; sleep 1; done
if kill -0 "$QPID" 2>/dev/null; then
  check "boot $n: clean power-off within 120 s" 1
  power_cut
else
  check "boot $n: clean power-off within 120 s" 0
fi
data_out
E=$(/usr/sbin/e2fsck -fn "$RUN/data.img" 2>&1); RC=$?
echo "$E" > "$RUN/e2fsck.log"
check "data partition: e2fsck -fn after $CUTS power cuts and a clean power-off (exit $RC)" "$RC"
if [ -n "$CORE_BIN" ]; then
  # After every attempt on every boot: nothing for the air in the core's outbox
  # (local/core/*-outbox/, where the core moves a whole burst WAV).
  rm -rf "$RUN/core-after"; mkdir -p "$RUN/core-after"
  /usr/sbin/debugfs -R "rdump /local/core $RUN/core-after" "$RUN/data.img" > "$RUN/core-after.log" 2>&1
  OB=$(find "$RUN/core-after/core" -mindepth 1 -maxdepth 1 -type d -name '*-outbox' 2>/dev/null | wc -l)
  NW=$(find "$RUN/core-after/core" -mindepth 2 -path '*-outbox/*' -iname '*.wav*' 2>/dev/null | wc -l)
  check "core outbox: no WAV after the attempts ($OB outbox directory, $NW WAV files; $RUN/core-after)" \
    "$([ "$OB" -ge 1 ] && [ "$NW" = 0 ]; echo $?)"
fi
if [ -n "$CORE_BIN" ]; then
  # A core stopped cleanly: one boot with the core, an ACPI power-off (systemd stops it),
  # then a boot with the core refused. With no -wal left, the self-check reads immutable.
  set_conf good; data_in
  n=$((n + 1))
  say "boot $n: the core running, then an ACPI power-off"
  boot $n
  if wait_for $n "GALE-SELFCHECK END.*seq=1" 300; then
    report $n 1
    check "boot $n: message core active again ($(val $n core_unit_status | cut -c1-50)), $(val $n core_db)" \
      "$(val $n unit_appliance-core | grep -q '^active' && val $n core_db | grep -qxF 'STA-B.db ok messages=1 (ro)'; echo $?)"
  else
    check "boot $n: self-check report" 1
  fi
  mon system_powerdown
  for _ in $(seq 120); do kill -0 "$QPID" 2>/dev/null || break; sleep 1; done
  kill -0 "$QPID" 2>/dev/null && power_cut
  data_out
  echo "after boot $n's power-off: $(/usr/sbin/debugfs -R 'ls /local/core' "$RUN/data.img" 2>/dev/null | tr -s ' \n' ' ')" >> "$RUN/summary.txt"
  set_conf bad-link; data_in
  n=$((n + 1))
  core_down_boot $n "core stopped cleanly" ro,immutable link
  mon system_powerdown
  for _ in $(seq 120); do kill -0 "$QPID" 2>/dev/null || break; sleep 1; done
  kill -0 "$QPID" 2>/dev/null && power_cut
fi

# ---- A private image: a boot with a scan plan, and no RSP2 ----------------------------------
# The plan is the replay's test-only window (tests/e2e_replay_test.py:52), never a real
# channel. QEMU has no RSP2, so this shows the API and its service working up to the
# device search, and the state the launcher then keeps. It cannot show the radio.
if [ "$SDR" = 1 ]; then
  data_out
  [ -n "$CORE_BIN" ] && set_conf good
  /usr/sbin/e2fsck -y -E journal_only "$RUN/data.img" >> "$RUN/debugfs.log" 2>&1
  cp "$F/replay.plan" "$F/scan.plan"
  printf 'cd /local\nmkdir plans\ncd plans\nwrite %s scan.plan\nsif scan.plan uid 1000\nsif scan.plan gid 1000\n' "$F/scan.plan" \
    | /usr/sbin/debugfs -w "$RUN/data.img" -f - >> "$RUN/debugfs.log" 2>&1
  check "radio boot: local/plans/scan.plan written (the replay's test-only window)" \
    "$(/usr/sbin/debugfs -R 'cat /local/plans/scan.plan' "$RUN/data.img" 2>/dev/null | cmp -s - "$F/scan.plan"; echo $?)"
  data_in
  n=$((n + 1))
  say "boot $n: a scan plan, no RSP2 (private image)"
  boot $n
  if wait_for $n "GALE-SELFCHECK END.*seq=3" 400; then
    report $n 1 "$n"
    report $n 2 "$n-45s"
    report $n 3 "$n-105s"
    core_checks $n
    for q in "$n-45s" "$n-105s"; do
      check "radio boot ($q): ale-scan active in no radio, no RSP2 found ($(val $q scan_status))" \
        "$(val $q unit_ale-scan | grep -q '^active' && [ "$(val $q scan_status)" = 'no radio: no RSP2 found (plug in the RSP2)' ] \
           && val $q radio_json | grep -q '"radio": "no radio", "why": "no RSP2 found (plug in the RSP2)"'; echo $?)"
      check "radio boot ($q): ale-scan's own error ($(val $q scan_err_last)); the launcher's last line ($(val $q scan_log_last | cut -c1-60))" \
        "$(val $q scan_err_last | grep -qx 'ale-scan: no RSP2 found' && val $q scan_log_last | grep -q '^stopped; no radio: no RSP2 found'; echo $?)"
      check "radio boot ($q): no loop: one try at the radio ($(val $q scan_radio_tries)), sdrplay.service started once ($(val $q sdrplay_starts)), ale-scan restarts 0 ($(val $q unit_ale-scan))" \
        "$([ "$(val $q scan_radio_tries)" = 1 ] && [ "$(val $q sdrplay_starts)" = 1 ] && val $q unit_ale-scan | grep -q '^active .* restarts=0$'; echo $?)"
      check "radio boot ($q): sdrplay.service stopped, not failed ($(val $q unit_sdrplay | cut -d' ' -f1-3)); failed units: none ($(val $q failed_units)), system $(val $q system_state)" \
        "$(val $q unit_sdrplay | grep -q '^inactive ' && [ -z "$(val $q failed_units | tr -d ' ')" ] && [ "$(val $q system_state)" = running ]; echo $?)"
    done
    check "radio boot: gale-term shows NO RADIO and the why ($(grep -o 'No radio - [^|]*' "$RUN/screen-$n-105s.txt" | head -1 | sed 's/ *$//'))" \
      "$(grep -q 'NO RADIO' "$RUN/screen-$n-105s.txt" && grep -q 'No radio - no RSP2 found' "$RUN/screen-$n-105s.txt"; echo $?)"
    echo "radio_boot: journal_sdrplay: $(val "$n-105s" journal_sdrplay)" >> "$RUN/summary.txt"
    echo "radio_boot: journal_ale-scan: $(val "$n-105s" journal_ale-scan)" >> "$RUN/summary.txt"
    echo "radio_boot: unit_sdrplay: $(val "$n-105s" unit_sdrplay)" >> "$RUN/summary.txt"
  else
    check "radio boot $n: the self-check's three reports" 1
  fi
  shot $n > /dev/null
  mon system_powerdown
  for _ in $(seq 120); do kill -0 "$QPID" 2>/dev/null || break; sleep 1; done
  kill -0 "$QPID" 2>/dev/null && power_cut
fi
rm -f "$RUN/data.img"

{
  echo "image: $IMAGE"
  echo "run: $RUN"
  echo "first_boot_report_s: $FIRST_BOOT_S"
  echo "later_boot_report_s: ${BOOTS_S[*]}"
  echo "systemd_analyze_boot1: $(val 1 boot_time)"
  for b in $(seq 2 $n); do echo "systemd_analyze_boot$b: $(val $b boot_time)"; done
} | tee -a "$RUN/summary.txt" >&2

if [ ${#FAILS[@]} = 0 ]; then
  echo "test_image_qemu: PASS ($PASS checks)"
  exit 0
fi
echo "test_image_qemu: FAIL (${#FAILS[@]} of $((PASS + ${#FAILS[@]})) checks)"
exit 1
