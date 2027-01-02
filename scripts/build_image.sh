#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Build the terminal's factory image (docs/factory-image.md), with one command on munin.
#
#   scripts/build_image.sh [--ref REF | --worktree] [--out DIR] [--radio-usb PORT] [--op-usb PORT]
#                          [--core DIR [--core-ref REF]] [--sdrplay FILE] [--ssh-key FILE.pub]
#                          [--image-version V] [--fault gale-term|root] [--keep-vm] [--vm-cpus N]
#                          [--vm-mem MB] [--vm-dir DIR]
#                          [--profile DIR] [--work-dir DIR] [--config-only]
# --profile DIR   downstream appliance (docs/factory-image.md). Requires --work-dir
#                 outside this checkout for scratch, VM and output.
# --config-only   write the mkosi inputs and staging list under --work-dir and exit
#                 before downloading, building or starting a VM.
#
# munin itself changes nothing: no package is installed, no root is used, no unit is
# touched. mkosi needs root, so it runs as root inside a throwaway KVM build VM:
#   1. Ubuntu's official 24.04 cloud image (cloud-images.ubuntu.com/noble/current),
#      downloaded once and checked against its SHA256SUMS (and their signature, when
#      ubuntu-cloudimage-keyring is on munin), is the VM's backing disk. The VM writes
#      only to its own qcow2 overlay, kept between builds as a package cache.
#   2. A cloud-init NoCloud seed (a vfat volume labelled cidata: mkfs.vfat and mtools)
#      gives the VM a build user, a throwaway ssh key made here, and the packages:
#      mkosi, systemd-ukify, systemd-boot, cmake, build-essential, ...
#   3. QEMU runs as this user (-enable-kvm), with ssh on a 127.0.0.1 port only.
#   4. This repo at REF (git archive, without sources/) goes in over ssh. In the VM:
#      ale-scan and ale-engine are built with cmake (Release), staged under
#      /opt/greybeard-ale with the Python tools gale-term needs, and
#      `mkosi -C image --extra-tree=STAGE:/ build` makes the disk image.
#   5. The image comes back zstd-compressed and is unpacked, sparse, to
#      DIR/gale-terminal.raw (default .tmp/image under the repo), with BUILD.txt and
#      mkosi's manifest. The VM is powered off.
#
# Everything lives under .tmp/ in this checkout (TMPDIR too): .tmp/cloud (the cloud
# image), .tmp/buildvm (overlay, key, seed, serial log), .tmp/image (the output).
# --vm-dir DIR puts cloud/ and buildvm/ under DIR instead, to use a warm build VM made by
# another checkout (its package cache). One build at a time per VM: buildvm/lock.
#
# --ref REF       build this commit (default HEAD). The image records it in /opt/greybeard-ale/COMMIT.
# --worktree      build the working tree's files as they are (tracked and untracked, not
#                 ignored), recorded as HEAD's commit + "-dirty". For development only.
# --radio-usb P   USB port path (as udev's KERNELS, e.g. 1-4) of the radio's USB audio
#                 interface: ALSA card id gale-radio. Unset: no rule (the HP's ports are
#                 read on arrival, M4).
# --op-usb P      the same for the operator's headset: ALSA card id gale-op.
# --core DIR      a checkout of the MARS message core (Alex-Pennington/phoenix_nest_mars).
#                 Its src/appliance-core at --core-ref (default HEAD; committed files only)
#                 is built in the VM and staged as /opt/greybeard-ale/bin/appliance-core,
#                 with its commit in /opt/greybeard-ale/CORE_COMMIT, and the binary is also
#                 copied beside the image, to the --out directory (OUT/appliance-core), for
#                 scripts/test_image_qemu.sh's fixture.
#                 Without --core the image has no core: appliance-core.service is skipped
#                 and gale-term runs without --core-port, as before.
# --sdrplay FILE  SDRplay's own Linux installer (SDRplay_RSP_API-Linux-3.x.run), from a
#                 private store outside any git repo. The image it makes is PRIVATE: it
#                 carries SDRplay's closed library and service, which the SDRplay EULA
#                 does not let us redistribute (docs/terminal-plan.md section 6). Never
#                 publish it, never commit it, never put it on GitHub or in a release.
#                 The installer is not run (it is interactive and installs into the
#                 running host). Its makeself payload is unpacked in the VM, never here,
#                 and what its install_lib.sh would install goes into the image at the
#                 same paths: /usr/local/lib/libsdrplay_api.so.3*, /opt/sdrplay_api/
#                 sdrplay_apiService, and sdrplay.service (written here, without
#                 [Install]: ale-scan-launch starts and stops it). ale-scan is built
#                 against the library (CMakeLists.txt: GALE_HAVE_SDRPLAY), and mkosi
#                 adds libusb-1.0-0, which the service needs. The headers stay in the
#                 build VM, and the build's directory there is removed afterwards.
#                 Guards: FILE must be outside any git work tree; --out defaults to
#                 .tmp/image-private (mode 700) and must be outside a git work tree or
#                 ignored by it; the image carries /opt/greybeard-ale/SDRPLAY ("PRIVATE
#                 ..."), and OUT gets PRIVATE-SDRPLAY.txt and BUILD.txt "private: yes".
# --ssh-key F     the public key munin pushes updates with (scripts/push_update.sh): one
#                 OpenSSH public key line, from a path outside the repo, never a tracked
#                 file. It becomes /etc/ssh/gale_authorized_keys, root's only key, on the
#                 read-only root. Without it the image has no authorized key and sshd does not
#                 run (docs/factory-image.md, Updates).
# --image-version V  the image's version (default: the build's UTC time, YYYYMMDD.HHMMSS).
#                 It goes into os-release (IMAGE_VERSION), the UKI and the root slot's label.
#                 systemd-boot boots the entry with the highest version first, so an update
#                 must carry a higher one than the root it replaces.
# --fault gale-term  TEST ONLY: a root whose gale-term never stays up (a drop-in sets its
#                 ExecStart to /bin/false), for the boot-counting rollback test
#                 (scripts/test_update_qemu.sh). Recorded in COMMIT and BUILD.txt.
# --fault root    TEST ONLY: a UKI whose root never appears in the initrd: its command line
#                 adds systemd.verity_root_data= naming a partition UUID that no disk has,
#                 so the initrd waits out the device timeout and enters emergency mode.
#                 The image itself is whole (its root hash matches its partitions).
# --keep-vm       leave the build VM running (ssh port in .tmp/buildvm/ssh_port).
# --vm-cpus N, --vm-mem MB   the build VM's size (default 4 CPUs, 5120 MB or 12288 with --profile). On munin, QEMU
#                 runs inside the Claude sessions' shared cgroup (claude-daemon.service,
#                 memory.max 9 GiB), where an 8 GiB VM was killed twice by the memory-cgroup
#                 OOM killer. At 3072 MB, systemd-repart's mkfs of the root failed twice with
#                 "No space left on device" while the VM's disk had 43 GB free (cause not
#                 found); 5120 MB builds.
#
# Build inputs that are NOT in this prototype (docs/factory-image.md, Build inputs):
# Wi-Fi and WireGuard credentials (from a path outside the repo), the modem receivers
# and wwv_live. The SDRplay API only with --sdrplay, above.
set -euo pipefail

