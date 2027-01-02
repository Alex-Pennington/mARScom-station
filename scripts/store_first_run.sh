#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# First run of the station's data store: find the store disk by itself, show it, and on a
# confirmed erase make it ext4 "greybeard-store", mounted by UUID at /srv/greybeard-store.
# scripts/station_setup.sh runs it as its stage 2.
#
#   scripts/store_first_run.sh --dry-run                 detect and show only (no root needed)
#   sudo scripts/store_first_run.sh [--user NAME]        the first run
#
# The store disk is the WD Black WD2003FZEX, serial WD-WMC6N0J48614, about 2 TB
# (2000398934016 bytes). It is found with lsblk -J and must match on serial AND size.
#
# It refuses, exits non-zero and changes nothing when:
#   - no disk, or more than one disk, matches serial and size;
#   - the match is an NVMe device;
#   - the disk or any partition on it has a mounted filesystem, is swap, LVM, LUKS or RAID,
#     or has a holder (a device-mapper or md device on top of it). The one mount allowed is
#     the store itself at /srv/greybeard-store, which a second run finds;
#   - any text lsblk reports (label, model, serial, path...) holds a control character;
#   - a path to be wiped is not the disk or one of its partitions by /sys, or the disk no
#     longer reports the store's serial (checked again right before the first wipefs);
#   - /etc/fstab already mounts /srv/greybeard-store (the unit or fstab, never both);
#   - a different srv-greybeard\x2dstore.mount is installed and the disk would be formatted.
#
# What it does:
#   1. Shows the disk: model, serial, size, transport, and each partition with its
#      filesystem, label and UUID, and says what a format would erase.
#   2. Disk already one ext4 partition labelled greybeard-store: no format.
#      Otherwise it asks two questions, read from the terminal (/dev/tty), never from a flag
#      or stdin: "Erase this disk and make it the station data store? [y/N]", and then the
#      word ERASE typed in full. Anything else, or no terminal, stops it with nothing
#      changed. (It asked for the serial typed back until section 11, Finding 4.)
#      Then: wipefs on each partition and the disk, a GPT table with one partition
#      (1 MiB to the end), mkfs.ext4 -L greybeard-store -m 0.
#   3. Installs docs/station-build-voror/store/systemd/srv-greybeard-store.mount.in as
#      /etc/systemd/system/srv-greybeard\x2dstore.mount with the filesystem's UUID, and
#      enables and starts it.
#   4. Checks the store is mounted noexec, nodev and nosuid. Makes
#      jobs/{pending,running,done,failed}, results/ and greybeard-ale/ (0755), and the
#      station's own folders greybeard-ale/<host>/{words,scan-log,captures,wwv-runs}
#      (0750, <host> too), all owned by the station user (--user, default $SUDO_USER,
#      resolved with id when it runs). It follows no symlink: one in the way stops it.
#      Recordings and decoded data are stored here first (docs/station-build-voror.md
#      section 11, Finding 6).
# A second run finds the store ready, the unit the same and the folders there, and changes
# nothing.
#
# The mount unit template is docs/station-build-voror/store/systemd/srv-greybeard-store.mount.in
# in the repo, or store/systemd/ beside this script on the stick and in
# /usr/local/lib/station-setup (scripts/station_setup.sh lays them out that way).
#
# Test input: STORE_LSBLK_JSON=FILE reads lsblk's JSON from FILE instead of running lsblk.
# With it the script never formats or mounts: --dry-run exits 0. Without --dry-run it shows
# the disk, asks the erase questions when the disk would be formatted, and exits 3 (or 1 when
# not confirmed). tests/test_store_first_run.py runs it that way.
set -euo pipefail

SERIAL=WD-WMC6N0J48614
SIZE_MIN=1990000000000
SIZE_MAX=2010000000000
LABEL=greybeard-store
MNT=/srv/greybeard-store
UNIT_NAME='srv-greybeard\x2dstore.mount'
UNIT_PATH=/etc/systemd/system/$UNIT_NAME
DIRS=(jobs jobs/pending jobs/running jobs/done jobs/failed results greybeard-ale)
HOST_DIRS=(words scan-log captures wwv-runs)   # under greybeard-ale/<host>/, mode 0750
STORE_OPTS=(noexec nodev nosuid)

