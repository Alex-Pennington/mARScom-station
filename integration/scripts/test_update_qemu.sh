#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# M6's exit test in QEMU: an update pushed from munin applies, and a broken update rolls
# back by itself through boot counting (docs/factory-image.md, Updates).
#
#   scripts/test_update_qemu.sh --base RAW --update RAW --broken RAW --broken-root RAW --key KEY
#                               [--mem MB] [--tcg]
#
# --base, --update, --broken and --broken-root are four images from scripts/build_image.sh,
# built in that order (so their versions rise) with the same --ssh-key KEY.pub: --broken
# with --fault gale-term, a root whose gale-term never stays up; --broken-root with --fault
# root, a UKI whose root never appears in the initrd. --key is the private key.
#
# Unlike scripts/test_image_qemu.sh, the box has a network here: QEMU user-mode
# networking, with the guest's ssh port forwarded to a 127.0.0.1 port on munin, the only
# way in. QEMU runs with -no-reboot, so every reboot of the box ends QEMU, and each boot
# is one QEMU run with its own serial log (serial-N.log). The original images are never
# written: the box is a sparse copy of --base under .tmp/test-update/RUN/.
#
# Before the first boot, a marker file (1 MiB of random bytes) is written into the data
# partition here (debugfs), and the partition's GPT entry and ext4 UUID are noted.
#   boot 1     the base image: slot A, entry not counted (assessment clean), sshd up with
#              the key; push_update.sh --status reads slot B as _empty
#   push       scripts/push_update.sh --update into slot B, --reboot
#   boot 2     the update's counted entry (+3, one try used): slot B, its version, the
#              boot check OK, systemd-bless-boot marks it good, the UKI loses its counter
#   boot 3     a plain reboot: the update again, now a settled entry (assessment clean)
#   push       scripts/push_update.sh --broken into slot A (over the base), --reboot
#   boots 4-6  the broken update's three tries: each boots it, the boot check fails, the
#              box reboots by itself
#   boot 7     systemd-boot falls back by itself: the update on slot B again, clean; the
#              broken entry's UKI shows +0-3 (no tries left)
#   push       scripts/push_update.sh --broken-root into slot A (over --broken), --reboot
#   boots 8-10 its three tries: each time the initrd waits out the root device, enters
#              emergency mode, and image/boot-try's drop-in reboots it 15 s later
#              (GALE-BOOT-TRY on the console), with the entry +3, +2-1, +1-2
#   boot 11    systemd-boot falls back by itself to the update on slot B again; the
#              broken-root UKI shows +0-3
#   after      ACPI power-off; here: e2fsck -fn on the data partition, the marker file, the
#              partition's GPT entry and ext4 UUID as before the first boot
# On every boot after the first: the marker file reads back the same, the data
# partition's ext4 UUID is the same, the previous boot's record is in local/boots.log,
# and the box's ssh host key is the one munin saw first (strict known_hosts). A failed
# try may or may not log its boot: the self-check races the try's own reboot.
# The run directory keeps everything (disk.raw, data.img, logs); nothing is deleted.
# Prints one line per check and "test_update_qemu: PASS (N checks)"; exit 0 when every
# check passes, 1 otherwise.
set -uo pipefail

BASE= UPD= BROKEN= BROOT= KEY= MEM=2048 ACCEPT=(-machine q35,accel=kvm -cpu host) TMUL=1
while [ $# -gt 0 ]; do
  case $1 in
    --base) BASE=$2; shift 2 ;;
    --update) UPD=$2; shift 2 ;;
    --broken) BROKEN=$2; shift 2 ;;
    --broken-root) BROOT=$2; shift 2 ;;
    --key) KEY=$2; shift 2 ;;
    --mem) MEM=$2; shift 2 ;;
    --tcg) ACCEPT=(-machine q35,accel=tcg -cpu max); TMUL=4; shift ;;
    -h|--help) sed -n '3,48p' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
