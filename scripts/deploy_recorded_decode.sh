#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Put the recorded-decode worker on munin and let it reach the stations' stores (issue #115,
# docs/recorded-decode-worker.md). Run it on saga from the greybeard-ale checkout.
#
#   scripts/deploy_recorded_decode.sh [--host HOST] [--bin-from STATION] [--store NAME:RADIODIR]...
#   scripts/deploy_recorded_decode.sh --mounts [--host HOST] [--store NAME:RADIODIR]...
#   scripts/deploy_recorded_decode.sh --export STATION [--host HOST]
#   scripts/deploy_recorded_decode.sh --status [--host HOST]
#
# deploy    copies the worker's code (tools/recorded_decode.py and every tools/*.py module it imports, resolved here),
#           the decoder's binaries from --bin-from's own rx-sched bin dir (the build gale-rx decodes with there: one
#           decoder, so a result does not depend on where it ran), the user units, run.sh and stores.list to
#           ~/recorded-decode on the host, and enables a timer for each store. --store NAME:RADIODIR is one terminal's folder and its radio's recordings folder.
# --mounts  installs nfs-common on the host and mounts each terminal's folder of its store, NFSv4, soft with a
#           timeout, at /mnt/greybeard-store/NAME (an fstab line with x-systemd.automount). The address is the
#           station's own on the LAN it shares with the host.
# --export  makes STATION export its store to the host alone (NFSv4 over TCP, all_squash to the station user, the
#           way station-setup stage 3 does it), where it does not already.
# --status  prints each store's timer, last run and mount, plus the scratch job count.
# The worker reads the store and writes only result artifacts to the radio's captures folder (tools/recorded_decode.py).
set -euo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
HOST= BIN_FROM= MODE=deploy STATION=
STORES=()
while [ $# -gt 0 ]; do
  case $1 in
    --host) HOST=$2; shift 2 ;;
    --bin-from) BIN_FROM=$2; shift 2 ;;
    --store) STORES+=("$2"); shift 2 ;;
    --mounts) MODE=mounts; shift ;;
    --export) MODE=export; STATION=$2; shift 2 ;;
    --status) MODE=status; shift ;;
    -h|--help) sed -n '3,25p' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