usage() { sed -n '3,/^set -euo/{/^set -euo/d;s/^# \{0,1\}//;p}' "$0"; }
say() { echo "store_first_run: $*"; }
die() { echo "store_first_run: $*" >&2; exit 1; }

DRY= USER_NAME= HOST_NAME=$(hostname -s)
while [ $# -gt 0 ]; do
  case $1 in
    --dry-run) DRY=1; shift ;;
    --user) USER_NAME=${2:?--user needs a name}; shift 2 ;;
    --host) HOST_NAME=${2:?--host needs a name}; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option $1 (see --help)" >&2; exit 2 ;;
  esac
done

SELF_DIR=$(cd "$(dirname "$0")" && pwd)
if [ -d "$SELF_DIR/../docs/station-build-voror/store" ]; then
  STORE_STAGING=$(cd "$SELF_DIR/../docs/station-build-voror/store" && pwd)
else
  STORE_STAGING=$SELF_DIR/store
fi
TEMPLATE=$STORE_STAGING/systemd/srv-greybeard-store.mount.in
FIXTURE=${STORE_LSBLK_JSON:-}

read_lsblk() {
  if [ -n "$FIXTURE" ]; then
    cat -- "$FIXTURE"
  else
    lsblk -J -b -o NAME,PATH,TYPE,SIZE,SERIAL,MODEL,TRAN,FSTYPE,LABEL,UUID,MOUNTPOINTS
  fi
}

# Reads lsblk's JSON on stdin. Prints tab-separated lines:
#   show <text>        a display line
#   verdict ok|refuse
#   reason <text>      why it refuses
#   dev <path>         the store disk
#   state ready|format
#   part <path>        (ready) the ext4 partition
#   erase <path>       (format) each partition that would be erased, deepest first
DETECT=$(cat <<'PY'
import json, sys
serial, smin, smax, label, mnt = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4], sys.argv[5]
data = json.load(sys.stdin)

def emit(k, v=""):
    print(f"{k}\t{v}")

def walk(n, depth=0):
    yield n, depth
    for c in n.get("children") or []:
        yield from walk(c, depth + 1)

def mounts(n):
    m = n.get("mountpoints")
    if m is None:
        m = [n.get("mountpoint")]
    return [x for x in m if x]

def gb(n):
    return f"{int(n.get('size') or 0) / 1e9:.1f} GB"

def line(n, depth):
    f = [str(n.get("path") or "/dev/" + str(n.get("name"))), str(n.get("type")), gb(n)]
    if n.get("type") == "disk":
        f += [f"model {n.get('model') or '-'}", f"serial {(n.get('serial') or '-').strip()}",
              f"transport {n.get('tran') or '-'}"]
    f += [f"fs {n.get('fstype') or '-'}", f"label {n.get('label') or '-'}",
          f"uuid {n.get('uuid') or '-'}"]
    m = mounts(n)
    f.append("mounted at " + ", ".join(m) if m else "not mounted")
    return "  " * depth + "  ".join(f)

# Every text field is printed into this tab-separated output. One with a tab, newline or
# other control character could forge a record (an "erase" line naming another disk), so
# any such field refuses the run before anything is shown.
def bad_text(v):
    if isinstance(v, str):
        return any(ord(c) < 32 or ord(c) == 127 or 0x80 <= ord(c) <= 0x9f for c in v)
    if isinstance(v, list):
        return any(bad_text(x) for x in v)
    if isinstance(v, dict):
        return any(bad_text(x) for x in v.values())
    return False

for top in data.get("blockdevices") or []:
    for n, depth in walk(top):
        for k, v in n.items():
            if k != "children" and bad_text(v):
                emit("verdict", "refuse")
                emit("reason", f"device {json.dumps(str(n.get('name')))[1:-1]} has a control "
                     f"character in its {k} field ({json.dumps(v)[:80]})")
                sys.exit(0)