for f in "$BASE" "$UPD" "$BROKEN" "$BROOT" "$KEY"; do [ -n "$f" ] && [ -f "$f" ] || { echo "need --base, --update, --broken, --broken-root and --key (files)" >&2; exit 2; }; done
REPO=$(cd "$(dirname "$0")/.." && pwd)
T=$REPO/.tmp
export PATH=$PATH:/usr/sbin:/sbin
OVMF_CODE=/usr/share/OVMF/OVMF_CODE_4M.fd OVMF_VARS=/usr/share/OVMF/OVMF_VARS_4M.fd
for f in "$OVMF_CODE" "$OVMF_VARS"; do [ -f "$f" ] || { echo "no $f (package ovmf)" >&2; exit 2; }; done
RUN=$T/test-update/$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p "$RUN" "$T/tmp"
export TMPDIR=$T/tmp
say() { echo "[test_update_qemu] $(date -u +%H:%M:%SZ) $*" >&2; }
PASS=0 FAILS=()
check() {  # WHAT OK(0/1)
  if [ "$2" = 0 ]; then PASS=$((PASS + 1)); echo "ok   $1"; else FAILS+=("$1"); echo "FAIL $1"; fi
}
finish() {
  [ -z "$QPID" ] || kill_qemu
  { echo "run: $RUN"; echo "base: $BASE"; echo "update: $UPD"; echo "broken: $BROKEN"; } >> "$RUN/summary.txt"
  if [ ${#FAILS[@]} = 0 ]; then echo "test_update_qemu: PASS ($PASS checks)"; exit 0; fi
  echo "test_update_qemu: FAIL (${#FAILS[@]} of $((PASS + ${#FAILS[@]})) checks)"; exit 1
}

# ---- The images' versions and root hashes, here --------------------------------------------
uki_info() {  # RAW TAG: "VERSION ROOTHASH" of the image's one UKI (copied to RUN/uki-TAG.efi)
  local off
  off=$(sfdisk -J "$1" | python3 -I -c '
import json, sys
t = json.load(sys.stdin)["partitiontable"]
print([p["start"] * t.get("sectorsize", 512) for p in t["partitions"] if p["type"].upper() == "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"][0])')
  local n; n=$(mdir -b -i "$1@@$off" ::/EFI/Linux | grep -i '\.efi$' | head -1)
  mcopy -n -i "$1@@$off" "$n" "$RUN/uki-$2.efi"
  python3 -I - "$RUN/uki-$2.efi" <<'PY'
import re, struct, sys
d = open(sys.argv[1], "rb").read()
pe = struct.unpack_from("<I", d, 0x3c)[0]; n = struct.unpack_from("<H", d, pe + 6)[0]; opt = struct.unpack_from("<H", d, pe + 20)[0]
s = {}
for i in range(n):
    name, vsize, _, rsize, rptr = struct.unpack_from("<8sIIII", d, pe + 24 + opt + 40 * i)
    s[name.rstrip(b"\0").decode()] = d[rptr:rptr + min(vsize, rsize)].decode("utf-8", "replace")
v = re.search(r'^IMAGE_VERSION="?([^"\n]*)', s[".osrel"], re.M).group(1)
print(v, re.search(r"roothash=([0-9a-f]+)", s[".cmdline"]).group(1))
PY
}
read -r V1 RH1 < <(uki_info "$BASE" base)
read -r V2 RH2 < <(uki_info "$UPD" update)
read -r V3 RH3 < <(uki_info "$BROKEN" broken)
read -r V4 RH4 < <(uki_info "$BROOT" brokenroot)
say "base $V1, update $V2, broken $V3"
check "images: versions rise base < update < broken < broken-root ($V1 < $V2 < $V3 < $V4)" \
  "$([ "$(printf '%s\n' "$V4" "$V3" "$V1" "$V2" | sort -V | xargs)" = "$V1 $V2 $V3 $V4" ] && [ "$V1" != "$V2" ] && [ "$V2" != "$V3" ] && [ "$V3" != "$V4" ]; echo $?)"
check "broken-root image: its UKI's command line keeps the image's own and adds the fault ($(grep -ao 'systemd.verity_root_data=[^ ]*' "$RUN/uki-brokenroot.efi" | head -1))" \
  "$(c=$(grep -ao 'roothash=[^[:cntrl:]]*' "$RUN/uki-brokenroot.efi" | head -1); for w in console=ttyS0,115200 systemd.volatile=state root=/dev/mapper/root panic=10 \
       systemd.verity_root_data=/dev/disk/by-partuuid/00000000-0000-4000-8000-00000000fa17; do case " $c " in *" $w "*) ;; *) exit 1 ;; esac; done; echo 0)"
uuid_of() { echo "${1:0:8}-${1:8:4}-${1:12:4}-${1:16:4}-${1:20:12}"; }

# ---- The box: a copy of the base image, a marker in its data partition -----------------------
say "copying $BASE to $RUN/disk.raw (sparse)"
cp --sparse=always "$BASE" "$RUN/disk.raw"
cp "$OVMF_VARS" "$RUN/ovmf_vars.fd"
data_entry() {  # the gale-data partition's GPT entry: start size uuid name
  sfdisk -J "$RUN/disk.raw" | python3 -I -c '
import json, sys
t = json.load(sys.stdin)["partitiontable"]
p = [p for p in t["partitions"] if p.get("name") == "gale-data"]
print("%d %d %s %s" % (p[0]["start"], p[0]["size"], p[0]["uuid"], p[0]["name"]) if len(p) == 1 else "none")'
}
DATA0=$(data_entry)
read -r DSTART DSIZE _ <<< "$DATA0"
DSTART=$((DSTART * 512)) DSIZE=$((DSIZE * 512))
data_out() { dd if="$RUN/disk.raw" of="$RUN/data.img" bs=4M iflag=skip_bytes,count_bytes skip="$DSTART" count="$DSIZE" status=none; }
data_in() { dd if="$RUN/data.img" of="$RUN/disk.raw" bs=4M oflag=seek_bytes seek="$DSTART" conv=notrunc,sparse status=none; }
fs_uuid() { dumpe2fs -h "$RUN/data.img" 2>/dev/null | sed -n 's/^Filesystem UUID: *//p'; }
head -c 1048576 /dev/urandom > "$RUN/m6-marker"
MSHA=$(sha256sum < "$RUN/m6-marker" | cut -d' ' -f1)
data_out
debugfs -w -R "write $RUN/m6-marker m6-marker" "$RUN/data.img" > "$RUN/debugfs.log" 2>&1
FSU0=$(fs_uuid)
data_in
check "before boot 1: marker written to the data partition (sha256 ${MSHA:0:16}...), ext4 UUID $FSU0, GPT entry: $DATA0" \
  "$([ "$(debugfs -R 'cat /m6-marker' "$RUN/data.img" 2>/dev/null | sha256sum | cut -d' ' -f1)" = "$MSHA" ] && [ -n "$FSU0" ]; echo $?)"

# ---- One boot ---------------------------------------------------------------------------------
PORT=$(python3 -I -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')
KH=$RUN/known_hosts
QPID= N=0
boot() {  # start QEMU for boot N+1
  N=$((N + 1))
  qemu-system-x86_64 "${ACCEPT[@]}" -smp 4 -m "$MEM" -no-reboot \
    -drive if=pflash,format=raw,readonly=on,file="$OVMF_CODE" \
    -drive if=pflash,format=raw,file="$RUN/ovmf_vars.fd" \
    -drive file="$RUN/disk.raw",if=virtio,format=raw,cache=writeback \
    -nic user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:$PORT-:22 -vga std -display none \
    -serial file:"$RUN/serial-$N.log" -monitor unix:"$RUN/mon-$N.sock",server,nowait \
    -pidfile "$RUN/qemu.pid" -daemonize
  QPID=$(cat "$RUN/qemu.pid")
  say "boot $N (QEMU pid $QPID, ssh 127.0.0.1:$PORT)"
}
wait_for() {  # PATTERN TIMEOUT_S: PATTERN in this boot's serial log
  local i
  for i in $(seq $(($2 * TMUL))); do
    grep -qa -- "$1" "$RUN/serial-$N.log" 2>/dev/null && return 0
    kill -0 "$QPID" 2>/dev/null || { grep -qa -- "$1" "$RUN/serial-$N.log" 2>/dev/null; return; }
    sleep 1
  done
  return 1
}
wait_exit() {  # TIMEOUT_S: QEMU ends (the box rebooted or powered off, -no-reboot)
  local i
  for i in $(seq $(($1 * TMUL))); do kill -0 "$QPID" 2>/dev/null || return 0; sleep 1; done
  return 1
}
kill_qemu() { kill -9 "$QPID" 2>/dev/null; for _ in $(seq 20); do kill -0 "$QPID" 2>/dev/null || break; sleep 0.2; done; }
mon() {  # COMMAND to the QEMU monitor
  python3 -I - "$RUN/mon-$N.sock" "$1" <<'EOF'
import socket, sys, time
s = socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); s.settimeout(5); time.sleep(0.2)
try: s.recv(65536)
except OSError: pass
s.sendall((sys.argv[2] + "\n").encode()); time.sleep(1)
EOF
}
report() {  # the self-check's first report of this boot, to RUN/report-N.txt
  tr -d '\r' < "$RUN/serial-$N.log" | sed -E 's/^\[ *[0-9.]+\] gale-selfcheck\[[0-9]+\]: //' | awk '
    /GALE-SELFCHECK BEGIN/ && /seq=1/ {on = 1; buf = ""}
    on {buf = buf $0 "\n"}
    /GALE-SELFCHECK END/ && /seq=1/ && on {on = 0; last = buf}
    END {printf "%s", last}' > "$RUN/report-$N.txt"
}
val() { sed -n "s/^$1: //p" "$RUN/report-$N.txt" | head -1; }
SSHC=(ssh -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=5 -o UserKnownHostsFile="$KH"
      -o StrictHostKeyChecking=yes -p "$PORT" root@127.0.0.1)
box() { "${SSHC[@]}" "$@"; }
PUSH=("$REPO/scripts/push_update.sh" --key "$KEY" --port "$PORT" --known-hosts "$KH")
wait_ssh() {  # TIMEOUT_S. The first contact (no known_hosts yet) trusts the key it sees; later, strict.
  local i first=()
  [ -s "$KH" ] || first=(-o StrictHostKeyChecking=accept-new)
  for i in $(seq $(($1 * TMUL))); do ssh "${first[@]}" "${SSHC[@]:1}" -n true 2>/dev/null && return 0; kill -0 "$QPID" 2>/dev/null || return 1; sleep 1; done
  return 1
}
status() {  # TAG: push_update.sh --status to RUN/status-TAG.txt
  "${PUSH[@]}" --status 127.0.0.1 > "$RUN/status-$1.txt" 2> "$RUN/status-$1.err"
}
up() {  # WHAT: the self-check report and ssh, for this boot
  if ! wait_for 'GALE-SELFCHECK END.*seq=1' 300; then
    check "boot $N ($1): self-check report on the serial console" 1; return 1
  fi
  report
  wait_ssh 120 || { check "boot $N ($1): ssh answers with the key, host key as known" 1; return 1; }
  return 0
}
LOGGED=1
data_checks() {  # WHAT MIN MAX: on the running box, after the first boot; boots logged MIN..MAX
  local m u n
  m=$(box "sha256sum < /var/lib/gale/m6-marker" 2>/dev/null | cut -d' ' -f1)
  u=$(box "blkid -s UUID -o value /dev/disk/by-partlabel/gale-data" 2>/dev/null)
  n=$(val boots_logged)
  check "boot $N ($1): data partition kept: marker the same (${m:0:16}...), ext4 UUID the same ($u), previous boot's record $(val prev_boot_record | cut -c1-18), $n boots logged ($2 to $3)" \
    "$([ "$m" = "$MSHA" ] && [ "$u" = "$FSU0" ] && val prev_boot_record | grep -q '^present' && [ "${n:-0}" -ge "$2" ] && [ "${n:-0}" -le "$3" ]; echo $?)"
  LOGGED=${n:-$LOGGED}
}
common() {  # WHAT: every healthy boot
  check "boot $N ($1): multi-user, system $(val system_state), no failed unit ($(val failed_units)), tty1 gale-term ($(val tty1 | cut -c1-40))" \
    "$([ "$(val multi_user)" = active ] && [ "$(val system_state)" = running ] && [ -z "$(val failed_units | tr -d ' ')" ] \
       && val tty1 | grep -q '^gale python3 .*gale_term\.py'; echo $?)"
  check "boot $N ($1): root read-only verity ($(val root_source), $(val verity), write $(val root_write)); ssh $(val ssh | cut -d' ' -f1)" \
    "$([ "$(val root_source)" = /dev/mapper/root ] && [ "$(val verity)" = verity ] && [ "$(val root_write)" = refused ] \
       && val ssh | grep -q '^active SHA256:'; echo $?)"
}
slot_is() {  # VERSION ROOT_PART_NUMBER: the running slot's root partition and label
  local s; s=$(val root_slot)
  echo "$s" | grep -Eq "^/dev/[a-z0-9]*[a-z]$2 gale-root_$1 /dev/[a-z0-9]+ gale-verity_$1\$"
}

# ---- Boot 1: the base image ------------------------------------------------------------------
boot
if up "base"; then :; else finish; fi
check "boot 1 (base): version $(val image_version), slot $(val root_slot), entry $(val boot_entry), assessment $(val boot_assessment)" \
  "$([ "$(val image_version)" = "$V1" ] && slot_is "$V1" 2 && [ "$(val boot_assessment)" = clean ] \
     && val boot_entry | grep -q "^gale-terminal-.*$RH1\.efi$"; echo $?)"
common "base"
"${PUSH[@]}" --status --accept-new 127.0.0.1 > "$RUN/status-1.txt" 2> "$RUN/status-1.err"; rc=$?
HOSTKEY=$(ssh-keygen -l -f "$KH" 2>/dev/null | awk '{print $2}' | head -1)
check "boot 1: push_update.sh --status (exit $rc): running slot $(grep -o 'running slot: root [^ ]* ([^)]*)' "$RUN/status-1.txt" | cut -d' ' -f4-), other slot $(grep -o 'other slot: *root [^ ]* ([^)]*)' "$RUN/status-1.txt" | awk '{print $4, $5}'); host key $HOSTKEY" \
  "$([ "$rc" = 0 ] && grep -q 'other slot: *root [^ ]* (_empty)' "$RUN/status-1.txt" && [ -n "$HOSTKEY" ] \
     && [ "$(val ssh | cut -d' ' -f2)" = "$HOSTKEY" ]; echo $?)"
check "boot 1: no password or keyboard-interactive login offered (sshd -T on the box)" \
  "$(box 'sshd -T' 2>/dev/null | grep -Eqx 'passwordauthentication no' && box 'sshd -T' | grep -Eqx 'kbdinteractiveauthentication no' \
     && box 'sshd -T' | grep -Eqx 'permitrootlogin without-password|permitrootlogin prohibit-password' \
     && box 'sshd -T' | grep -Eqx 'authorizedkeysfile /etc/ssh/gale_authorized_keys'; echo $?)"

# ---- Push the update into slot B ----------------------------------------------------------------
say "push_update.sh: the update ($V2) into the other slot, then reboot"
T0=$(date +%s)
"${PUSH[@]}" --image "$UPD" --reboot 127.0.0.1 > "$RUN/push-update.out" 2> "$RUN/push-update.log"; rc=$?
check "push of the update (exit $rc, $(( $(date +%s) - T0 )) s): $(grep -o 'done: .*' "$RUN/push-update.log" | cut -c1-90)" \
  "$([ "$rc" = 0 ] && grep -q "done: slot .* holds version $V2, boot entry gale-terminal_$V2+3.efi" "$RUN/push-update.log"; echo $?)"
wait_exit 120; check "boot 1: the box rebooted after the push (QEMU ended)" "$?"
kill_qemu

# ---- Boot 2: the update's first try -------------------------------------------------------------
boot
if up "update, try 1"; then
  check "boot 2 (update, try 1): boot check passed ($(tr -d '\r' < "$RUN/serial-$N.log" | grep -ao 'GALE-BOOT-CHECK OK.*' | head -1 | cut -c1-70))" \
    "$(tr -d '\r' < "$RUN/serial-$N.log" | grep -qa "GALE-BOOT-CHECK BEGIN entry=gale-terminal_$V2.* assessment=indeterminate" \
       && tr -d '\r' < "$RUN/serial-$N.log" | grep -qa 'GALE-BOOT-CHECK OK'; echo $?)"
  check "boot 2: version $(val image_version), slot $(val root_slot), entry $(val boot_entry)" \
    "$([ "$(val image_version)" = "$V2" ] && slot_is "$V2" 4 && val boot_entry | grep -q "^gale-terminal_$V2"; echo $?)"
  common "update, try 1"
  for _ in $(seq 60); do a=$(box /usr/lib/systemd/systemd-bless-boot status 2>/dev/null); [ "$a" = good ] && break; sleep 2; done
  status 2
  check "boot 2: systemd-bless-boot marked the update good (status $a); its UKI lost the counter ($(grep -o "^    gale-terminal_$V2[^ ]*" "$RUN/status-2.txt" | head -1 | xargs))" \
    "$([ "$a" = good ] && grep -q "^    gale-terminal_$V2.efi roothash=$RH2 .* boots=running-slot" "$RUN/status-2.txt" \
       && grep -q "^    gale-terminal-.*$RH1.efi roothash=$RH1 .* boots=other-slot" "$RUN/status-2.txt"; echo $?)"
  data_checks "update, try 1" 2 2
fi
box "systemctl --no-block reboot" 2>/dev/null
wait_exit 120; check "boot 2: rebooted on request (QEMU ended)" "$?"
kill_qemu

# ---- Boot 3: the update again, now settled ------------------------------------------------------
boot
if up "update, settled"; then
  check "boot 3 (update, settled): version $(val image_version), slot $(val root_slot), entry $(val boot_entry), assessment $(val boot_assessment)" \
    "$([ "$(val image_version)" = "$V2" ] && slot_is "$V2" 4 && [ "$(val boot_entry)" = "gale-terminal_$V2.efi" ] \
       && [ "$(val boot_assessment)" = clean ]; echo $?)"
  common "update, settled"
  data_checks "update, settled" 3 3
fi

# ---- Push the broken update into slot A ----------------------------------------------------------
say "push_update.sh: the broken update ($V3) into the other slot (over the base), then reboot"
"${PUSH[@]}" --image "$BROKEN" --reboot 127.0.0.1 > "$RUN/push-broken.out" 2> "$RUN/push-broken.log"; rc=$?
check "push of the broken update (exit $rc): $(grep -o 'removing [^:]*' "$RUN/push-broken.log" | head -1 | cut -c1-60); $(grep -o 'done: .*' "$RUN/push-broken.log" | cut -c1-90)" \
  "$([ "$rc" = 0 ] && grep -q "done: slot .* holds version $V3, boot entry gale-terminal_$V3+3.efi" "$RUN/push-broken.log" \
     && grep -q "removing gale-terminal-.*$RH1.efi" "$RUN/push-broken.log"; echo $?)"
wait_exit 120; check "boot 3: the box rebooted after the push (QEMU ended)" "$?"
kill_qemu

# ---- Boots 4-6: the broken update's three tries --------------------------------------------------
TRIES_SEEN=0
for t in 1 2 3; do
  boot
  T0=$(date +%s)
  if wait_exit 300; then
    s=$(tr -d '\r' < "$RUN/serial-$N.log")
    e=$(echo "$s" | grep -ao 'GALE-BOOT-CHECK BEGIN entry=[^ ]*' | head -1 | sed 's/.*entry=//')
    check "boot $N (broken, try $t): entry $e, boot check FAIL ($(echo "$s" | grep -ao 'GALE-BOOT-CHECK FAIL[^;]*' | head -1 | cut -c1-60)), rebooted by itself after $(( $(date +%s) - T0 )) s" \
      "$(echo "$e" | grep -q "^gale-terminal_$V3" && echo "$s" | grep -qa 'GALE-BOOT-CHECK FAIL' \
         && echo "$s" | grep -qa 'GALE-BOOT-CHECK REBOOT' && ! echo "$s" | grep -qa 'GALE-BOOT-CHECK OK'; echo $?)"
    TRIES_SEEN=$((TRIES_SEEN + 1))
  else
    check "boot $N (broken, try $t): the box rebooted by itself within 300 s" 1
    kill_qemu
  fi
done
check "the broken update was tried $TRIES_SEEN times, its counter's 3" "$([ "$TRIES_SEEN" = 3 ]; echo $?)"

# ---- Boot 7: back on the update, by itself ----------------------------------------------------------
boot
if up "fallback"; then
  check "boot $N (fallback): version $(val image_version), slot $(val root_slot), entry $(val boot_entry), assessment $(val boot_assessment)" \
    "$([ "$(val image_version)" = "$V2" ] && slot_is "$V2" 4 && [ "$(val boot_entry)" = "gale-terminal_$V2.efi" ] \
       && [ "$(val boot_assessment)" = clean ] && ! tr -d '\r' < "$RUN/serial-$N.log" | grep -qa 'GALE-BOOT-CHECK'; echo $?)"
  common "fallback"
  status 7
  check "boot $N: the broken entry is out of tries ($(grep -o "^    gale-terminal_$V3[^ ]*" "$RUN/status-7.txt" | head -1 | xargs)), the update's entry settled" \
    "$(grep -q "^    gale-terminal_$V3+0-3.efi roothash=$RH3 .* boots=other-slot" "$RUN/status-7.txt" \
       && grep -q "^    gale-terminal_$V2.efi roothash=$RH2 .* boots=running-slot" "$RUN/status-7.txt"; echo $?)"
  data_checks "fallback" $((LOGGED + 1)) $((LOGGED + 4))
fi

# ---- Push the broken-root update into slot A: the initrd never finds its root ------------------------
say "push_update.sh: the broken-root update ($V4) into the other slot (over the broken one), then reboot"
LOGGED7=$LOGGED
"${PUSH[@]}" --image "$BROOT" --reboot 127.0.0.1 > "$RUN/push-broken-root.out" 2> "$RUN/push-broken-root.log"; rc=$?
check "push of the broken-root update (exit $rc): $(grep -o 'removing [^:]*' "$RUN/push-broken-root.log" | head -1 | cut -c1-60); $(grep -o 'done: .*' "$RUN/push-broken-root.log" | cut -c1-90)" \
  "$([ "$rc" = 0 ] && grep -q "done: slot .* holds version $V4, boot entry gale-terminal_$V4+3.efi" "$RUN/push-broken-root.log" \
     && grep -q "removing gale-terminal_$V3+0-3.efi" "$RUN/push-broken-root.log"; echo $?)"
wait_exit 120; check "boot $N: the box rebooted after the push (QEMU ended)" "$?"
kill_qemu

# ---- Boots 8-10: its three tries, each ending in the initrd's emergency mode ------------------------
WANT=("+3" "+2-1" "+1-2") TRIES_SEEN=0
for t in 1 2 3; do
  boot
  T0=$(date +%s)
  if wait_exit 300; then
    s=$(tr -d '\r' < "$RUN/serial-$N.log")
    m=$(echo "$s" | grep -ao 'GALE-BOOT-TRY [^:]*: rebooting in 15 s' | head -1)
    e=$(echo "$m" | sed -n 's/.*counted entry \([^:]*\).*/\1/p')
    check "boot $N (broken root, try $t): entry $e (want ${WANT[$((t - 1))]}); \"$(echo "$m" | cut -c1-60)\"; the root never mounted; rebooted by itself after $(( $(date +%s) - T0 )) s" \
      "$([ "$e" = "gale-terminal_$V4${WANT[$((t - 1))]}.efi" ] && echo "$m" | grep -q '^GALE-BOOT-TRY emergency in the initrd ' \
         && ! echo "$s" | grep -qa 'GALE-SELFCHECK\|GALE-BOOT-CHECK\|Reached target.*Multi-User'; echo $?)"
    TRIES_SEEN=$((TRIES_SEEN + 1))
  else
    check "boot $N (broken root, try $t): the box rebooted by itself within 300 s" 1
    kill_qemu
  fi
done
check "the broken-root update was tried $TRIES_SEEN times, its counter's 3" "$([ "$TRIES_SEEN" = 3 ]; echo $?)"

# ---- Boot 11: back on the update, by itself ----------------------------------------------------------
boot
if up "fallback 2"; then
  check "boot $N (fallback 2): version $(val image_version), slot $(val root_slot), entry $(val boot_entry), assessment $(val boot_assessment)" \
    "$([ "$(val image_version)" = "$V2" ] && slot_is "$V2" 4 && [ "$(val boot_entry)" = "gale-terminal_$V2.efi" ] \
       && [ "$(val boot_assessment)" = clean ] && ! tr -d '\r' < "$RUN/serial-$N.log" | grep -qa 'GALE-BOOT-CHECK\|GALE-BOOT-TRY'; echo $?)"
  common "fallback 2"
  status 11
  check "boot $N: the broken-root entry is out of tries ($(grep -o "^    gale-terminal_$V4[^ ]*" "$RUN/status-11.txt" | head -1 | xargs)), the update's entry settled" \
    "$(grep -q "^    gale-terminal_$V4+0-3.efi roothash=$RH4 .* boots=other-slot" "$RUN/status-11.txt" \
       && grep -q "^    gale-terminal_$V2.efi roothash=$RH2 .* boots=running-slot" "$RUN/status-11.txt"; echo $?)"
  data_checks "fallback 2" $((LOGGED7 + 1)) $((LOGGED7 + 1))
fi

# ---- After: power off, then the data partition here -------------------------------------------------
say "ACPI power-off of boot $N"
mon system_powerdown
wait_exit 120; check "boot $N: clean power-off within 120 s" "$?"
kill_qemu
data_out
E=$(e2fsck -fn "$RUN/data.img" 2>&1); RC=$?
echo "$E" > "$RUN/e2fsck.log"
check "data partition: e2fsck -fn after the updates and the rollback (exit $RC)" "$RC"
check "data partition: marker file the same, ext4 UUID the same ($(fs_uuid)), GPT entry the same ($(data_entry))" \
  "$([ "$(debugfs -R 'cat /m6-marker' "$RUN/data.img" 2>/dev/null | sha256sum | cut -d' ' -f1)" = "$MSHA" ] \
     && [ "$(fs_uuid)" = "$FSU0" ] && [ "$(data_entry)" = "$DATA0" ]; echo $?)"
echo "data_partition_gpt: $DATA0" >> "$RUN/summary.txt"
echo "slots_after: $(sfdisk -d "$RUN/disk.raw" | grep -E 'name="(gale-|_empty)' | sed 's/.*: //' | tr '\n' ';')" >> "$RUN/summary.txt"
finish
