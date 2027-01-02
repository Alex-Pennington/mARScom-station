#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Push a new root to a terminal over ssh, from munin (docs/factory-image.md, Updates;
# docs/terminal-plan.md section 2, Updates). M6.
#
#   scripts/push_update.sh [--image RAW] --key KEY [--port N] [--known-hosts FILE] [--accept-new]
#                          [--tries N] [--reboot] HOST
#   scripts/push_update.sh --status --key KEY [--port N] [...] HOST
#
# The terminal's disk has two root slots, A and B, each a dm-verity root partition and its
# hash partition, and one data partition that an update never writes. Each slot is booted
# by its own unified kernel image (UKI) in the ESP, whose roothash= picks the slot by
# partition UUID. This script:
#   1. reads the new image (scripts/build_image.sh's gale-terminal.raw) here: its root and
#      verity partitions, and its UKI from the ESP (mtools). The UKI's roothash= must match
#      the two partitions' UUIDs, and its os-release IMAGE_VERSION must be higher than the
#      running root's (systemd-boot boots the highest version first);
#   2. asks the box (as root, over ssh) which slot it runs, from /dev/mapper/root's table,
#      and whether its boot entry is settled: systemd-bless-boot status "good" or "clean".
#      A box still trying an entry ("indeterminate") is refused, because the other slot is
#      then its only way back;
#   3. on the box: removes every UKI that does not boot the running slot (they boot the
#      slot about to be written), and marks that slot "_empty" with the no-auto flag;
#   4. writes the new root and verity partitions into the other slot (dd over ssh) and
#      reads them back (sha256, compared here);
#   5. gives the slot the new partition UUIDs (the root hash's halves), labels and the
#      read-only flag, as the image has them (sfdisk);
#   6. copies the UKI into the ESP as IMAGE_ID_VERSION+N.efi, N = --tries (default 3):
#      systemd-boot boot counting. It boots that entry first, counting each try down.
#      gale-boot-check.service on the box passes once gale-term is up, and
#      systemd-bless-boot then marks the entry good (drops the counter). A try that fails
#      the check reboots, and with no tries left systemd-boot boots the other slot again.
# --reboot reboots the box into the new entry when it is written. Without it, the next
# boot does.
# --status prints what step 2 reads (slots, partition UUIDs and labels, the ESP's UKIs,
# the running entry and its assessment) and changes nothing.
#
# HOST is [user@]host (user root by default). --key is the private key whose public half
# was built into the image (scripts/build_image.sh --ssh-key); it never enters the repo.
# --known-hosts uses that file instead of ssh's own; --accept-new trusts a host key seen
# for the first time (ssh's StrictHostKeyChecking=accept-new), otherwise a host key must be
# known already. The box's host key lives on its data partition, so it is the same in
# either slot.
# Exit 0 when the slot is written and checked (or --status read), 1 on a refusal or a
# failure, 2 on bad arguments.
set -euo pipefail

IMAGE= KEY= PORT=22 KH= ACCEPT_NEW=0 TRIES=3 REBOOT=0 STATUS=0 HOST=
while [ $# -gt 0 ]; do
  case $1 in
    --image) IMAGE=$2; shift 2 ;;
    --key) KEY=$2; shift 2 ;;
    --port) PORT=$2; shift 2 ;;
    --known-hosts) KH=$2; shift 2 ;;
    --accept-new) ACCEPT_NEW=1; shift ;;
    --tries) TRIES=$2; shift 2 ;;
    --reboot) REBOOT=1; shift ;;
    --status) STATUS=1; shift ;;
    -h|--help) sed -n '3,46p' "$0"; exit 0 ;;
    -*) echo "unknown option $1" >&2; exit 2 ;;
    *) [ -z "$HOST" ] || { echo "one HOST only" >&2; exit 2; }; HOST=$1; shift ;;
  esac