REF=HEAD WORKTREE=0 OUT= RADIO_USB= OP_USB= KEEP_VM=0 VM_CPUS=4 VM_MEM= CORE_DIR= CORE_REF=HEAD SDRPLAY_RUN=
SSH_KEY= IMAGE_VERSION= FAULT= VM_DIR=
PROFILE='' WORK_DIR='' CONFIG_ONLY=0
while [ $# -gt 0 ]; do
  case $1 in
    --ref) REF=$2; shift 2 ;;
    --worktree) WORKTREE=1; shift ;;
    --profile) PROFILE=$(realpath -e -- "$2"); shift 2 ;;
    --work-dir) WORK_DIR=$(realpath -m -- "$2"); shift 2 ;;
    --config-only) CONFIG_ONLY=1; shift ;;
    --out) OUT=$2; shift 2 ;;
    --radio-usb) RADIO_USB=$2; shift 2 ;;
    --op-usb) OP_USB=$2; shift 2 ;;
    --core) CORE_DIR=$2; shift 2 ;;
    --core-ref) CORE_REF=$2; shift 2 ;;
    --sdrplay) SDRPLAY_RUN=$2; shift 2 ;;
    --ssh-key) SSH_KEY=$2; shift 2 ;;
    --image-version) IMAGE_VERSION=$2; shift 2 ;;
    --fault) FAULT=$2; shift 2 ;;
    --vm-dir) VM_DIR=$2; shift 2 ;;
    --keep-vm) KEEP_VM=1; shift ;;
    --vm-cpus) VM_CPUS=$2; shift 2 ;;
    --vm-mem) VM_MEM=$2; shift 2 ;;
    -h|--help) sed -n '3,98p' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
# With 3 GiB profile slots, repart failed at mkfs with 5120 MiB and at verity
# with 7168 MiB despite ample disk space. Use the tested 12 GiB build size.
if [[ -z $VM_MEM ]]; then
  if [[ -n $PROFILE ]]; then VM_MEM=12288; else VM_MEM=5120; fi
fi
for p in "$RADIO_USB" "$OP_USB"; do
  [ -z "$p" ] || [[ $p =~ ^[0-9]+-[0-9]+(\.[0-9]+)*$ ]] || { echo "not a USB port path: $p" >&2; exit 2; }
done

IMAGE_VERSION=${IMAGE_VERSION:-$(date -u +%Y%m%d.%H%M%S)}
[[ $IMAGE_VERSION =~ ^[0-9][0-9A-Za-z.]{0,23}$ ]] || { echo "--image-version: digits, letters and dots, 24 at most: $IMAGE_VERSION" >&2; exit 2; }
case $FAULT in ''|gale-term|root) ;; *) echo "--fault gale-term|root (test only)" >&2; exit 2 ;; esac