# Defaults belong to the checkout running this script. Explicit options also work in an export.
station_file() { python3 -I "$REPO/tools/station_files.py" resolve "$1"; }
config_path=$(station_file station_private/config.json 2>/dev/null || true)
decoder_dirs='cd ~/bin'  # explicit deployment without a station checkout
if [[ -z $HOST || ( $MODE == deploy && ( -z $BIN_FROM || -n $config_path ) ) ]] ||
   { [[ $MODE == deploy || $MODE == mounts ]] && (( ! ${#STORES[@]} )); }; then
  defaults=$(python3 -I - "$REPO" "$MODE" <<'PYTHON'
import os, shlex, sys
sys.path.insert(0, os.path.join(sys.argv[1], "tools"))
import deploy_station as ds
try:
    config = ds.station_config(sys.argv[1])
    for key in ("worker_host", "bin_from", "store"):
        print(ds.setting(config, key))
    if sys.argv[2] == "deploy":
        # Look for the primary install first, then the alternate station layout.
        print(" 2>/dev/null || ".join("cd ~/" + shlex.quote(ds.setting(config, key))
                                     for key in ("gangleri_bin", "har_bin")))
except ds.MapError as ex:
    sys.exit(str(ex))
PYTHON
  ) || exit 2
  mapfile -t values <<< "$defaults"
  decoder_dirs=${values[3]:-$decoder_dirs}
  HOST=${HOST:-${values[0]}}
  BIN_FROM=${BIN_FROM:-${values[1]}}
  (( ${#STORES[@]} )) || STORES=("${values[2]}")
fi
say() { echo "[deploy_recorded_decode] $*" >&2; }
rsh() { ssh -o BatchMode=yes -o ConnectTimeout=10 "$HOST" "$@"; }
for s in "${STORES[@]}"; do
  [[ $s =~ ^[a-z0-9-]+:[A-Za-z0-9_-]+$ ]] || { echo "--store wants NAME:RADIODIR, got '$s'" >&2; exit 2; }
done

# The station's own address on the LAN it shares with the host (the address the export names for the host).
host_lan_addr() { rsh "ip -4 -o route get 1.1.1.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n1"; }
station_addr() {  # the station's source address toward the host's LAN address
  ssh -o BatchMode=yes "$1" "ip -4 -o route get $2 | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n1"
}

case $MODE in
deploy)
  python3 -I "$REPO/tools/fresh_station.py" saga-main || exit 2   # a commit not on saga main is not deployed (#230)
  worker_files=(run.sh gale-recorded-decode@.service gale-recorded-decode@.timer)
  worker_paths=()
  for file in "${worker_files[@]}"; do
    path=$(station_file "deploy/munin/$file") || exit 2
    worker_paths+=(-C "$(dirname "$path")" "$file")
  done
  mods=$(cd "$REPO/tools" && python3 -I - <<'PY'
import ast, os, sys
have = {f[:-3] for f in os.listdir('.') if f.endswith('.py')}
todo, seen = ['recorded_decode'], set()
while todo:
    m = todo.pop()
    if m in seen:
        continue
    seen.add(m)
    tree = ast.parse(open(m + '.py').read())
    for n in ast.walk(tree):
        names = [a.name.split('.')[0] for a in n.names] if isinstance(n, ast.Import) else \
                [n.module.split('.')[0]] if isinstance(n, ast.ImportFrom) and n.module and n.level == 0 else []
        todo += [x for x in names if x in have and x not in seen]
print(' '.join(sorted(m + '.py' for m in seen)))
PY
)
  say "code: $mods"
  rsh 'umask 077; mkdir -p ~/recorded-decode/code/tools ~/recorded-decode/bin ~/recorded-decode/scratch ~/.config/systemd/user'
  # Scratch lives on the host's local fast disk at /scratch when it has one (munin's NVMe: the decoders' temp writes on
  # its SATA root stall the desktop). ~/recorded-decode/scratch stays the path everything reads, as a link there.
  rsh 'umask 077; if [ -d /scratch ] && [ -w /scratch ] && [ ! -L ~/recorded-decode/scratch ]; then
         mkdir -p /scratch/recorded-decode || exit
         find ~/recorded-decode/scratch -depth -mindepth 1 -type d -empty -delete
         rmdir ~/recorded-decode/scratch || { echo "scratch is not empty: a decode is running; deploy again after it" >&2; exit 1; }
         ln -s /scratch/recorded-decode ~/recorded-decode/scratch
       fi'
  rsh 'if [ -f ~/.config/systemd/user/gale-recorded-decode.timer ]; then
         systemctl --user disable --now gale-recorded-decode.timer || exit
       fi
       if [ -f ~/.config/systemd/user/gale-recorded-decode.service ]; then
         systemctl --user disable --now gale-recorded-decode.service || exit
       fi'
  (cd "$REPO/tools" && tar -cf - $mods) | rsh 'tar -xf - -C ~/recorded-decode/code/tools'
  if [[ -n $config_path ]]; then
    tar -C "${config_path%/station_private/config.json}" -cf - station_private/config.json | rsh 'umask 077; tar -xf - -C ~/recorded-decode/code'
  fi
  # the decoder: the build the station decodes with
  ssh -o BatchMode=yes "$BIN_FROM" "$decoder_dirs; tar -cf - ale-rx appc_rx m110a_rx m110d_rx reencode_check.py" \
    | rsh 'tar -xf - -C ~/recorded-decode/bin'
  rsh 'chmod 700 ~/recorded-decode ~/recorded-decode/scratch'
  tar -cf - "${worker_paths[@]:0:3}" | rsh 'tar -xf - -C ~/recorded-decode'
  tar -cf - "${worker_paths[@]:3}" | rsh 'tar -xf - -C ~/.config/systemd/user'
  printf '%s\n' "${STORES[@]}" | sed 's/:/ /' | rsh 'cat > ~/recorded-decode/stores.list'
  rsh 'systemctl --user daemon-reload || exit
       while read -r name radio rest || [ -n "$name" ]; do
         case "$name" in ""|"#"*) continue ;; esac
         systemctl --user enable --now "gale-recorded-decode@$name.timer" || exit
       done < ~/recorded-decode/stores.list'
  say "done: each timer runs its store two minutes after its last pass"
  ;;
mounts)
  rsh 'dpkg -s nfs-common >/dev/null 2>&1 || sudo -n apt-get install -y --no-install-recommends nfs-common >&2 || { sudo -n apt-get update >&2 && sudo -n apt-get install -y --no-install-recommends nfs-common >&2; }'
  mip=$(host_lan_addr)
  for s in "${STORES[@]}"; do
    name=${s%%:*}
    addr=$(station_addr "$name" "$mip")
    [ -n "$addr" ] || { echo "no LAN address for $name toward $mip" >&2; exit 1; }
    line="$addr:/srv/greybeard-store/greybeard-ale/$name /mnt/greybeard-store/$name nfs4 soft,timeo=100,retrans=2,vers=4.2,noatime,_netdev,nofail,x-systemd.automount,x-systemd.idle-timeout=600,x-systemd.mount-timeout=20 0 0"
    say "$name at $addr"
    rsh "sudo -n mkdir -p /mnt/greybeard-store/$name && { grep -q ' /mnt/greybeard-store/$name ' /etc/fstab || echo '$line' | sudo -n tee -a /etc/fstab >/dev/null; } && sudo -n systemctl daemon-reload && sudo -n systemctl restart \$(systemd-escape -p --suffix=automount /mnt/greybeard-store/$name)"
  done
  ;;
export)
  mip=$(host_lan_addr)
  say "$STATION exports its store to $mip"
  uid=$(ssh -o BatchMode=yes "$STATION" id -u); gid=$(ssh -o BatchMode=yes "$STATION" id -g)
  ssh -o BatchMode=yes "$STATION" "MIP=$mip SUID=$uid SGID=$gid bash -s" <<'REMOTE'
set -euo pipefail
dpkg -s nfs-kernel-server >/dev/null 2>&1 || sudo -n apt-get install -y --no-install-recommends nfs-kernel-server >&2 \
  || { sudo -n apt-get update >&2 && sudo -n apt-get install -y --no-install-recommends nfs-kernel-server >&2; }
sudo -n install -d /etc/exports.d /etc/nfs.conf.d /etc/systemd/system/nfs-server.service.d
printf '%s\n' '# /etc/exports.d/greybeard-store.exports: the store, over the station LAN, to the big brain alone (issue #115).' \
  "/srv/greybeard-store $MIP(rw,sync,no_subtree_check,all_squash,anonuid=$SUID,anongid=$SGID,sec=sys)" \
  | sudo -n tee /etc/exports.d/greybeard-store.exports >/dev/null
printf '%s\n' '[nfsd]' 'vers3=n' 'udp=n' 'tcp=y' '[mountd]' 'manage-gids=n' | sudo -n tee /etc/nfs.conf.d/greybeard-store.conf >/dev/null
printf '%s\n' '[Unit]' 'RequiresMountsFor=/srv/greybeard-store' | sudo -n tee /etc/systemd/system/nfs-server.service.d/greybeard-store.conf >/dev/null
sudo -n systemctl daemon-reload
sudo -n systemctl enable --now nfs-server >/dev/null 2>&1
sudo -n exportfs -ra
if sudo -n ufw status 2>/dev/null | grep -q '^Status: active'; then
  sudo -n ufw status | grep -q "2049.*$MIP" || sudo -n ufw allow from "$MIP" to any port 2049 proto tcp comment 'store NFSv4 to the big brain' >/dev/null
fi
sudo -n exportfs -v | head -3
REMOTE
  ;;
status)
  rsh 'while read -r name radio rest || [ -n "$name" ]; do
         case "$name" in ""|"#"*) continue ;; esac
         echo "$name timer: $(systemctl --user is-active "gale-recorded-decode@$name.timer")"
         systemctl --user show "gale-recorded-decode@$name.service" -p Result -p ExecMainStatus -p InactiveEnterTimestamp
         mountpoint -q "/mnt/greybeard-store/$name" && echo "mount $name yes" || echo "mount $name no"
       done < ~/recorded-decode/stores.list
       echo "scratch job folders: $(find -L ~/recorded-decode/scratch -mindepth 1 -name "decode-*" | wc -l)"'
  ;;
esac