done
[ -n "$HOST" ] || { echo "no HOST (scripts/push_update.sh --help)" >&2; exit 2; }
[ -n "$KEY" ] && [ -f "$KEY" ] || { echo "--key: the private key built into the image (--ssh-key's pair)" >&2; exit 2; }
[[ $TRIES =~ ^[1-9]$ ]] || { echo "--tries: 1 to 9" >&2; exit 2; }
[[ $PORT =~ ^[0-9]+$ ]] || { echo "--port: a number" >&2; exit 2; }
[[ $HOST == *@* ]] || HOST=root@$HOST

REPO=$(cd "$(dirname "$0")/.." && pwd)
T=$REPO/.tmp
IMAGE=${IMAGE:-$T/image/gale-terminal.raw}
export PATH=$PATH:/usr/sbin:/sbin
W=$T/push/$(date -u +%Y%m%dT%H%M%SZ)-$$
mkdir -p "$W" "$T/tmp"
export TMPDIR=$T/tmp
say() { echo "[push_update] $(date -u +%H:%M:%SZ) $*" >&2; }
die() { say "REFUSED: $*"; exit 1; }

SSH=(ssh -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15
     -o ServerAliveCountMax=4 -p "$PORT")
[ -z "$KH" ] || SSH+=(-o UserKnownHostsFile="$KH")
if [ "$ACCEPT_NEW" = 1 ]; then SSH+=(-o StrictHostKeyChecking=accept-new); else SSH+=(-o StrictHostKeyChecking=yes); fi
rsh() { "${SSH[@]}" "$HOST" "$@"; }

# ---- The box's state: which slot runs, the other slot, the ESP's UKIs -------------------
# Run on the box with python3 (in the image). KEY=VALUE lines, values without newlines.
read -r -d '' PROBE <<'PY' || true
import glob, json, os, re, struct, subprocess, sys
ROOT_T = "4f68bce3-e8cd-4db1-96e7-fbcaf984b709"
VERITY_T = "2c7357ed-ebd2-46d9-aec1-23d437ec2bf5"
def out(k, v): print("%s=%s" % (k, str(v).replace("\n", " ")))
def sh(*a):
    return subprocess.run(a, capture_output=True, text=True).stdout.strip()
def pe_sections(path):
    d = open(path, "rb").read()
    pe = struct.unpack_from("<I", d, 0x3c)[0]
    n = struct.unpack_from("<H", d, pe + 6)[0]
    opt = struct.unpack_from("<H", d, pe + 20)[0]
    s = {}
    for i in range(n):
        name, vsize, _, rsize, rptr = struct.unpack_from("<8sIIII", d, pe + 24 + opt + 40 * i)
        s[name.rstrip(b"\0").decode()] = d[rptr:rptr + min(vsize, rsize)].rstrip(b"\0").decode("utf-8", "replace")
    return s
def osrel(text, key):
    m = re.search(r"^%s=\"?([^\"\n]*)\"?$" % key, text, re.M)
    return m.group(1) if m else ""
def efivar(name):
    try:
        d = open("/sys/firmware/efi/efivars/%s-4a67b082-0a4c-41cf-b6c7-440b29bb8c4f" % name, "rb").read()[4:]
        return d.decode("utf-16-le").rstrip("\0")
    except OSError:
        return ""
def devnum(dev):
    for b in glob.glob("/sys/class/block/*/dev"):
        if open(b).read().strip() == dev:
            return os.path.basename(os.path.dirname(b))
    return ""
# The running slot: the data and hash devices of the verity target "root".
t = sh("dmsetup", "table", "root").split()
if len(t) < 6 or t[2] != "verity":
    out("error", "no dm-verity root (dmsetup table root: %s)" % " ".join(t)); sys.exit(0)