REPO=$(cd "$(dirname "$0")/.." && pwd)
if [[ -n $PROFILE || $CONFIG_ONLY = 1 ]]; then
  [[ -n $WORK_DIR ]] || { echo "--profile and --config-only require --work-dir" >&2; exit 2; }
fi
if [[ -n $PROFILE && ( -n $CORE_DIR || $FAULT = gale-term ) ]]; then
  echo "--profile excludes --core and --fault gale-term" >&2; exit 2
fi
T=${WORK_DIR:-$REPO/.tmp}
VM_DIR=${VM_DIR:-$T}
if [[ -n $WORK_DIR ]]; then
  for dir in "$T" "$T/tmp" "$VM_DIR/cloud" "$VM_DIR/buildvm" "${OUT:-$T/image}" "$T/image-private"; do
    case $(realpath -m -- "$dir")/ in
      "$(realpath "$REPO")/"*) echo "--work-dir, VM and output must be outside the checkout" >&2; exit 2 ;;
    esac
  done
  VM_DIR=$(realpath -m -- "$VM_DIR")
fi
CLOUD=$VM_DIR/cloud BV=$VM_DIR/buildvm
SSH_KEY_FP=none
if [ -n "$SSH_KEY" ]; then
  [ -f "$SSH_KEY" ] || { echo "--ssh-key: no file $SSH_KEY" >&2; exit 2; }
  if git -C "$REPO" ls-files --error-unmatch -- "$(realpath "$SSH_KEY")" >/dev/null 2>&1; then
    echo "--ssh-key: $SSH_KEY is a tracked file; the key is a build input from outside the repo" >&2; exit 2
  fi
  grep -q 'PRIVATE KEY' "$SSH_KEY" && { echo "--ssh-key: $SSH_KEY is a private key; give the .pub" >&2; exit 2; }
  [ "$(grep -c . "$SSH_KEY")" = 1 ] || { echo "--ssh-key: $SSH_KEY must hold one public key line" >&2; exit 2; }
  SSH_KEY_FP=$(ssh-keygen -l -f "$SSH_KEY" 2>/dev/null) || { echo "--ssh-key: $SSH_KEY is not an OpenSSH public key" >&2; exit 2; }
fi

# The SDRplay installer, checked here without running it: a makeself archive whose
# header names SDRplay's package, outside any git work tree.
SDRPLAY_SHA=none SDRPLAY_LABEL= SDRPLAY_OFF= SDRPLAY_SIZE=
if [ -n "$SDRPLAY_RUN" ]; then
  [ -f "$SDRPLAY_RUN" ] && [ -r "$SDRPLAY_RUN" ] || { echo "--sdrplay: cannot read $SDRPLAY_RUN" >&2; exit 2; }
  SDRPLAY_RUN=$(cd "$(dirname "$SDRPLAY_RUN")" && pwd)/$(basename "$SDRPLAY_RUN")
  if git -C "$(dirname "$SDRPLAY_RUN")" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    echo "--sdrplay: refusing $SDRPLAY_RUN: it is inside a git work tree. Keep SDRplay's installer in a private store outside every repo." >&2
    exit 2
  fi
  SDRPLAY_LABEL=$(head -n 40 "$SDRPLAY_RUN" | sed -n 's/^label="\(SDRplay RSP API Install Package [^"]*\)"$/\1/p')
  hdr_lines=$(head -n 600 "$SDRPLAY_RUN" | sed -n 's/^offset=`head -n \([0-9]*\) "$0" | wc -c.*/\1/p' | head -1)
  SDRPLAY_SIZE=$(head -n 40 "$SDRPLAY_RUN" | sed -n 's/^filesizes="\([0-9]*\)"$/\1/p')
  [ -n "$SDRPLAY_LABEL" ] && [ -n "$hdr_lines" ] && [ -n "$SDRPLAY_SIZE" ] \
    || { echo "--sdrplay: $SDRPLAY_RUN is not an SDRplay RSP API makeself installer" >&2; exit 2; }
  SDRPLAY_OFF=$(head -n "$hdr_lines" "$SDRPLAY_RUN" | wc -c)
  SDRPLAY_SHA=$(sha256sum "$SDRPLAY_RUN" | cut -d' ' -f1)
fi

if [ -n "$SDRPLAY_RUN" ]; then
  # A private image goes to its own directory, never the default one.
  OUT=${OUT:-$T/image-private}
  mkdir -p "$OUT"
  chmod 700 "$OUT"
  if git -C "$OUT" rev-parse --is-inside-work-tree >/dev/null 2>&1 && ! git -C "$OUT" check-ignore -q "$OUT/gale-terminal.raw"; then
    echo "--sdrplay: refusing --out $OUT: it is in a git work tree and not ignored there. A private image never goes where git can take it." >&2
    exit 2
  fi
fi
OUT=${OUT:-$T/image}
mkdir -p "$T/tmp" "$CLOUD" "$BV" "$OUT"
OUT=$(cd "$OUT" && pwd)
export TMPDIR=$T/tmp
say() { echo "[build_image] $(date -u +%H:%M:%SZ) $*" >&2; }
T0=$(date +%s)