disks = [d for d in data.get("blockdevices") or [] if d.get("type") == "disk"]
match = [d for d in disks if (d.get("serial") or "").strip() == serial
         and smin <= int(d.get("size") or 0) <= smax]

if len(match) != 1:
    emit("show", f"disks seen ({len(disks)}):")
    for d in disks:
        emit("show", line(d, 1))
    emit("verdict", "refuse")
    if not match:
        emit("reason", f"no disk has serial {serial} and a size of about 2 TB")
    else:
        emit("reason", f"{len(match)} disks have serial {serial} and a size of about 2 TB: "
             + ", ".join(str(d.get("path") or d.get("name")) for d in match))
    sys.exit(0)

d = match[0]
emit("show", "the store disk:")
for n, depth in walk(d):
    emit("show", line(n, depth + 1))

kids = d.get("children") or []
parts = [c for c in kids if c.get("type") == "part"]
ready = (len(kids) == 1 and len(parts) == 1 and parts[0].get("fstype") == "ext4"
         and parts[0].get("label") == label and bool(parts[0].get("uuid")))

why = []
name = str(d.get("name") or "")
if name.startswith("nvme") or (d.get("tran") or "") == "nvme" or "/nvme" in str(d.get("path") or ""):
    why.append(f"{d.get('path') or name} is an NVMe device")
for n, depth in walk(d):
    p = n.get("path") or n.get("name")
    t, fs = n.get("type") or "", n.get("fstype") or ""
    m = mounts(n)
    # The one mount allowed: the store itself, ready, at its own mountpoint (a second run).
    ours = ready and n is parts[0] and m == [mnt]
    if "[SWAP]" in m or fs == "swap":
        why.append(f"{p} is swap")
    elif m and not ours:
        why.append(f"{p} is mounted at {', '.join(m)}")
    if fs == "LVM2_member" or t == "lvm":
        why.append(f"{p} is in use by LVM")
    if fs == "crypto_LUKS" or t == "crypt":
        why.append(f"{p} is a LUKS volume")
    if fs == "linux_raid_member" or t.startswith("raid"):
        why.append(f"{p} is in a RAID set")
    if depth > 0 and t not in ("part", "lvm", "crypt") and not t.startswith("raid"):
        why.append(f"{p} is a {t} device on the disk")
if why:
    emit("verdict", "refuse")
    emit("reason", "; ".join(why))
    sys.exit(0)

emit("verdict", "ok")
emit("dev", d.get("path") or "/dev/" + name)
if ready:
    emit("state", "ready")
    emit("part", parts[0].get("path") or "/dev/" + str(parts[0].get("name")))
else:
    emit("state", "format")
    nodes = [n for n, depth in walk(d) if depth > 0]
    for n in reversed(nodes):
        emit("erase", n.get("path") or "/dev/" + str(n.get("name")))
PY
)

# detect: run the detection; sets VERDICT REASON DEV STATE PART ERASE[] SHOW[].
detect() {
  local out k v
  out=$(read_lsblk | python3 -I -c "$DETECT" "$SERIAL" "$SIZE_MIN" "$SIZE_MAX" "$LABEL" "$MNT") \
    || die "cannot read the disks (lsblk -J); nothing was changed"
  VERDICT= REASON= DEV= STATE= PART=; ERASE=(); SHOW=()
  while IFS=$'\t' read -r k v; do
    case $k in
      show) SHOW+=("$v") ;;
      verdict) VERDICT=$v ;;
      reason) REASON=$v ;;
      dev) DEV=$v ;;
      state) STATE=$v ;;
      part) PART=$v ;;
      erase) ERASE+=("$v") ;;
    esac
  done <<< "$out"
  [ -n "$VERDICT" ] || die "the detection gave no verdict; nothing was changed"
}