data_dev, hash_dev = devnum(t[4]), devnum(t[5])
disk = os.path.basename(os.path.dirname(os.path.realpath("/sys/class/block/%s" % data_dev)))
pt = json.loads(sh("sfdisk", "-J", "/dev/" + disk))["partitiontable"]
ss = pt.get("sectorsize", 512)
out("disk", "/dev/" + disk)
roots, verities = [], []
for p in pt["partitions"]:
    name = os.path.basename(p["node"])
    q = dict(dev=p["node"], n=int(open("/sys/class/block/%s/partition" % name).read()), type=p["type"].lower(),
             uuid=p["uuid"].lower(), label=p.get("name", ""), size=p["size"] * ss, attrs=p.get("attrs", ""),
             active=name in (data_dev, hash_dev))
    if q["type"] == ROOT_T: roots.append(q)
    elif q["type"] == VERITY_T: verities.append(q)
    out("part_%d" % q["n"], "%s type=%s uuid=%s label=%s size=%d attrs=%s%s" % (
        q["dev"], "root" if q["type"] == ROOT_T else "verity" if q["type"] == VERITY_T else q["type"],
        q["uuid"], q["label"] or "-", q["size"], q["attrs"] or "-", " ACTIVE" if q["active"] else ""))
for kind, lst in (("root", roots), ("verity", verities)):
    act = [q for q in lst if q["active"]]
    oth = [q for q in lst if not q["active"]]
    if len(lst) != 2 or len(act) != 1:
        out("error", "expected two %s partitions, one running; found %d, %d running" % (kind, len(lst), len(act))); sys.exit(0)
    for tag, q in (("active", act[0]), ("target", oth[0])):
        out("%s_%s_dev" % (tag, kind), q["dev"]); out("%s_%s_n" % (tag, kind), q["n"])
        out("%s_%s_uuid" % (tag, kind), q["uuid"]); out("%s_%s_size" % (tag, kind), q["size"])
        out("%s_%s_label" % (tag, kind), q["label"])
cmd = open("/proc/cmdline").read()
m = re.search(r"\broothash=([0-9a-f]+)", cmd)
out("active_roothash", m.group(1) if m else "")
rel = open("/usr/lib/os-release").read()
out("active_version", osrel(rel, "IMAGE_VERSION"))
out("active_commit", sh("cat", "/opt/greybeard-ale/COMMIT"))
out("assessment", sh("/usr/lib/systemd/systemd-bless-boot", "status") or "unknown")
out("entry", efivar("LoaderEntrySelected"))
esp = sh("bootctl", "--print-esp-path")
out("esp", esp)
for f in sorted(glob.glob(os.path.join(esp, "EFI/Linux/*.efi"))):
    try:
        s = pe_sections(f)
        rh = re.search(r"\broothash=([0-9a-f]+)", s.get(".cmdline", ""))
        rh = rh.group(1) if rh else ""
        out("uki", "%s roothash=%s version=%s boots=%s" % (os.path.basename(f), rh, osrel(s.get(".osrel", ""), "IMAGE_VERSION") or "-",
            "running-slot" if rh and m and rh == m.group(1) else "other-slot"))
    except Exception as e:
        out("uki", "%s unreadable (%s)" % (os.path.basename(f), e))
PY

