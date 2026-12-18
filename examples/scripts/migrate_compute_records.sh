#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# One time: copy compute's records of the RSP2 chain onto Alpha's data store, where
# everything stays (Alex, 2026-11-26: compute is only extra compute). Run from saga, which
# reaches compute and Alpha by ssh and uror's share by smbclient, once compute's ale-engine and
# ale-lqa are stopped and disabled and scripts/deploy_alpha.sh has put this branch's tools
# on Alpha.
#
#   scripts/migrate_compute_records.sh [--compute compute.internal] [--alpha alpha]
#        [--store /srv/greybeard-store/greybeard-ale/alpha] [--scratch DIR]
#        [--also-words SRC GLOB] [--smb-cred ~/.smbcredentials]
#        [--skip-words-before YYYY-MM-DD] [--keep-source | --delete-source] [--dry-run]
#
# What it copies, from compute's ~/greybeard-ale/local/: words.jsonl, lqa.sqlite and captures/;
# with --also-words, the word logs matching GLOB in SRC as well (//SERVER/SHARE/DIR through
# smbclient with --smb-cred, or HOST:DIR through ssh), read only: nothing is written there.
#   1. Refuses when compute's ale-engine or ale-lqa is running or enabled, or the store is not
#      mounted on Alpha, or SRC lists no file matching GLOB.
#   2. Lists the files with their sha256 and copies them to a scratch directory here
#      (--scratch, default build/migrate-compute.UTC under the repo; never /tmp), checking every
#      sha256 (an SMB file, which has no sha256 there: its size against the listing, and two
#      copies with the same sha256); copies them on to a staging directory on Alpha's store
#      with a MANIFEST.sha256, and checks every sha256 there.
#   3. On Alpha, tools/merge_records.py checks the manifest, merges the union of the word
#      logs into the store's day files (each line once; --skip-words-before leaves out, and
#      counts, the lines of earlier days), compute's LQA rows into the store's lqa.sqlite, and
#      compute's captures into the store's alpha captures/ (never compute/captures), each once,
#      and checks every line, row and capture is there (counts and sha256). Alpha's ale-lqa
#      is stopped for the merge and started again. A second run adds nothing.
#   4. Removes the staging and scratch directories. compute's files stay (--keep-source, the
#      default); only --delete-source removes compute's copies, the files checked only, once
#      every check passed. SRC's files are never removed.
# --dry-run does steps 1 and 2 as far as the scratch directory, merges into a copy of the
# store's words/ and lqa.sqlite made in the scratch directory, prints that summary, and removes
# the scratch: nothing changes on compute, SRC or Alpha.
# Prints one line per step, a "summary:" line per kind (files, bytes, verified; counts only),
# and a last "migrate: OK" or "migrate: FAILED (...)"; exit 0 on OK.
set -euo pipefail

COMPUTE=compute.internal ALPHA=alpha G=/srv/greybeard-store/greybeard-ale/alpha SCRATCH= DRY=0
DELETE=0 ALSO_SRC= ALSO_GLOB= SMB_CRED=$HOME/.smbcredentials SKIP=
while [ $# -gt 0 ]; do
  case $1 in
    --compute) COMPUTE=$2; shift 2 ;;
    --alpha) ALPHA=$2; shift 2 ;;
    --store) G=$2; shift 2 ;;
    --scratch) SCRATCH=$2; shift 2 ;;
    --also-words) ALSO_SRC=$2; ALSO_GLOB=$3; shift 3 ;;
    --smb-cred) SMB_CRED=$2; shift 2 ;;
    --skip-words-before) SKIP=$2; shift 2 ;;
    --keep-source) DELETE=0; shift ;;
    --delete-source) DELETE=1; shift ;;
    --dry-run) DRY=1; shift ;;
    -h|--help) sed -n '3,40p' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