exec 9> "$BV/lock"
flock -n 9 || { say "another build_image.sh holds $BV/lock"; exit 1; }

# Freeze the same inputs for inspection and for transfer to the build VM.
PLAN=$(mktemp -d "$TMPDIR/factory.XXXXXXXX")
if [[ $CONFIG_ONLY = 0 ]]; then trap 'rm -rf -- "$PLAN"' EXIT; fi
if [[ -n $PROFILE || $CONFIG_ONLY = 1 ]]; then
  inputs=(image)
  if [[ -n $PROFILE ]]; then inputs+=(scripts/install_gale_kiosk.sh apps/gale-web/kiosk); fi
  if [[ $WORKTREE = 1 ]]; then
    tar -C "$REPO" -cf - "${inputs[@]}" | tar -C "$PLAN" -xf -
  else
    git -C "$REPO" archive "$REF" -- "${inputs[@]}" | tar -C "$PLAN" -xf -
  fi
fi
if [[ -n $PROFILE ]]; then
  python3 -I "$REPO/scripts/image_profile.py" "$PROFILE" "$PLAN"
  if [[ -n $SDRPLAY_RUN ]] && ! grep -qx ale-scan "$PLAN/targets"; then
    echo "--sdrplay requires ale-scan" >&2; exit 2
  fi
else
  printf '%s\n' ale-scan ale-engine > "$PLAN/targets"
  # gale_key.py: gale-term imports it at start (Send's k, stage 6a), and it imports radio_mode.py
  # (the radio's DIG mode) and services.py (the service tables' one loader, docs/services.md):
  # without either it fails at import. cat_guard.py is the 0xBE guard. No CAT writer ships: only
  # the station controller writes CAT (docs/station-controller.md). gale_voice.py: the Voice view,
  # with the codec2 package (image/mkosi.conf).
  # tests/test_build_image_tools.py holds this list closed under each tool's own imports.
  for t in gale_term.py gale_ctl.py gale_msg.py lqa_db.py repair_captures.py daylog.py ale_health.py gps_pps.py \
           gale_key.py cat_guard.py radio_mode.py services.py gale_voice.py sdr_input.py; do
    echo "$t"
  done > "$PLAN/tools"
fi
{
  while read -r t; do echo "755 bld/$t opt/greybeard-ale/bin/$t"; done < "$PLAN/targets"
  while read -r t; do echo "644 src/tools/$t opt/greybeard-ale/tools/$t"; done < "$PLAN/tools"
  echo "644 src/LICENSE opt/greybeard-ale/LICENSE"
} > "$PLAN/install.list"
if [[ $CONFIG_ONLY = 1 ]]; then
  printf "%s\n" "$VM_MEM" > "$PLAN/vm-mem"
  printf '%s\n' "$PLAN"
  exit 0
fi

# ---- 1. The cloud image -------------------------------------------------------------
BASE_URL=https://cloud-images.ubuntu.com/noble/current
BASE=$CLOUD/noble-server-cloudimg-amd64.img
if [ ! -f "$BASE" ]; then
  say "downloading Ubuntu 24.04 cloud image from $BASE_URL"
  curl -fsSL -o "$CLOUD/SHA256SUMS" "$BASE_URL/SHA256SUMS"
  curl -fsSL -o "$CLOUD/SHA256SUMS.gpg" "$BASE_URL/SHA256SUMS.gpg"
  curl -fSL --progress-bar -o "$BASE.part" "$BASE_URL/noble-server-cloudimg-amd64.img"
  (cd "$CLOUD" && grep ' \*\?noble-server-cloudimg-amd64.img$' SHA256SUMS | sed 's/\.img$/.img.part/' | sha256sum -c -) \
    || { say "cloud image checksum does not match SHA256SUMS"; exit 1; }
  mv "$BASE.part" "$BASE"
fi
KEYRING=/usr/share/keyrings/ubuntu-cloudimage-keyring.gpg
if [ -f "$KEYRING" ] && [ -f "$CLOUD/SHA256SUMS.gpg" ]; then
  gpgv --keyring "$KEYRING" "$CLOUD/SHA256SUMS.gpg" "$CLOUD/SHA256SUMS" 2>/dev/null \
    || { say "SHA256SUMS signature does not verify"; exit 1; }
fi

# ---- 2. The build VM's disk, key and seed (made once) --------------------------------
DISK=$BV/disk.qcow2
if [ ! -f "$DISK" ]; then
  say "making the build VM's overlay disk (backing: the cloud image, never written)"
  qemu-img create -q -f qcow2 -F qcow2 -b "$BASE" "$DISK" 60G
fi
[ -f "$BV/id_ed25519" ] || ssh-keygen -q -t ed25519 -N '' -C gale-buildvm -f "$BV/id_ed25519"
if [ ! -f "$BV/seed.img" ]; then
  mkdir -p "$BV/seed"
  printf 'instance-id: gale-buildvm-1\nlocal-hostname: gale-buildvm\n' > "$BV/seed/meta-data"
  cat > "$BV/seed/user-data" <<EOF