# holders: in live mode, a device-mapper or md device on the disk or a partition refuses
# (lsblk shows most as children; /sys is the kernel's own word).
holders() {
  local n h
  for n in "${DEV##*/}" ${PART:+"${PART##*/}"} "${ERASE[@]##*/}"; do
    for h in /sys/class/block/"$n"/holders/*; do
      [ -e "$h" ] && { echo "/dev/$n is held by ${h##*/}"; return 0; }
    done
  done
  return 1
}

# check_erase: every path to be wiped is the disk itself or a partition of it, by the
# kernel's own /sys, and the disk is still the one with the store's serial. Live runs only.
check_erase() {
  local n=${DEV##*/} p b
  case $DEV in /dev/*) ;; *) die "refusing: the store disk path $DEV is not under /dev; nothing was changed" ;; esac
  [ -d "/sys/block/$n" ] || die "refusing: /sys/block/$n is not there; nothing was changed"
  [ "$(lsblk -dn -o SERIAL "$DEV" 2>/dev/null | tr -d '[:space:]')" = "$SERIAL" ] \
    || die "refusing: $DEV does not report serial $SERIAL now; nothing was changed"
  for p in "${ERASE[@]}"; do
    [ "$p" = "$DEV" ] && continue
    b=${p##*/}
    case $p in /dev/"$b") ;; *) die "refusing: $p is not a /dev path; nothing was changed" ;; esac
    { [ -e "/sys/class/block/$b/partition" ] && [ -e "/sys/class/block/$n/$b" ]; } \
      || die "refusing: $p is not a partition of $DEV; nothing was changed"
  done
}

fstab_has_store() {
  [ -r /etc/fstab ] && grep -Eq "^[^#]*[[:space:]]$MNT/?[[:space:]]" /etc/fstab
}

# confirm_erase: the two questions, on the terminal only. Returns when both are answered
# yes; anything else ends the run with nothing changed.
confirm_erase() {
  local a1= a2=
  # Opened in a subshell first: a failed exec redirection must not end this shell silently.
  ( exec 3<>/dev/tty ) 2>/dev/null || die "no terminal to confirm on (/dev/tty); nothing was changed"
  exec 3<>/dev/tty
  printf 'store_first_run: Erase this disk and make it the station data store? [y/N] ' >&3
  IFS= read -r a1 <&3 || true
  case $a1 in
    y|Y|yes|Yes|YES) ;;
    *) exec 3>&-; die "not confirmed; nothing was changed" ;;
  esac
  printf 'store_first_run: type ERASE to erase %s (serial %s), anything else to stop: ' "$DEV" "$SERIAL" >&3
  IFS= read -r a2 <&3 || true
  exec 3>&-
  [ "$a2" = ERASE ] || die "not confirmed; nothing was changed"
  say "erase confirmed for $DEV"
}

render_unit() {  # UUID
  sed "s/@STORE_UUID@/$1/" "$TEMPLATE"
}

# make_dirs ROOT USER GROUP: the folders under ROOT, owned by USER:GROUP. Idempotent; it
# fixes owner and mode, and stops at a symlink or a non-directory in the way.
make_dirs() {
  local root=$1 u=$2 g=$3 d p mode
  for d in "" "${DIRS[@]}" "greybeard-ale/$HOST_NAME" "${HOST_DIRS[@]/#/greybeard-ale/$HOST_NAME/}"; do
    p=$root${d:+/$d}
    case $d in "greybeard-ale/$HOST_NAME"|"greybeard-ale/$HOST_NAME/"*) mode=750 ;; *) mode=755 ;; esac
    if [ -L "$p" ] || { [ -e "$p" ] && [ ! -d "$p" ]; }; then
      die "$p is a symlink or not a directory; nothing is made, chowned or chmodded through it"
    fi
    if [ ! -d "$p" ]; then
      install -d -m "$mode" -o "$u" -g "$g" "$p"
      say "made $p ($mode)"
      continue
    fi
    if [ "$(stat -c %U:%G "$p")" != "$u:$g" ]; then
      chown -h "$u:$g" "$p"
      say "$p now owned by $u:$g"
    fi
    if [ "$d" != "" ] && [ "$(stat -c %a "$p")" != "$mode" ]; then
      chmod "$mode" "$p"
      say "$p now mode $mode"
    fi
  done
}