if [ -n "$ALSO_SRC" ]; then
  [[ $ALSO_GLOB =~ ^[][A-Za-z0-9._*?-]+$ ]] || { echo "--also-words GLOB: letters, digits, . _ - * ? [ ] only" >&2; exit 2; }
  [[ $ALSO_SRC != *[\'\"]* ]] || { echo "--also-words SRC: no quotes" >&2; exit 2; }
fi
if [ -n "$SKIP" ]; then
  [[ $SKIP =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { echo "--skip-words-before takes YYYY-MM-DD" >&2; exit 2; }
fi
REPO=$(cd "$(dirname "$0")/.." && pwd)
say() { echo "[migrate] $*" >&2; }
fail() { say "$*"; echo "migrate: FAILED ($*)"; exit 1; }
M() { ssh -o BatchMode=yes "$COMPUTE" "$@"; }
GG() { ssh -o BatchMode=yes "$ALPHA" "$@"; }
L=greybeard-ale/local
# A file's name for a message: a capture's name carries its channel frequency, so never that.
what() { case $1 in captures/*) echo "a capture file" ;; *) basename "$1" ;; esac; }

# The --also-words source: //SERVER/SHARE/DIR (smbclient) or HOST:DIR (ssh).
SMB_SVC= SMB_DIR= AHOST= ADIR=
case $ALSO_SRC in
  "") ;;
  //*) rest=${ALSO_SRC#//}; srv=${rest%%/*}; rest=${rest#*/}; share=${rest%%/*}
       SMB_SVC=//$srv/$share; SMB_DIR=${rest#"$share"}; SMB_DIR=${SMB_DIR#/}
       [ -n "$srv" ] && [ -n "$share" ] && [ "$share" != "$srv" ] || { echo "--also-words: //SERVER/SHARE[/DIR]" >&2; exit 2; } ;;
  *:*) AHOST=${ALSO_SRC%%:*}; ADIR=${ALSO_SRC#*:} ;;
  *) echo "--also-words SRC: //SERVER/SHARE/DIR or HOST:DIR" >&2; exit 2 ;;
esac
SMB() { smbclient "$SMB_SVC" -A "$SMB_CRED" -c "$1"; }

# 1. Preconditions: compute's engine and LQA follower stopped and disabled (the engine is not
# overflow-only yet: stopped is what keeps words.jsonl and lqa.sqlite from changing).
for u in ale-engine ale-lqa; do
  st=$(M "systemctl --user is-active $u.service 2>/dev/null" || true)
  case $st in active|activating|reloading|deactivating)
    fail "$u runs on $COMPUTE ($st): stop and disable it first" ;; esac
  en=$(M "systemctl --user is-enabled $u.service 2>/dev/null" || true)
  if [ "$en" = enabled ]; then fail "$u is enabled on $COMPUTE: disable it first (it would start again)"; fi
done
STORE_ROOT=${G%/greybeard-ale/*}
GG "mountpoint -q '$STORE_ROOT'" || fail "$STORE_ROOT is not mounted on $ALPHA"

# 2. What is there, with sha256 (paths relative to ~/greybeard-ale/local, and also-words/NAME).
LIST=$(M "cd ~/$L 2>/dev/null && for f in words.jsonl lqa.sqlite; do [ -f \$f ] && sha256sum \$f; done; \
  [ -d captures ] && find captures -maxdepth 1 -type f ! -name '.*' -exec sha256sum {} + ; true") \
  || fail "cannot list the files on $COMPUTE"
LIST=$(printf '%s\n' "$LIST" | grep . || true)
ALSO=   # "NAME SIZE" (SMB) or "SUM NAME" (ssh) per also-words file
if [ -n "$SMB_SVC" ]; then
  RAW=$(SMB "cd \"$SMB_DIR\"; ls" 2>/dev/null) || fail "cannot list $ALSO_SRC"
  RAW=$(printf '%s\n' "$RAW" | python3 -I -c '
import re, sys
for line in sys.stdin:
    m = re.match(r"^\s{2}(\S+)\s+([A-Z]*)\s+(\d+)\s+\w{3} \w{3}\s+\d+ [\d:]+ \d{4}$", line.rstrip("\n"))
    if m and "D" not in m.group(2):
        print(m.group(1), m.group(3))')
  while read -r n sz; do
    [ -n "$n" ] && [[ $n == $ALSO_GLOB ]] && ALSO+="$n $sz"$'\n'
  done <<< "$RAW"
elif [ -n "$AHOST" ]; then
  ALSO=$(ssh -o BatchMode=yes "$AHOST" "cd '$ADIR' && for f in $ALSO_GLOB; do [ -f \"\$f\" ] && sha256sum \"\$f\"; done; true") \
    || fail "cannot list $ALSO_SRC"
fi
ALSO=$(printf '%s' "$ALSO" | grep . || true)
NA=$(printf '%s\n' "$ALSO" | grep -c . || true)
[ -z "$ALSO_SRC" ] || [ "$NA" -gt 0 ] || fail "no file matching $ALSO_GLOB in $ALSO_SRC"
N=$(printf '%s\n' "$LIST" | grep -c . || true)
NC=$(printf '%s\n' "$LIST" | grep -c '  captures/' || true)
say "$N file(s) on $COMPUTE: $(printf '%s\n' "$LIST" | awk '{print $2}' | grep -v '^captures/' | tr '\n' ' ')+ $NC capture file(s)"
[ -z "$ALSO_SRC" ] || say "$NA word log(s) matching $ALSO_GLOB in $ALSO_SRC"
[ $((N + NA)) -gt 0 ] || { echo "migrate: OK (nothing on $COMPUTE)"; exit 0; }

SCRATCH=${SCRATCH:-$REPO/build/migrate-compute.$(date -u +%Y%m%dT%H%M%SZ)}
mkdir -p "$SCRATCH/captures" "$SCRATCH/also-words" "$SCRATCH/.verify"
while read -r sum f; do
  [ -n "$f" ] || continue
  scp -q -o BatchMode=yes "$COMPUTE:$L/$f" "$SCRATCH/$f" 2>/dev/null \
    || fail "$(what "$f"): cannot copy it from $COMPUTE (gone since it was listed?); nothing removed anywhere"
  [ "$(sha256sum "$SCRATCH/$f" | cut -d' ' -f1)" = "$sum" ] || fail "$(what "$f"): the copy from $COMPUTE does not match"
done <<< "$LIST"
while read -r a b; do
  [ -n "$a" ] || continue
  if [ -n "$SMB_SVC" ]; then
    n=$a sz=$b
    for d in also-words .verify; do
      SMB "cd \"$SMB_DIR\"; get \"$n\" \"$SCRATCH/$d/$n\"" >/dev/null 2>&1 || fail "$n: cannot copy it from $ALSO_SRC"
    done
    [ "$(stat -c %s "$SCRATCH/also-words/$n")" = "$sz" ] || fail "$n: the copy from $ALSO_SRC is not the size listed"
    sum=$(sha256sum "$SCRATCH/also-words/$n" | cut -d' ' -f1)
    [ "$(sha256sum "$SCRATCH/.verify/$n" | cut -d' ' -f1)" = "$sum" ] || fail "$n: two copies from $ALSO_SRC differ"
  else
    sum=$a n=$b
    scp -q -o BatchMode=yes "$AHOST:$ADIR/$n" "$SCRATCH/also-words/$n" 2>/dev/null || fail "$n: cannot copy it from $ALSO_SRC"
    [ "$(sha256sum "$SCRATCH/also-words/$n" | cut -d' ' -f1)" = "$sum" ] || fail "$n: the copy from $ALSO_SRC does not match"
  fi
  LIST+=$'\n'"$sum  also-words/$n"
done <<< "$ALSO"
/bin/rm -rf -- "$SCRATCH/.verify"
LIST=$(printf '%s\n' "$LIST" | grep . || true)
printf '%s\n' "$LIST" > "$SCRATCH/MANIFEST.sha256"
say "copied to $SCRATCH, every sha256 matches"

MERGE_ARGS=(--summary)
[ -z "$SKIP" ] || MERGE_ARGS+=(--skip-words-before "$SKIP")
report() {   # the merge's output: its JSON to the log, its summary lines to stdout
  printf '%s\n' "$1" | grep -v '^summary:' | sed 's/^/[migrate] merge: /' >&2 || true
  printf '%s\n' "$1" | grep '^summary:' || true
}

if [ "$DRY" = 1 ]; then
  # A copy of the store's words/ and lqa.sqlite, read only on Alpha, to merge into here.
  C=$SCRATCH/store-copy
  mkdir -p "$C/lqa"
  GG "cd '$G' && if [ -d words ]; then tar -cf - words; else tar -cf - --files-from /dev/null; fi" | tar -xf - -C "$C" \
    || fail "cannot read the store's words on $ALPHA"
  if GG "[ -f '$G/lqa/lqa.sqlite' ]"; then
    GG "python3 -I -c 'import sqlite3, sys
c = sqlite3.connect(\"file:\" + sys.argv[1] + \"?mode=ro\", uri=True)
for l in c.iterdump():
    print(l)' '$G/lqa/lqa.sqlite'" \
      | python3 -I -c 'import sqlite3, sys; sqlite3.connect(sys.argv[1]).executescript(sys.stdin.read())' "$C/lqa/lqa.sqlite" \
      || fail "cannot read the store's lqa.sqlite on $ALPHA"
  fi
  # Capture names already on the store (counted, not shown): those go in as .dupN, or are
  # repeats when the same; compute's captures go to alpha captures/ only.
  THERE=$(GG "ls -A '$G/captures' 2>/dev/null; true")
  CLASH=0
  while read -r _ f; do
    case $f in captures/*) grep -qxF -- "${f#captures/}" <<< "$THERE" && CLASH=$((CLASH + 1)) ;; esac
  done <<< "$LIST"
  say "dry run: $CLASH of compute's capture file name(s) already on the store"
  set +e
  OUT=$(python3 -I "$REPO/tools/merge_records.py" --staging "$SCRATCH" --store "$C" --lock "$SCRATCH/.words.lock" "${MERGE_ARGS[@]}")
  RC=$?
  set -e
  report "$OUT"
  /bin/rm -rf -- "$SCRATCH"
  [ "$RC" = 0 ] || fail "dry run: the merge into the copy did not check out"
  echo "migrate: OK (dry run: merged into a copy of the store here; nothing changed on $COMPUTE${ALSO_SRC:+, $ALSO_SRC} or $ALPHA)"
  exit 0
fi

STAGE=$G/migrate-compute.$(date -u +%Y%m%dT%H%M%SZ)
GG "mkdir -p '$STAGE/captures' '$STAGE/also-words'" || fail "cannot make the staging directory on $ALPHA"
while read -r sum f; do
  [ -n "$f" ] || continue
  scp -q -o BatchMode=yes "$SCRATCH/$f" "$ALPHA:$STAGE/$f" 2>/dev/null \
    || fail "$(what "$f"): cannot copy it to $ALPHA; nothing removed anywhere"
done <<< "$LIST"
printf '%s\n' "$LIST" | GG "cat > '$STAGE/MANIFEST.sha256'" || fail "cannot write the manifest on $ALPHA"
BAD=$(GG "cd '$STAGE' && sha256sum -c --quiet MANIFEST.sha256 >/dev/null 2>&1 || echo bad" || echo bad)
[ -z "$BAD" ] || fail "the copy on $ALPHA does not match its sha256; staging is $ALPHA:$STAGE"
say "staged on $ALPHA:$STAGE, every sha256 matches"

# 3. The merge, with Alpha's LQA follower stopped.
WAS=$(GG "systemctl --user is-active ale-lqa.service 2>/dev/null" || true)
[ "$WAS" = active ] && GG "systemctl --user stop ale-lqa.service"
set +e
OUT=$(GG "cd ~/greybeard-ale && python3 -I tools/merge_records.py --staging '$STAGE' --store '$G' $(printf '%q ' "${MERGE_ARGS[@]}")")
RC=$?
set -e
[ "$WAS" = active ] && GG "systemctl --user start ale-lqa.service"
report "$OUT"
[ "$RC" = 0 ] || fail "the merge on $ALPHA did not check out; compute's copies are kept, staging is $ALPHA:$STAGE"

# 4. compute's copies only with --delete-source (the files checked only); then staging and scratch.
if [ "$DELETE" = 1 ] && [ "$N" -gt 0 ]; then
  FILES=$(printf '%s\n' "$LIST" | awk 'NF == 2 && $2 !~ /^also-words\// {print $2}')
  M "cd ~/$L && /bin/rm -f -- $(printf '%q ' $FILES)" || fail "removing compute's copies failed"
  LEFT=$(M "cd ~/$L && for f in $(printf '%q ' $FILES); do [ -e \"\$f\" ] && echo x; done; true")
  [ -z "$LEFT" ] || fail "not all removed on $COMPUTE"
  say "removed compute's copies ($N file(s))"
else
  say "compute's copies kept ($N file(s)); nothing removed on $COMPUTE${ALSO_SRC:+ or $ALSO_SRC}"
fi
GG "/bin/rm -rf -- '$STAGE'"
/bin/rm -rf -- "$SCRATCH"
say "removed the staging and the scratch"
echo "migrate: OK ($N file(s) from $COMPUTE, $NA from ${ALSO_SRC:-no other source})"
