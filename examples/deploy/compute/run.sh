#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Run one NAME RADIODIR entry from stores.list. Check the mount before writing to it.
set -eu
HOME_DIR=${RECORDED_DECODE_HOME:-$HOME/recorded-decode}
ROOT=${RECORDED_DECODE_MOUNTS:-/mnt/greybeard-store}
store=$1
index=0
while read -r name radio rest || [ -n "$name" ]; do
  case "$name" in ''|'#'*) continue ;; esac
  if [ "$name" = "$store" ]; then
    dir=$ROOT/$name
    if ! mountpoint -q "$dir" || [ ! -d "$dir/$radio" ]; then
      echo "skipped $name: its store is not mounted here"
      exit 0
    fi
    mkdir -p -m 700 "$HOME_DIR/scratch/$name"
    exec python3 -I "$HOME_DIR/code/tools/recorded_decode.py" --recordings "$dir/$radio" \
      --scratch "$HOME_DIR/scratch/$name" --bin-dir "$HOME_DIR/bin" --store-index "$index"
  fi
  index=$((index + 1))
done < "$HOME_DIR/stores.list"
echo "skipped $store: it is no longer in stores.list"