# Sourced (tests/test_store_first_run.py), it stops here, with its functions defined.
if (return 0 2>/dev/null); then return 0; fi
[[ $HOST_NAME =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]] || die "--host $HOST_NAME is not a host name; nothing was changed"

# ---- 1. detect and show ------------------------------------------------------------
detect
for l in "${SHOW[@]}"; do echo "  $l"; done
if [ "$VERDICT" != ok ]; then
  die "refusing: $REASON; nothing was changed"
fi
if [ -z "$FIXTURE" ]; then
  if H=$(holders); then die "refusing: $H; nothing was changed"; fi
  [ "$STATE" != format ] || check_erase
fi
if [ "$STATE" = ready ]; then
  say "$DEV already carries ext4 \"$LABEL\" on $PART: it is not formatted"
else
  say "a format ERASES everything on $DEV: its partition table and every partition listed above (${ERASE[*]:-none}), with all their files"
fi
if fstab_has_store; then
  die "refusing: /etc/fstab already mounts $MNT (use the unit or fstab, never both); nothing was changed"
fi

if [ -n "$DRY" ]; then
  say "dry run: nothing was changed"
  exit 0
fi
if [ -n "$FIXTURE" ]; then
  [ "$STATE" != format ] || confirm_erase
  say "STORE_LSBLK_JSON is set: test input never formats or mounts; nothing was changed"
  exit 3
fi

# ---- preconditions for a real run -------------------------------------------------
[ "$(id -u)" = 0 ] || die "run it with sudo (or --dry-run to look only); nothing was changed"
USER_NAME=${USER_NAME:-${SUDO_USER:-}}
[ -n "$USER_NAME" ] || die "no station user: pass --user NAME; nothing was changed"
[ "$USER_NAME" != root ] || die "the station user may not be root; nothing was changed"
id -u "$USER_NAME" >/dev/null 2>&1 || die "no user $USER_NAME; nothing was changed"
GROUP_NAME=$(id -gn "$USER_NAME")
[ -f "$TEMPLATE" ] || die "no mount unit template at $TEMPLATE; nothing was changed"
for c in wipefs parted mkfs.ext4 blkid udevadm findmnt systemctl; do
  command -v "$c" >/dev/null || die "$c is missing; nothing was changed"
done

# ---- 2. format, only on the typed serial ------------------------------------------
if [ "$STATE" = format ]; then
  if [ -e "$UNIT_PATH" ]; then
    die "refusing: $UNIT_PATH is installed for another filesystem and the disk would be formatted; remove it first. Nothing was changed"
  fi
  confirm_erase

  # The disk again, now: the same device, still matching, still not in use.
  WANT=$DEV
  detect
  [ "$VERDICT" = ok ] || die "refusing after the confirmation: $REASON; nothing was changed"
  [ "$DEV" = "$WANT" ] || die "the store disk moved from $WANT to $DEV; nothing was changed"
  [ "$STATE" = format ] || die "the disk changed state while waiting; nothing was changed"
  if H=$(holders); then die "refusing: $H; nothing was changed"; fi
  check_erase   # the last check before the first wipefs

  FORMATTED=1
  for p in "${ERASE[@]}"; do
    say "wipefs --all $p"
    wipefs --all "$p" >/dev/null
  done
  say "wipefs --all $DEV"
  wipefs --all "$DEV" >/dev/null
  say "GPT, one partition $LABEL, 1 MiB to the end"
  parted -s -a optimal "$DEV" mklabel gpt mkpart "$LABEL" ext4 1MiB 100%
  udevadm settle
  mapfile -t NEWPARTS < <(lsblk -nr -o PATH,TYPE "$DEV" | awk '$2 == "part" {print $1}')
  [ "${#NEWPARTS[@]}" = 1 ] || die "after parted $DEV has ${#NEWPARTS[@]} partitions, not 1; stopped before mkfs"
  PART=${NEWPARTS[0]}
  wipefs --all "$PART" >/dev/null
  say "mkfs.ext4 -L $LABEL -m 0 $PART"
  mkfs.ext4 -q -L "$LABEL" -m 0 -E lazy_itable_init=0,lazy_journal_init=0 "$PART"
  udevadm settle