#cloud-config
users:
  - name: builder
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    lock_passwd: true
    ssh_authorized_keys:
      - $(cat "$BV/id_ed25519.pub")
ssh_pwauth: false
package_update: true
packages:
  - mkosi
  - systemd-ukify
  - systemd-boot
  - systemd-boot-efi
  - systemd-container
  - python3-pefile
  - build-essential
  - cmake
  - libsqlite3-dev
  - git
  - mtools
  - dosfstools
  - e2fsprogs
  - squashfs-tools
  - erofs-utils
  - cryptsetup-bin
  - zstd
EOF
  /usr/sbin/mkfs.vfat -n CIDATA -C "$BV/seed.img.part" 2048 >/dev/null
  mcopy -i "$BV/seed.img.part" "$BV/seed/meta-data" "$BV/seed/user-data" ::/
  mv "$BV/seed.img.part" "$BV/seed.img"
fi

# ---- 3. Start the VM ------------------------------------------------------------------
PORT=$(python3 -I -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')
echo "$PORT" > "$BV/ssh_port"
SSH=(ssh -q -i "$BV/id_ed25519" -p "$PORT" -o BatchMode=yes -o StrictHostKeyChecking=no
     -o UserKnownHostsFile=/dev/null -o ConnectTimeout=5 -o ServerAliveInterval=15 builder@127.0.0.1)
VMPID= ID=
stop_vm() {
  [ -n "$VMPID" ] || return 0
  # A private build's directory in the VM holds SDRplay's files: removed whatever the
  # outcome, so the build VM's disk keeps no copy (--keep-vm too).
  if [ -n "$SDRPLAY_RUN" ] && [ -n "$ID" ]; then
    "${SSH[@]}" "sudo rm -rf ~/b/$ID" >/dev/null 2>&1 && say "removed the build's directory in the VM (it held SDRplay's files)" \
      || say "WARNING: could not remove ~/b/$ID in the build VM; it holds SDRplay's files"
  fi
  if [ "$KEEP_VM" = 1 ]; then say "build VM left running (pid $VMPID, ssh port $PORT)"; return 0; fi
  "${SSH[@]}" 'sudo systemctl poweroff' >/dev/null 2>&1 || true
  for _ in $(seq 60); do kill -0 "$VMPID" 2>/dev/null || break; sleep 1; done
  kill "$VMPID" 2>/dev/null || true
  say "build VM stopped"
}
trap 'stop_vm; rm -rf -- "$PLAN"' EXIT
say "starting the build VM ($VM_CPUS CPUs, $VM_MEM MB, ssh 127.0.0.1:$PORT)"
qemu-system-x86_64 -machine q35,accel=kvm -cpu host -smp "$VM_CPUS" -m "$VM_MEM" \
  -drive file="$DISK",if=virtio,format=qcow2 \
  -drive file="$BV/seed.img",if=virtio,format=raw,readonly=on \
  -nic user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:$PORT-:22 \
  -display none -serial file:"$BV/serial.log" -pidfile "$BV/qemu.pid" -daemonize
VMPID=$(cat "$BV/qemu.pid")
for i in $(seq 120); do
  "${SSH[@]}" true 2>/dev/null && break
  [ "$i" = 120 ] && { say "the build VM's ssh did not come up (see $BV/serial.log)"; exit 1; }
  sleep 3
done
say "build VM up; waiting for cloud-init (first run installs the packages)"
"${SSH[@]}" 'cloud-init status --wait >/dev/null; cloud-init status' | sed 's/^/[build VM] /' >&2
"${SSH[@]}" 'command -v mkosi >/dev/null && command -v ukify >/dev/null && command -v bootctl >/dev/null' \
  || { say "the build VM lacks mkosi, ukify or bootctl"; exit 1; }

# ---- 4. Source in, build in the VM ----------------------------------------------------
SHA=$(git -C "$REPO" rev-parse --short=12 "$REF")
if [ "$WORKTREE" = 1 ]; then
  [ "$REF" = HEAD ] || { echo "--worktree builds the working tree; drop --ref" >&2; exit 2; }
  COMMIT="$SHA-dirty"
  mksrc() {
    git -C "$REPO" ls-files -z -c -o --exclude-standard -- . ':(exclude)sources' ':(exclude).ai-rules' ':(exclude).tmp' \
      | (cd "$REPO" && tar --null -T - -cf - --ignore-failed-read)
  }
else
  COMMIT=$SHA
  mksrc() { git -C "$REPO" archive --format=tar "$REF" -- . ':(exclude)sources' ':(exclude).ai-rules'; }
fi
[ -z "$FAULT" ] || COMMIT="$COMMIT-fault-$FAULT"
ID=$(date -u +%Y%m%dT%H%M%SZ)-$COMMIT
say "building $COMMIT in the VM (build $ID)"
mksrc | "${SSH[@]}" "mkdir -p ~/b/$ID/src && tar -x -C ~/b/$ID/src"
tar -C "$PLAN" -cf - . | "${SSH[@]}" "mkdir ~/b/$ID/plan && tar -x -C ~/b/$ID/plan"
CORE_COMMIT=none
if [ -n "$CORE_DIR" ]; then
  CORE_COMMIT=$(git -C "$CORE_DIR" rev-parse --short=12 "$CORE_REF") || { echo "--core: no commit $CORE_REF in $CORE_DIR" >&2; exit 2; }
  say "the message core: $CORE_DIR src/appliance-core at $CORE_COMMIT"
  git -C "$CORE_DIR" archive --format=tar "$CORE_REF" -- src/appliance-core \
    | "${SSH[@]}" "mkdir -p ~/b/$ID/core && tar -x -C ~/b/$ID/core"
fi

AUDIO_RULES="# USB audio by port path (scripts/build_image.sh --radio-usb / --op-usb).
"
[ -n "$RADIO_USB" ] && AUDIO_RULES+="SUBSYSTEM==\"sound\", KERNEL==\"card*\", KERNELS==\"$RADIO_USB\", ATTR{id}=\"gale-radio\"
"
[ -n "$OP_USB" ] && AUDIO_RULES+="SUBSYSTEM==\"sound\", KERNEL==\"card*\", KERNELS==\"$OP_USB\", ATTR{id}=\"gale-op\"
"
[ -n "$RADIO_USB$OP_USB" ] || AUDIO_RULES+="# None given at build time: no stable ALSA names yet (the HP's ports are read on arrival, M4).
"
printf '%s' "$AUDIO_RULES" | "${SSH[@]}" "cat > ~/b/$ID/71-gale-audio.rules"
if [ -n "$SSH_KEY" ]; then
  "${SSH[@]}" "cat > ~/b/$ID/gale_authorized_keys" < "$SSH_KEY"
fi

SDRPLAY_NOTE=none
if [ -n "$SDRPLAY_RUN" ]; then
  # The makeself payload (a gzip tar after the header's lines) goes to the VM as bytes;
  # nothing of the installer runs, here or there.
  SDRPLAY_NOTE="PRIVATE image: SDRplay API from $(basename "$SDRPLAY_RUN") sha256 $SDRPLAY_SHA ($SDRPLAY_LABEL). SDRplay EULA: not ours to redistribute. Never publish, commit or release this image (docs/factory-image.md, SDRplay API)."
  say "the SDRplay API: $(basename "$SDRPLAY_RUN") sha256 $SDRPLAY_SHA; this image is PRIVATE"
  tail -c +$((SDRPLAY_OFF + 1)) "$SDRPLAY_RUN" | head -c "$SDRPLAY_SIZE" \
    | "${SSH[@]}" "mkdir -p ~/b/$ID/sdrplay-pkg && tar -xz -C ~/b/$ID/sdrplay-pkg --no-same-owner"
  printf '%s\n' "$SDRPLAY_NOTE" | "${SSH[@]}" "cat > ~/b/$ID/sdrplay-note"
fi

# ssh joins these into one command line, so none may be empty (FAULT is "none" then).
"${SSH[@]}" bash -s -- "$ID" "$COMMIT" "$CORE_COMMIT" "$IMAGE_VERSION" "${FAULT:-none}" <<'VMEOF'
set -euo pipefail
ID=$1 COMMIT=$2 CORE_COMMIT=$3 IMAGE_VERSION=$4 FAULT=$5
B=~/b/$ID
cd "$B"
# Packages added to the seed after a VM was first made are not installed by cloud-init
# again (it runs once per instance): install what is missing here.
need=$(for p in erofs-utils libsqlite3-dev; do dpkg -s "$p" >/dev/null 2>&1 || echo "$p"; done)
[ -z "$need" ] || sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q $need > apt.log 2>&1 \
  || { tail -20 apt.log >&2; exit 1; }
G=$B/stage/opt/greybeard-ale
mapfile -t targets < plan/targets
if [ -d plan/image ]; then
  mv src/image original-image
  mv plan/image src/image
fi
MKX=()
if [ -d sdrplay-pkg ]; then
  # What the installer's install_lib.sh would install (amd64), at its paths. The
  # library and headers also go into a prefix of this build only, for cmake, so the
  # build VM's own system never holds them and a later build without --sdrplay
  # cannot pick them up.
  P=$B/sdrplay-pkg
  V=$(sed -n 's/^VERS="\([0-9.]*\)"$/\1/p' "$P/install_lib.sh")
  MV=$(sed -n 's/^MAJVERS="\([0-9]*\)"$/\1/p' "$P/install_lib.sh")
  [ -n "$V" ] && [ -n "$MV" ] && [ -f "$P/amd64/libsdrplay_api.so.$V" ] && [ -f "$P/amd64/sdrplay_apiService" ] \
    || { echo "[build VM] the SDRplay package lacks amd64/libsdrplay_api.so.$V or amd64/sdrplay_apiService" >&2; exit 1; }
  D=$B/sdrplay-dev
  install -D -m 644 "$P/amd64/libsdrplay_api.so.$V" "$D/lib/libsdrplay_api.so.$V"
  ln -sf "libsdrplay_api.so.$V" "$D/lib/libsdrplay_api.so.$MV"
  ln -sf "libsdrplay_api.so.$MV" "$D/lib/libsdrplay_api.so"
  install -d "$D/include" && install -m 644 "$P"/inc/sdrplay_api*.h "$D/include/"
  install -D -m 644 "$P/amd64/libsdrplay_api.so.$V" "$B/stage/usr/local/lib/libsdrplay_api.so.$V"
  ln -sf "libsdrplay_api.so.$V" "$B/stage/usr/local/lib/libsdrplay_api.so.$MV"
  install -D -m 755 "$P/amd64/sdrplay_apiService" "$B/stage/opt/sdrplay_api/sdrplay_apiService"
  # The installer's unit (install_lib.sh) has Restart=on-failure, RestartSec=1 and
  # StartLimitIntervalSec=0: a service that keeps dying is restarted every second,
  # forever. Here ale-scan-launch owns it: it starts it for the radio and stops it
  # when ale-scan ends. So no [Install] (never enabled) and no Restart= (a dead
  # service fails ale-scan, and the launcher's own policy takes over).
  install -d "$B/stage/usr/lib/systemd/system"
  cat > "$B/stage/usr/lib/systemd/system/sdrplay.service" <<'UNIT'
# The SDRplay API service, in a PRIVATE image only (scripts/build_image.sh --sdrplay).
# Started and stopped by /opt/greybeard-ale/libexec/ale-scan-launch, never enabled.
[Unit]
Description=SDRplay API Service

[Service]
Type=simple
User=root
ExecStart=/opt/sdrplay_api/sdrplay_apiService
UNIT
  install -d "$G"
  cp sdrplay-note "$G/SDRPLAY"
  echo "SDRplay API $V" >> "$G/SDRPLAY"
  MKX=(--package=libusb-1.0-0)
  CM=(-DCMAKE_PREFIX_PATH="$D" -DCMAKE_SKIP_RPATH=ON)
  echo "[build VM] cmake: ${targets[*]} (Release; SDRplay API $V: ale-scan drives the RSP2)" >&2
else
  CM=()
  echo "[build VM] cmake: ${targets[*]} (Release; no SDRplay API: replay-only ale-scan)" >&2
fi
cmake -S src -B bld -DCMAKE_BUILD_TYPE=Release "${CM[@]}" > cmake.log 2>&1
grep -i sdrplay cmake.log >&2 || true
nice cmake --build bld -j"$(nproc)" --target "${targets[@]}" > build.log 2>&1 || { tail -30 build.log >&2; exit 1; }
if [ -d sdrplay-pkg ]; then
  grep -q 'SDRplay API: ' cmake.log && readelf -d bld/ale-scan | grep -q "NEEDED.*\[libsdrplay_api.so.$MV\]" \
    || { echo "[build VM] ale-scan was not built against the SDRplay API" >&2; exit 1; }
  ! readelf -d bld/ale-scan | grep -q 'RPATH\|RUNPATH' || { echo "[build VM] ale-scan has an RPATH" >&2; exit 1; }
fi
while read -r mode source dest; do
  install -D -m "$mode" "$source" "$B/stage/$dest"
done < plan/install.list
echo "$COMMIT" > "$G/COMMIT"
if [ -d core/src/appliance-core ]; then
  echo "[build VM] cmake: appliance-core (Release), the message core at $CORE_COMMIT" >&2
  cmake -S core/src/appliance-core -B bld-core -DCMAKE_BUILD_TYPE=Release > cmake-core.log 2>&1 \
    || { tail -30 cmake-core.log >&2; exit 1; }
  nice cmake --build bld-core -j"$(nproc)" --target appliance-core > build-core.log 2>&1 \
    || { tail -30 build-core.log >&2; exit 1; }
  install -D -m 755 bld-core/appliance-core "$G/bin/appliance-core"
  echo "$CORE_COMMIT" > "$G/CORE_COMMIT"
fi
install -D -m 644 71-gale-audio.rules "$B/stage/usr/lib/udev/rules.d/71-gale-audio.rules"
# The authorized key for munin's pushed updates (--ssh-key), on the read-only root.
[ ! -f gale_authorized_keys ] || install -D -m 644 gale_authorized_keys "$B/stage/etc/ssh/gale_authorized_keys"
if [ "$FAULT" = gale-term ]; then  # TEST ONLY (--fault): gale-term never stays up
  mkdir -p "$B/stage/usr/lib/systemd/system/gale-term.service.d"
  printf '# TEST ONLY: scripts/build_image.sh --fault gale-term\n[Service]\nExecStart=\nExecStart=/bin/false\n' \
    > "$B/stage/usr/lib/systemd/system/gale-term.service.d/99-test-fault.conf"
fi
sudo chown -R root:root "$B/stage" src/image
mkdir -p out ~/mkosi-workspace ~/mkosi-cache
MK=(--workspace-dir="$HOME/mkosi-workspace" --cache-dir="$HOME/mkosi-cache" -f)
echo "[build VM] mkosi $(mkosi --version 2>/dev/null | head -1): the initrd (image/initrd)" >&2
# image/boot-try/ (emergency and rescue reboot on a counted try) goes into the initrd and the
# image alike: one source for both.
BT=(--extra-tree="$B/src/image/boot-try:/")
if [ "$FAULT" = root ]; then  # TEST ONLY (--fault root): the initrd never finds the root
  MKX+=(--kernel-command-line=systemd.verity_root_data=/dev/disk/by-partuuid/00000000-0000-4000-8000-00000000fa17)
fi
sudo mkosi -C src/image/initrd --output-dir="$B/out/initrd" "${BT[@]}" "${MK[@]}" build > mkosi-initrd.log 2>&1 \
  || { tail -60 mkosi-initrd.log >&2; exit 1; }
INITRD=$(ls "$B"/out/initrd/initrd*.cpio* | head -1)
echo "[build VM] initrd $(basename "$INITRD") $(du -h "$INITRD" | cut -f1); now the image" >&2
sudo mkosi -C src/image --extra-tree="$B/stage:/" "${BT[@]}" --initrd="$INITRD" --image-version="$IMAGE_VERSION" \
  --output-dir="$B/out" "${MK[@]}" "${MKX[@]}" build \
  > mkosi.log 2>&1 || { tail -60 mkosi.log >&2; exit 1; }
sudo chown -R "$(id -u):$(id -g)" out
ls -la out >&2
zstd -q -T0 -3 out/gale-terminal.raw -o out/gale-terminal.raw.zst
rm -f out/gale-terminal.raw
VMEOF

# ---- 5. Image out -----------------------------------------------------------------------
# The marker goes in before the image does, and a public build takes away a stale one.
if [ -n "$SDRPLAY_RUN" ]; then
  printf '%s\n%s\n' "$SDRPLAY_NOTE" "The image's /opt/greybeard-ale/SDRPLAY says the same." > "$OUT/PRIVATE-SDRPLAY.txt"
else
  rm -f "$OUT/PRIVATE-SDRPLAY.txt"
fi
say "copying the image out"
"${SSH[@]}" "cat ~/b/$ID/out/gale-terminal.raw.zst" > "$OUT/gale-terminal.raw.zst.part"
zstd -q -d -f "$OUT/gale-terminal.raw.zst.part" -o "$OUT/gale-terminal.raw.part"
rm -f "$OUT/gale-terminal.raw.zst.part"
mv -f "$OUT/gale-terminal.raw.part" "$OUT/gale-terminal.raw"
"${SSH[@]}" "cat ~/b/$ID/out/gale-terminal.manifest" > "$OUT/gale-terminal.manifest" 2>/dev/null || true
"${SSH[@]}" "cat ~/b/$ID/mkosi.log" > "$OUT/mkosi.log" 2>/dev/null || true
rm -f "$OUT/appliance-core"
if [ "$CORE_COMMIT" != none ]; then
  "${SSH[@]}" "cat ~/b/$ID/bld-core/appliance-core" > "$OUT/appliance-core.part" && chmod 755 "$OUT/appliance-core.part" \
    && mv -f "$OUT/appliance-core.part" "$OUT/appliance-core"
fi
"${SSH[@]}" "rm -f ~/b/$ID/out/gale-terminal.raw.zst"

{
  echo "commit: $COMMIT"
  echo "core: $CORE_COMMIT"
  if [ -n "$SDRPLAY_RUN" ]; then
    echo "private: yes. $SDRPLAY_NOTE"
    echo "sdrplay: $(basename "$SDRPLAY_RUN") sha256 $SDRPLAY_SHA"
  else
    echo "private: no"
    echo "sdrplay: none"
  fi
  echo "build: $ID"
  echo "built_unix: $(date +%s)"
  echo "build_secs: $(( $(date +%s) - T0 ))"
  echo "mkosi: $("${SSH[@]}" 'mkosi --version 2>/dev/null | head -1')"
  echo "radio_usb: ${RADIO_USB:-none}"
  echo "op_usb: ${OP_USB:-none}"
  echo "version: $IMAGE_VERSION"
  echo "ssh_key: $SSH_KEY_FP"
  echo "fault: ${FAULT:-none}"
  echo "apparent_bytes: $(stat -c %s "$OUT/gale-terminal.raw")"
  echo "allocated_bytes: $(( $(stat -c %b "$OUT/gale-terminal.raw") * $(stat -c %B "$OUT/gale-terminal.raw") ))"
  echo "partitions:"
  sfdisk -J "$OUT/gale-terminal.raw" | python3 -I -c '
import json, sys
t = json.load(sys.stdin)["partitiontable"]
for p in t["partitions"]:
    print("  %-14s %8.1f MiB  type %s" % (p.get("name", "?"), p["size"] * t.get("sectorsize", 512) / 2**20, p["type"]))'
} > "$OUT/BUILD.txt"
cat "$OUT/BUILD.txt" >&2
say "done in $(( $(date +%s) - T0 )) s: $OUT/gale-terminal.raw"