declare -A B=()
UKIS=()
probe() {
  local line k v
  B=() UKIS=()
  rsh python3 -I - <<< "$PROBE" > "$W/probe.txt" || { say "cannot reach $HOST over ssh, or the probe failed (port $PORT)"; exit 1; }
  while IFS= read -r line; do
    k=${line%%=*} v=${line#*=}
    if [ "$k" = uki ]; then UKIS+=("$v"); else B[$k]=$v; fi
  done < "$W/probe.txt"
  [ -z "${B[error]:-}" ] || die "on $HOST: ${B[error]}"
}
show_box() {
  echo "box: $HOST"
  echo "  running: version ${B[active_version]:-?} (commit ${B[active_commit]:-?}), entry ${B[entry]:-?}, assessment ${B[assessment]:-?}"
  echo "  running slot: root ${B[active_root_dev]} (${B[active_root_label]}), verity ${B[active_verity_dev]}"
  echo "  other slot:   root ${B[target_root_dev]} (${B[target_root_label]}), verity ${B[target_verity_dev]}"
  local k
  for k in $(printf '%s\n' "${!B[@]}" | grep '^part_' | sort -t_ -k2 -n); do echo "  $k: ${B[$k]}"; done
  echo "  ESP ${B[esp]:-?}:"
  for k in "${UKIS[@]}"; do echo "    $k"; done
}

if [ "$STATUS" = 1 ]; then
  probe
  show_box
  exit 0
fi

# ---- 1. The new image, here ---------------------------------------------------------------
[ -f "$IMAGE" ] || { echo "no image $IMAGE (scripts/build_image.sh)" >&2; exit 2; }
say "reading $IMAGE"
sfdisk -J "$IMAGE" > "$W/image-gpt.json"
python3 -I - "$W/image-gpt.json" > "$W/image.txt" <<'PY' || die "the image's partitions are not as scripts/build_image.sh makes them (see $W/image.txt)"
import json, sys
t = json.load(open(sys.argv[1]))["partitiontable"]
ss = t.get("sectorsize", 512)
ROOT_T, VERITY_T, ESP_T = "4f68bce3-e8cd-4db1-96e7-fbcaf984b709", "2c7357ed-ebd2-46d9-aec1-23d437ec2bf5", "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
def pick(ty, what):
    ps = [p for p in t["partitions"] if p["type"].lower() == ty and p.get("name", "") != "_empty"]
    if len(ps) != 1:
        print("error=%d %s partitions with content in the image, not 1" % (len(ps), what)); sys.exit(1)
    p = ps[0]
    print("%s_off=%d\n%s_size=%d\n%s_uuid=%s\n%s_label=%s" % (what, p["start"] * ss, what, p["size"] * ss, what,
          p["uuid"].lower(), what, p.get("name", "")))
pick(ESP_T, "esp"); pick(ROOT_T, "root"); pick(VERITY_T, "verity")
PY
declare -A N=()
while IFS= read -r line; do N[${line%%=*}]=${line#*=}; done < "$W/image.txt"
mdir -b -i "$IMAGE@@${N[esp_off]}" ::/EFI/Linux 2>/dev/null | grep -i '\.efi$' > "$W/image-ukis.txt" || true
[ "$(grep -c . "$W/image-ukis.txt")" = 1 ] || die "the image's ESP holds $(grep -c . "$W/image-ukis.txt") UKIs in /EFI/Linux, not 1"
UKI_PATH=$(cat "$W/image-ukis.txt")
mcopy -n -i "$IMAGE@@${N[esp_off]}" "$UKI_PATH" "$W/new.efi"
python3 -I - "$W/new.efi" >> "$W/image.txt" <<'PY'
import re, struct, sys
d = open(sys.argv[1], "rb").read()
pe = struct.unpack_from("<I", d, 0x3c)[0]
n = struct.unpack_from("<H", d, pe + 6)[0]
opt = struct.unpack_from("<H", d, pe + 20)[0]
s = {}
for i in range(n):
    name, vsize, _, rsize, rptr = struct.unpack_from("<8sIIII", d, pe + 24 + opt + 40 * i)
    s[name.rstrip(b"\0").decode()] = d[rptr:rptr + min(vsize, rsize)].rstrip(b"\0").decode("utf-8", "replace")
def rel(k):
    m = re.search(r"^%s=\"?([^\"\n]*)\"?$" % k, s.get(".osrel", ""), re.M)
    return m.group(1) if m else ""
m = re.search(r"\broothash=([0-9a-f]{64})\b", s.get(".cmdline", ""))
print("roothash=%s" % (m.group(1) if m else ""))
print("version=%s" % rel("IMAGE_VERSION"))
print("image_id=%s" % rel("IMAGE_ID"))
PY
while IFS= read -r line; do N[${line%%=*}]=${line#*=}; done < "$W/image.txt"
RH=${N[roothash]} NV=${N[version]} IID=${N[image_id]}
[ -n "$RH" ] || die "the image's UKI has no roothash= on its command line"
[ -n "$NV" ] && [ -n "$IID" ] || die "the image's UKI has no IMAGE_VERSION or IMAGE_ID (scripts/build_image.sh sets them)"
uuid_of() { echo "${1:0:8}-${1:8:4}-${1:12:4}-${1:16:4}-${1:20:12}"; }
[ "$(uuid_of "${RH:0:32}")" = "${N[root_uuid]}" ] && [ "$(uuid_of "${RH:32:32}")" = "${N[verity_uuid]}" ] \
  || die "the UKI's roothash does not match the image's root and verity partition UUIDs"
say "new: $IID version $NV, roothash ${RH:0:16}..., root $((N[root_size] / 1048576)) MiB, verity $((N[verity_size] / 1048576)) MiB"
say "hashing the new root and verity partitions here"
part_sha() { dd if="$IMAGE" bs=4M iflag=skip_bytes,count_bytes skip="$1" count="$2" status=none | sha256sum | cut -d' ' -f1; }
ROOT_SHA=$(part_sha "${N[root_off]}" "${N[root_size]}")
VERITY_SHA=$(part_sha "${N[verity_off]}" "${N[verity_size]}")

# ---- 2. The box -------------------------------------------------------------------------------
say "asking $HOST which slot it runs"
probe
show_box | tee "$W/box-before.txt" >&2
case ${B[assessment]} in
  good|clean) ;;
  indeterminate) die "the running entry (${B[entry]}) is still a counted try, not yet marked good; its other slot is the way back, so it is not written now" ;;
  *) die "the running entry's assessment is '${B[assessment]}', not good or clean" ;;