fi

if [ -n "${FORMATTED:-}" ]; then CHANGED="the disk was formatted; nothing else was changed"; else CHANGED="nothing was changed"; fi
UUID=$(blkid -s UUID -o value "$PART" 2>/dev/null || true)
[ -n "$UUID" ] || die "no filesystem UUID on $PART; $CHANGED"
[[ $UUID =~ ^[0-9A-Fa-f-]{8,36}$ ]] || die "the UUID on $PART is not a filesystem UUID; $CHANGED"
[ "$(blkid -s LABEL -o value "$PART" 2>/dev/null || true)" = "$LABEL" ] || die "$PART is not labelled $LABEL; $CHANGED"
[ "$(blkid -s TYPE -o value "$PART" 2>/dev/null || true)" = ext4 ] || die "$PART is not ext4; $CHANGED"
say "$PART: ext4 \"$LABEL\", UUID $UUID"

# ---- 3. the mount unit ------------------------------------------------------------
UNIT_TEXT=$(render_unit "$UUID")
case $UNIT_TEXT in *@STORE_UUID@*) die "the rendered mount unit still holds @STORE_UUID@; $CHANGED" ;; esac
grep -qx "What=/dev/disk/by-uuid/$UUID" <<< "$UNIT_TEXT" \
  || die "the rendered mount unit does not name UUID $UUID; $CHANGED"
if [ -e "$UNIT_PATH" ]; then
  if printf '%s\n' "$UNIT_TEXT" | cmp -s - "$UNIT_PATH"; then
    say "$UNIT_PATH unchanged"
  else
    die "$UNIT_PATH is there and differs from the one for UUID $UUID; it is not replaced"
  fi
else
  printf '%s\n' "$UNIT_TEXT" > "$UNIT_PATH.new"
  chmod 644 "$UNIT_PATH.new"
  mv -f "$UNIT_PATH.new" "$UNIT_PATH"
  systemctl daemon-reload
  say "installed $UNIT_PATH"
fi
if [ -L "$MNT" ] || { [ -e "$MNT" ] && [ ! -d "$MNT" ]; }; then
  die "$MNT is a symlink or not a directory; it is not used"
fi
[ -d "$MNT" ] || { install -d -m 0755 "$MNT"; say "made $MNT"; }
if [ "$(systemctl is-enabled "$UNIT_NAME" 2>/dev/null || true)" != enabled ]; then
  systemctl enable -q "$UNIT_NAME"
  say "enabled $UNIT_NAME"
fi
if [ "$(findmnt -n -o UUID -M "$MNT" 2>/dev/null || true)" != "$UUID" ]; then
  findmnt -n -M "$MNT" >/dev/null 2>&1 && die "something else is mounted at $MNT"
  systemctl start "$UNIT_NAME"
  say "mounted $MNT"
fi
[ "$(findmnt -n -o UUID -M "$MNT")" = "$UUID" ] || die "$MNT is not the store (UUID $UUID) after the start"

OPTS=",$(findmnt -n -o OPTIONS -M "$MNT"),"
for o in "${STORE_OPTS[@]}"; do
  case $OPTS in *",$o,"*) ;; *) die "$MNT is mounted without $o (options ${OPTS:1:-1}); the unit must mount it ${STORE_OPTS[*]}" ;; esac
done

# ---- 4. the folders ---------------------------------------------------------------
make_dirs "$MNT" "$USER_NAME" "$GROUP_NAME"
say "done: $MNT is the store, UUID $UUID, folders owned by $USER_NAME"