esac
[ "$RH" != "${B[active_roothash]}" ] || die "the box already runs this root (roothash ${RH:0:16}...)"
newest=$(printf '%s\n%s\n' "${B[active_version]}" "$NV" | sort -V | tail -1)
[ "$NV" != "${B[active_version]}" ] && [ "$newest" = "$NV" ] \
  || die "version $NV is not higher than the running ${B[active_version]}: systemd-boot would keep booting the running entry"
[ "${N[root_size]}" -le "${B[target_root_size]}" ] || die "the new root (${N[root_size]} bytes) is larger than slot ${B[target_root_dev]} (${B[target_root_size]})"
[ "${N[verity_size]}" -le "${B[target_verity_size]}" ] || die "the new verity tree is larger than ${B[target_verity_dev]}"
DISK=${B[disk]} TR=${B[target_root_dev]} TV=${B[target_verity_dev]} TRN=${B[target_root_n]} TVN=${B[target_verity_n]}
ESP=${B[esp]}
[ -n "$ESP" ] || die "the box's ESP is not found (bootctl --print-esp-path)"
say "writing slot $TR + $TV on $HOST (running: ${B[active_root_dev]}, version ${B[active_version]})"

# ---- 3. Clear the other slot: its UKIs out, the slot marked empty ---------------------------
rsh bash -s -- "$ESP" "${B[active_roothash]}" "$DISK" "$TRN" "$TVN" <<'SH' | tee -a "$W/push.log" >&2
set -eu
ESP=$1 ACTIVE_RH=$2 DISK=$3 TRN=$4 TVN=$5
for f in "$ESP"/EFI/Linux/*.efi; do
  [ -e "$f" ] || continue
  if ! grep -aq "roothash=$ACTIVE_RH" "$f"; then
    echo "box: removing $(basename "$f"): it does not boot the running slot"
    rm -f -- "$f"
  fi
done
sync
SF=(sfdisk -q --no-reread --no-tell-kernel)
for n in "$TRN" "$TVN"; do
  "${SF[@]}" --part-label "$DISK" "$n" _empty
  "${SF[@]}" --part-attrs "$DISK" "$n" GUID:63   # no-auto
done
sync
echo "box: partitions $TRN and $TVN of $DISK marked _empty (no-auto)"
SH

# ---- 4. Write the slot, and read it back -------------------------------------------------------
write_part() {  # OFFSET SIZE DEV SHA WHAT
  say "writing the $5 ($(( $2 / 1048576 )) MiB) to $3"
  dd if="$IMAGE" bs=4M iflag=skip_bytes,count_bytes skip="$1" count="$2" status=none \
    | "${SSH[@]}" -o Compression=yes "$HOST" "dd of=$3 bs=4M iflag=fullblock oflag=direct conv=fsync status=none"
  local got
  got=$(rsh "head -c $2 $3 | sha256sum | cut -d' ' -f1")
  [ "$got" = "$4" ] || { say "FAILED: $3 reads back $got, the image's $5 is $4; the slot stays marked _empty"; exit 1; }
  say "$3 reads back the same (sha256 ${4:0:16}...)"
}
write_part "${N[root_off]}" "${N[root_size]}" "$TR" "$ROOT_SHA" root
write_part "${N[verity_off]}" "${N[verity_size]}" "$TV" "$VERITY_SHA" "verity tree"

# ---- 5. The slot's partition UUIDs, labels and flags, as in the image ----------------------------
rsh bash -s -- "$DISK" "$TRN" "$TVN" "${N[root_uuid]}" "${N[verity_uuid]}" "${N[root_label]}" "${N[verity_label]}" <<'SH' | tee -a "$W/push.log" >&2
set -eu
DISK=$1 TRN=$2 TVN=$3 RU=$4 VU=$5 RL=$6 VL=$7
SF=(sfdisk -q --no-reread --no-tell-kernel)
"${SF[@]}" --part-uuid "$DISK" "$TRN" "$RU"
"${SF[@]}" --part-uuid "$DISK" "$TVN" "$VU"
"${SF[@]}" --part-label "$DISK" "$TRN" "$RL"
"${SF[@]}" --part-label "$DISK" "$TVN" "$VL"
"${SF[@]}" --part-attrs "$DISK" "$TRN" GUID:60
"${SF[@]}" --part-attrs "$DISK" "$TVN" GUID:60
sync
echo "box: partition $TRN uuid $RU label $RL; partition $TVN uuid $VU label $VL; read-only flag"
SH

# ---- 6. The UKI, with its boot counter ------------------------------------------------------------
NAME=${IID}_${NV}+${TRIES}.efi
say "copying the UKI to $ESP/EFI/Linux/$NAME"
"${SSH[@]}" "$HOST" "cat > '$ESP/EFI/Linux/.gale-update.part' && sync" < "$W/new.efi"
UKI_SHA=$(sha256sum < "$W/new.efi" | cut -d' ' -f1)
got=$(rsh "sha256sum < '$ESP/EFI/Linux/.gale-update.part' | cut -d' ' -f1")
[ "$got" = "$UKI_SHA" ] || { say "FAILED: the UKI on the box reads back $got, not $UKI_SHA"; exit 1; }
rsh "mv -f '$ESP/EFI/Linux/.gale-update.part' '$ESP/EFI/Linux/$NAME' && sync"

probe
show_box | tee "$W/box-after.txt" >&2
grep -q "^$NAME roothash=$RH " < <(printf '%s\n' "${UKIS[@]}") || { say "FAILED: $NAME is not in the box's ESP after the copy"; exit 1; }
say "done: slot $TR holds version $NV, boot entry $NAME ($TRIES tries). Record: $W"
if [ "$REBOOT" = 1 ]; then
  say "rebooting $HOST"
  rsh "systemctl --no-block reboot" || true
fi
exit 0
