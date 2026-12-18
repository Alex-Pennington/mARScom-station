#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# install_rx_root_alpha.sh: the root steps gale-rx needs on Alpha, each by sudo, in order.
# Run as operatora from the greybeard-ale checkout on Alpha, AFTER
# "scripts/install_rx_sched.sh --profile alpha", which stages the system unit.
# docs/rx-scheduler.md section 5a.
#
#   scripts/install_rx_root_alpha.sh [--dry-run] [--restart-wireplumber] [--service-table FILE]...
#                                       [--no-restart]
#   scripts/install_rx_root_alpha.sh --tables-only [--dry-run] [--service-table FILE]... [--no-restart]
#
#   1. python3-serial (pyserial), for gale-rx's CAT port, when python3 cannot import serial;
#   2. the group scu17-audio (groupadd --system), when it is missing. Nobody is added to it: the
#      units of gale-rx and gale-key take it with SupplementaryGroups=;
#   3. tools/udev/71-greybeard-scu17-audio.rules into /etc/udev/rules.d/ (the SCU-17's CODEC:
#      root:scu17-audio 0660, out of uaccess, so no seat user gets it);
#   4. the staged unit, ~/.local/share/greybeard-ale/rx-sched/gale-rx.service, into
#      /etc/systemd/system/gale-rx.service (a system unit with User=operatora, because a user unit
#      cannot take SupplementaryGroups=);
#   5. udevadm control --reload, and systemctl daemon-reload when step 4 ran; then gale-rx.service
#      enabled (systemctl enable, not --now), unless it is enabled already;
#   6. tools/wireplumber/51-greybeard-scu17-off.lua (the CODEC disabled for every session, the
#      internal card the default sink) into /etc/wireplumber/main.lua.d/ for every
#      user, and into the kiosk user's (gale-kiosk) own ~/.config/wireplumber/main.lua.d/;
#   7. the CODEC's /dev/snd nodes as they are now (card id CODEC, checked to be USB 08bb:29b3):
#      the seat's ACL removed and root:scu17-audio 0660 set, as the 71- rule will at the next
#      plug-in. A process holding a node open keeps it until it closes it: hence step 8.
#   8. only with --restart-wireplumber: WirePlumber restarted for the kiosk user and for this user,
#      so each reads step 6's rule and lets go of the CODEC. The kiosk's sound moves to the
#      internal card. Without it, step 6 takes effect at each session's next WirePlumber start.
#   9. the tables (docs/services.md, "Where the tables live"; docs/station-controller.md, "The
#      radio table"), root's and writable by no one else, in a root:root 0755 directory:
#        /etc/greybeard-ale/services/<service>.json   every public table, from plans/services/
#        (root:root 0644); and each restricted table, from --service-table FILE only: the
#        station build's own file, named <service>.json, outside this checkout (its local/ is
#        the station's and is allowed) and tracked by no git repository, wherever it is. A
#        restricted table never comes from a repo, and no
#        table is made up here: with no --service-table the station has the public tables alone.
#        /etc/greybeard-ale/radios.json               from plans/radios.json (root:root 0644).
#        /etc/greybeard-ale/radios/<radio>.json       each radio's data file, from plans/radios/
#        (root:root 0644, in a root:root 0755 directory), read by gale_rx.load_radio_table with
#        the table (docs/station-controller.md, "Radio drivers").
#        /etc/greybeard-ale/channels/<service>.json   only with --channel-tables: the channel
#        table of record, each public file from plans/channels/ (root:root 0644, in a root:root
#        0755 directory; tools/channels.py; docs/station-controller.md, "The channel table").
#        The directory's presence switches the table of record on for gale-rx and the scanner,
#        so without --channel-tables nothing is written there: the files are checked by their
#        loader and the run says the table is off. A channel file already installed that the
#        repo does not ship (a restricted service's) is checked with them, left in place, and
#        kept root's, 0640, for the station user's group.
#      A restricted table is not for every local user: it is root's, 0640, and its group is the
#      station user's own group. gale-rx, gale-key and the core run as the station user, so
#      each reads it; the kiosk user does not. Before anything is written, each of those three
#      units that is installed is read (User=, Group=, SupplementaryGroups=), and a restricted
#      table is refused when one of them would not have that group. A restricted table an
#      earlier install left 0644 is given this owner and mode, though it is not given again.
#      Before anything is written (before step 1) each table is checked by its own loader
#      (tools/services.py; gale_rx.load_radio_table) on a private copy. That copy holds the
#      tables this run writes and the installed tables it leaves in place (one already there
#      that is not given again), because every reader loads the whole directory. A table a
#      loader refuses stops the install with the loader's reason: nothing is written and nothing
#      restarted. No value of a table is printed, only names and reasons. A table it replaces
#      is kept first in /var/backups/greybeard-ale/tables-<UTC>-<pid>/, root's alone (0600, in
#      directories 0700, /var/backups/greybeard-ale itself included). After writing, what is
#      installed is compared with the checked copy (the same tables, bytes, owner and mode).
#      When that differs, or a write fails, the tables are put back as they were from that
#      backup, a table this run added is removed, nothing is restarted and the run fails.
#  10. the programs that read the tables, which read them at start only: gale-rx.service,
#      gale-key.service and appliance-core.service, each only when it is running now. A unit
#      that is not running is never started. A restart drops gale-key's standing grants and
#      ends a recording or a send under way (docs/gale-tx.md).
#      One at a time, by systemctl try-restart, in that order: gale-key asks systemd for the
#      controller's control group once, when it starts, so gale-rx is restarted first and must
#      be active (within 30 s) before gale-key's restart is asked; then the core. After a
#      failure the units not yet reached are left running as they are. At the end each is
#      checked again, and gale-key is asked (gale-key --status) whether it found the
#      controller's control group. The run fails, naming it, when a restart fails, a unit is
#      not active, or gale-key says controller_cgroup: unresolved with gale-rx running.
#      Before any restart, with gale-rx and gale-key both running, a gale-key whose --status has
#      no controller_cgroup (installed before it) is refused, exit 2, naming the fix: install
#      gale-key from this checkout first (scripts/install_gale_key.sh), then run this again.
#      A table that was written is not in force until this step has succeeded. So step 9 leaves
#      a stamp, /var/lib/greybeard-ale/tables-restart-pending, before its first write, and only
#      a step 10 that succeeded removes it. While the stamp is there every run does this step,
#      though it finds each table current. --no-restart skips the step and says RESTART PENDING.
# --tables-only runs steps 9 and 10 alone, for a table that changed.
# It enables gale-rx.service (step 5: it starts at the next boot, gale-key's unit after it; gale-key's own
# installer enables gale-key) and starts nothing. It restarts nothing but WirePlumber with
# --restart-wireplumber and, in step 10, the running programs that read the tables,
# never adds anyone to a group, and never runs "udevadm trigger": with the
# radio connected a trigger re-runs the add events of the SCU-17's serial ports.
# The serial ports' rule (tools/udev/99-greybeard-scu17-ports.rules: /dev/scu17-cat and
# /dev/scu17-ptt root:gale-ptt 0660) is gale-key's, installed with it, not here.
# --dry-run prints each step and runs none (the tables are still checked, on the private copy).
# Each step prints one line.
#
# Test option, with --tables-only: --root DIR prefixes every path with DIR and has the loaders take
# this user as the tables' owner. Every command is the one a host is given, sudo and root's
# ownership included: GALE_RX_FAKE_BIN must be a directory with stand-ins that sudo, systemctl,
# gale-key and sleep resolve into, or it refuses. GALE_RX_TEST_WAIT_S is step 10's wait there.
set -euo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
RULE=71-greybeard-scu17-audio.rules
GROUP=scu17-audio
STAGED=${GALE_RX_STAGED_UNIT:-$HOME/.local/share/greybeard-ale/rx-sched/gale-rx.service}
UNIT=/etc/systemd/system/gale-rx.service
WP=51-greybeard-scu17-off.lua
WP_SYS=/etc/wireplumber/main.lua.d
KIOSK=gale-kiosk
CARD=CODEC CODEC_USB=08bb:29b3
SERVICES=/etc/greybeard-ale/services
RADIOS=/etc/greybeard-ale/radios.json
RADIO_FILES=/etc/greybeard-ale/radios
CHANNELS=/etc/greybeard-ale/channels
TABLE_BACKUPS=/var/backups/greybeard-ale
# The restart step 10 owes: there from before this run's first write until a restart that succeeded.
PENDING=/var/lib/greybeard-ale/tables-restart-pending
# The programs that read the tables, each at its start only: the controller, gale-key, the core.
# In the order they are restarted: gale-key asks systemd for the controller's control group once,
# when it starts, so the controller is up first (docs/gale-tx.md, "Orders come from the controller").
CONTROLLER=gale-rx.service KEYER=gale-key.service
TABLE_READERS=("$CONTROLLER" "$KEYER" appliance-core.service)
RESTART_WAIT_S=30  # how long a restarted unit has to be active, and gale-key to answer
DRY= RESTART_WP= TABLES_ONLY= NO_RESTART= ROOT= CHANNEL_TABLES=
RESTRICTED=()
usage() {
  echo "usage: $0 [--dry-run] [--restart-wireplumber] [--tables-only] [--service-table FILE]... [--channel-tables] [--no-restart]" >&2
  exit 2
}
while [ $# -gt 0 ]; do
  case $1 in
    --dry-run) DRY=1; shift ;;
    --restart-wireplumber) RESTART_WP=1; shift ;;
    --tables-only) TABLES_ONLY=1; shift ;;
    --no-restart) NO_RESTART=1; shift ;;
    --channel-tables) CHANNEL_TABLES=1; shift ;;
    --service-table) [ $# -ge 2 ] && [ -n "$2" ] || usage; RESTRICTED+=("$2"); shift 2 ;;
    --root) [ $# -ge 2 ] && [ -n "$2" ] || usage; ROOT=$2; shift 2 ;;
    *) usage ;;
  esac
done
say() { echo "install_rx_root_alpha: $*" >&2; }
die() { say "$*"; exit 2; }
# Run as the station user: each step takes sudo itself, and the paths ($HOME) are that user's.
if [ "$(id -u)" = 0 ] || [ -n "${SUDO_USER:-}" ]; then
  say "run as the station user, not as root or under sudo: each step uses sudo itself"; exit 2
fi
step() {  # DESCRIPTION CMD...
  local what=$1; shift
  if [ -n "$DRY" ]; then say "would run ($what): $*"; return 0; fi
  say "$what: $*"
  "$@"
}

# ---- the tables (steps 9 and 10) -------------------------------------------------------------------
# By sudo, root's, and the loaders want root as the owner. A test root changes the paths and the
# owner the checks expect (no test can chown), and nothing else: the commands are the host's.
SUDO=sudo OWN='-o root -g root' TABLE_UID=0 STAT_FMT='%U:%G %a'
# A restricted table's readers: the station user's own group. gale-rx, gale-key and the core run
# as the station user (User= in each unit), so each reads it, as do that user's own tools; no
# other local user does. The unit files are checked for it before anything is written.
TABLE_GROUP=$(id -gn)
if [ -n "$ROOT" ]; then
  [ -n "$TABLES_ONLY" ] || die "--root is a test option of --tables-only"
  [ -d "$ROOT" ] || die "--root $ROOT is not a directory"
  ROOT=$(cd "$ROOT" && pwd)
  [ "$ROOT" != / ] || die "--root / is not a test root"
  [ -n "${GALE_RX_FAKE_BIN:-}" ] && [ -d "$GALE_RX_FAKE_BIN" ] \
    || die "--root needs GALE_RX_FAKE_BIN, a directory with stand-ins for sudo, systemctl, gale-key and sleep"
  PATH=$GALE_RX_FAKE_BIN:$PATH
  for c in sudo systemctl gale-key sleep; do
    [ "$(command -v "$c")" = "$GALE_RX_FAKE_BIN/$c" ] || die "$c does not resolve into GALE_RX_FAKE_BIN; refused"
  done
  TABLE_UID=$(id -u) STAT_FMT='%a'
  [[ ! ${GALE_RX_TEST_WAIT_S:-} =~ ^[0-9]+$ ]] || RESTART_WAIT_S=$GALE_RX_TEST_WAIT_S
fi
# A restricted table is the station build's own file. It is never a file of this checkout (the
# station's local/ apart, which no repo holds), never a file any git repository tracks (another
# clone or worktree is the repo too), and never stands in for a public table.
REPO_REAL=$(readlink -f -- "$REPO")
SEEN=
for f in ${RESTRICTED[@]+"${RESTRICTED[@]}"}; do
  [ -f "$f" ] && [ -r "$f" ] || die "--service-table $f: not a file this user can read"
  real=$(readlink -f -- "$f")
  case $real in
    "$REPO_REAL"/local/*) ;;
    "$REPO_REAL"/*) die "--service-table $f is inside this checkout: a restricted table is the station's own file, never the repo's" ;;
  esac
  # git's own answer, from the file's directory. No git here, or no repository there: not tracked.
  ! git -C "$(dirname -- "$real")" ls-files --error-unmatch -- "$(basename -- "$real")" >/dev/null 2>&1 \
    || die "--service-table $f is tracked by a git repository: a restricted table is the station's own file, never a repo's"
  name=$(basename -- "$f")
  [[ $name =~ ^[a-z][a-z0-9-]{0,15}\.json$ ]] \
    || die "--service-table $f: the file is named <service>.json (a letter, then a-z, 0-9 or -, at most 16)"
  [ ! -e "$REPO/plans/services/$name" ] \
    || die "--service-table $f: $name is a public table of this repo, installed from plans/services"
  case " $SEEN " in *" $name "*) die "--service-table: $name is given twice" ;; esac
  SEEN+=" $name"
done
STAMP=$(date -u +%Y%m%dT%H%M%SZ)-$$
BACKUP=$TABLE_BACKUPS/tables-$STAMP
STAGE= CHANGED= PENDING_WAS=
PUT_OLD=() PUT_NEW=()  # what this run wrote: over a table (its old copy is in BACKUP), and new

is_restricted() {  # DEST: a service table, or a channel file, that is not one of this repo's public ones
  { [[ $1 == "$SERVICES"/* ]] && [ ! -e "$REPO/plans/services/$(basename "$1")" ]; } \
    || { [[ $1 == "$CHANNELS"/* ]] && [ ! -e "$REPO/plans/channels/$(basename "$1")" ]; }
}
table_own() {  # DEST: install's owner, group and mode for it
  if is_restricted "$1"; then echo "-o root -g $TABLE_GROUP -m 640"; else echo "$OWN -m 644"; fi
}
table_is() {  # DEST WANT(install's options): the installed file has that owner, group and mode
  local o g m
  read -r _ o _ g _ m <<<"$2"
  if [ "$STAT_FMT" = %a ]; then [ "$(stat -c %a -- "$ROOT$1")" = "$m" ]
  else [ "$(stat -c '%U:%G %a' -- "$ROOT$1")" = "$o:$g $m" ]; fi
}

units_can_read() {  # every installed unit that reads the tables runs with TABLE_GROUP
  local u f user group sup prim eff
  for u in "${TABLE_READERS[@]}"; do
    f=$ROOT/etc/systemd/system/$u
    [ -f "$f" ] || continue
    user=$(sed -n 's/^User=[[:space:]]*//p' "$f" | tail -1)
    [ -n "$user" ] && [ "$user" != root ] || continue  # root reads it whatever its group
    group=$(sed -n 's/^Group=[[:space:]]*//p' "$f" | tail -1)
    sup=$(sed -n 's/^SupplementaryGroups=//p' "$f" | tr '\n' ' ')
    prim=$(id -gn "$user" 2>/dev/null || true)
    # The unit's groups: Group= (else the user's own), SupplementaryGroups=, and the groups the
    # user is a member of.
    eff=" ${group:-$prim} $sup $(id -Gn "$user" 2>/dev/null | tr ' ' '\n' | grep -vxF -- "$prim" | tr '\n' ' ') "
    case $eff in
      *" $TABLE_GROUP "*) ;;
      *) say "   $u runs as $user, not in the group $TABLE_GROUP: it could not read a restricted table (root:$TABLE_GROUP 0640)"
         return 1 ;;
    esac
  done
}

tables_check() {  # SERVICES_DIR RADIO_TABLE OWNER_UID: each loader's own verdict, a line per table
  local out line rc=0
  out=$(python3 -I -c 'import sys
sys.path.insert(0, sys.argv[1])
import services
sys.exit(services.main(["check", sys.argv[2]], owner_uid=int(sys.argv[3])))' "$REPO/tools" "$1" "$3" 2>&1) || rc=1
  while IFS= read -r line; do [ -z "$line" ] || say "   $line"; done <<<"$out"
  if [ -d "$STAGE/channels" ]; then
    out=$(python3 -I -c 'import sys
sys.path.insert(0, sys.argv[1])
import channels
sys.exit(channels.main(["check", sys.argv[2]], owner_uid=int(sys.argv[3])))' "$REPO/tools" "$STAGE/channels" "$3" 2>&1) \
      || rc=1
    while IFS= read -r line; do [ -z "$line" ] || say "   channel table: $line"; done <<<"$out"
  fi
  out=$(python3 -I -c 'import sys
sys.path.insert(0, sys.argv[1])
import gale_rx
try:
    radios = gale_rx.load_radio_table(sys.argv[2], int(sys.argv[3]))
except gale_rx.Refused as e:
    print("refused radios.json: %s" % e)
    sys.exit(1)
print("ok radios.json (%d radios)" % len(radios))' "$REPO/tools" "$2" "$3" 2>&1) || rc=1
  while IFS= read -r line; do [ -z "$line" ] || say "   $line"; done <<<"$out"
  return $rc
}

tables_unstage() {
  [ -n "$STAGE" ] || return 0
  rm -f "$STAGE"/services/*.json "$STAGE/radios.json" "$STAGE"/radios/*.json "$STAGE"/channels/*.json
  rmdir "$STAGE/services" "$STAGE/radios" "$STAGE/channels" "$STAGE" 2>/dev/null || true
}

# An installed table is read by sudo when this user cannot read it. A dry run runs no sudo.
table_same() {  # CHECKED INSTALLED: the same bytes
  if [ -r "$2" ] || [ -n "$DRY" ]; then cmp -s -- "$1" "$2"; else $SUDO cmp -s -- "$1" "$2"; fi
}
table_copy() {  # INSTALLED PRIVATE_COPY
  if [ -r "$1" ]; then cat -- "$1" > "$2"
  elif [ -n "$DRY" ]; then return 1
  else $SUDO cat -- "$1" > "$2"; fi
}

tables_stage_installed() {  # [DIR SUB]: the installed tables this run does not replace, into the private copy
  local f name why dir=${1:-$SERVICES} sub=${2:-services}
  for f in "$ROOT$dir"/*.json; do
    name=$(basename -- "$f")
    { [ -e "$f" ] || [ -L "$f" ]; } && [[ $name != .* ]] && [ ! -e "$STAGE/$sub/$name" ] || continue
    # As installed: a copy has this user as its owner and a mode of its own, so what the loader
    # refuses about the file itself is checked here, in the loader's words.
    why=
    if [ -L "$f" ]; then why="a symbolic link, not a regular file"
    elif [ ! -f "$f" ]; then why="not a regular file"
    elif [ "$(stat -c %u -- "$f")" != "$TABLE_UID" ]; then why="not owned by root"
    elif (( 0$(stat -c %a -- "$f") & 022 )); then why="writable by group or others"
    fi
    [ -z "$why" ] || { say "   refused $name: $why"; return 1; }
    if ! table_copy "$f" "$STAGE/$sub/$name"; then
      rm -f "$STAGE/$sub/$name"
      [ -n "$DRY" ] || { say "   refused $name: cannot be read"; return 1; }
      say "   $dir/$name cannot be read by this user: a dry run does not check it"
      continue
    fi
    chmod 644 "$STAGE/$sub/$name"
  done
}

tables_stage() {  # a private copy of every table, checked by the loaders: nothing on the host changes
  local f
  local radios
  radios=$(python3 -I "$REPO/tools/station_files.py" resolve plans/radios.json) || exit 1
  [ -d "$REPO/plans/services" ] && [ -f "$radios" ] && [ -d "$REPO/plans/radios" ] \
    || { say "no plans/services, plans/radios.json or plans/radios in $REPO"; exit 1; }
  # 0700, this user's: a restricted table's values stay private, and the loader takes the directory.
  STAGE=$(mktemp -d "${TMPDIR:-/tmp}/gale-tables.XXXXXX")
  trap tables_unstage EXIT
  mkdir -m 700 "$STAGE/services"
  for f in "$REPO"/plans/services/*.json ${RESTRICTED[@]+"${RESTRICTED[@]}"}; do
    [ -f "$f" ] || continue
    install -m 644 "$f" "$STAGE/services/$(basename -- "$f")"
  done
  install -m 644 "$radios" "$STAGE/radios.json"
  # The radios' data files beside the table, where the table's loader reads them.
  mkdir -m 700 "$STAGE/radios"
  for f in "$REPO"/plans/radios/*.json; do
    [ -f "$f" ] || continue
    install -m 644 "$f" "$STAGE/radios/$(basename -- "$f")"
  done
  # The channel table of record: always checked; written only with --channel-tables (its
  # directory's presence switches it on), and then with the channel files installed and left in place.
  mkdir -m 700 "$STAGE/channels"
  for f in "$REPO"/plans/channels/*.json; do
    [ -f "$f" ] || continue
    install -m 644 "$f" "$STAGE/channels/$(basename -- "$f")"
  done
  # Every reader loads the whole directory: the tables this run writes, and the installed ones it
  # leaves in place. The loaders judge them together, before the first write.
  say "the tables, with those installed and left in place, checked by their loaders before anything is written:"
  tables_stage_installed \
    || die "an installed table is refused (above): nothing written, nothing restarted. Give it again with --service-table, or have it removed"
  if [ -n "$CHANNEL_TABLES" ]; then
    tables_stage_installed "$CHANNELS" channels \
      || die "an installed channel file is refused (above): nothing written, nothing restarted. Have it removed"
  else
    say "   the channel table of record is off: $CHANNELS is not written without --channel-tables (its files are checked)"
  fi
  tables_check "$STAGE/services" "$STAGE/radios.json" "$(id -u)" \
    || die "a table is refused (above): nothing written, nothing restarted"
  for f in "$STAGE"/services/*.json; do
    is_restricted "$SERVICES/$(basename "$f")" || continue
    units_can_read || die "a restricted table would be installed that a unit could not read (above): nothing written, nothing restarted. That unit's User= must be the station user $(id -un)"
    break
  done
}

table_put() {  # CHECKED DEST: keep the DEST it replaces in the backup, then install the checked copy as root's
  local want
  want=$(table_own "$2")
  if table_same "$1" "$ROOT$2" && table_is "$2" "$want"; then
    say "9. $2 already current"
    return 0
  fi
  if [ -z "$CHANGED" ] && [ -z "$PENDING_WAS" ]; then
    step "9. the restart this write will owe, noted" $SUDO install -D $OWN -m 644 /dev/null "$ROOT$PENDING" || return 1
  fi
  CHANGED=1
  if [ -e "$ROOT$2" ] || [ -L "$ROOT$2" ]; then
    # Root's alone: a copy of a restricted table is as private as the table. 0700 on the
    # directory above closes the copies an earlier install kept readable by all.
    [ ${#PUT_OLD[@]} != 0 ] || step "9. the backup's directories, root's alone" $SUDO install -d $OWN -m 700 \
      "$ROOT$TABLE_BACKUPS" "$ROOT$BACKUP" "$ROOT$BACKUP/services" "$ROOT$BACKUP/radios" "$ROOT$BACKUP/channels" \
      || return 1
    step "9. the table it replaces, kept" $SUDO install $OWN -m 600 "$ROOT$2" \
      "$ROOT$BACKUP${2#/etc/greybeard-ale}" || return 1
    PUT_OLD+=("$2")
  else
    PUT_NEW+=("$2")
  fi
  if is_restricted "$2"; then
    step "9. $(basename "$2"), root's, for the group $TABLE_GROUP to read and no one else" $SUDO install $want "$1" "$ROOT$2" || return 1
  else
    step "9. $(basename "$2"), root's" $SUDO install $want "$1" "$ROOT$2" || return 1
  fi
}

tables_put_all() {
  local f
  [ ! -e "$ROOT$PENDING" ] || PENDING_WAS=1
  step "9. the service tables' directory, root's" $SUDO install -d $OWN -m 755 "$ROOT$SERVICES" || return 1
  # Every table of the checked copy, those left in place too: one an earlier install left
  # readable by all is given its owner and mode here.
  for f in "$STAGE"/services/*.json; do
    table_put "$f" "$SERVICES/$(basename "$f")" || return 1
  done
  table_put "$STAGE/radios.json" "$RADIOS" || return 1
  step "9. the radios' data files' directory, root's" $SUDO install -d $OWN -m 755 "$ROOT$RADIO_FILES" || return 1
  for f in "$STAGE"/radios/*.json; do
    [ -e "$f" ] || continue
    table_put "$f" "$RADIO_FILES/$(basename "$f")" || return 1
  done
  [ -n "$CHANNEL_TABLES" ] || return 0
  step "9. the channel table's directory, root's" $SUDO install -d $OWN -m 755 "$ROOT$CHANNELS" || return 1
  # Every channel file of the checked copy, one left in place too (a restricted one keeps root's
  # 0640 for the station user's group: table_own).
  for f in "$STAGE"/channels/*.json; do
    [ -e "$f" ] || continue
    table_put "$f" "$CHANNELS/$(basename "$f")" || return 1
  done
}

tables_verify() {  # what is installed is the checked copy: the same tables, bytes, owner and mode
  local f d rc=0
  table_is "$SERVICES" "$OWN -m 755" || { say "   $SERVICES is not root's, 0755"; rc=1; }
  table_is "$RADIO_FILES" "$OWN -m 755" || { say "   $RADIO_FILES is not root's, 0755"; rc=1; }
  local staged=("$STAGE"/services/*.json "$STAGE/radios.json" "$STAGE"/radios/*.json)
  [ -z "$CHANNEL_TABLES" ] || staged+=("$STAGE"/channels/*.json)
  for f in "${staged[@]}"; do
    [ -e "$f" ] || continue
    d=$SERVICES/$(basename "$f")
    [ "$f" != "$STAGE/radios.json" ] || d=$RADIOS
    [[ $f != "$STAGE"/radios/* ]] || d=$RADIO_FILES/$(basename "$f")
    [[ $f != "$STAGE"/channels/* ]] || d=$CHANNELS/$(basename "$f")
    if ! table_same "$f" "$ROOT$d"; then
      say "   $(basename "$f") as installed is not the checked copy"; rc=1
    elif ! table_is "$d" "$(table_own "$d")"; then
      say "   $(basename "$f") as installed has not the owner and mode it was given"; rc=1
    fi
  done
  for f in "$ROOT$SERVICES"/*.json; do
    [ -e "$STAGE/services/$(basename "$f")" ] || [[ $(basename "$f") == .* ]] \
      || { say "   $(basename "$f") is in $SERVICES and was not checked"; rc=1; }
  done
  if [ -n "$CHANNEL_TABLES" ]; then
    table_is "$CHANNELS" "$OWN -m 755" || { say "   $CHANNELS is not root's, 0755"; rc=1; }
    for f in "$ROOT$CHANNELS"/*.json; do
      [ -e "$f" ] || continue
      [ -e "$STAGE/channels/$(basename "$f")" ] || [[ $(basename "$f") == .* ]] \
        || { say "   $(basename "$f") is in $CHANNELS and was not checked"; rc=1; }
    done
  fi
  return $rc
}

tables_restore() {  # the tables as they were before this run, from the backup
  local d rc=0
  say "9. the tables are put back as they were before this run:"
  for d in ${PUT_OLD[@]+"${PUT_OLD[@]}"}; do
    step "9. $(basename "$d"), from the backup" $SUDO install $(table_own "$d") \
      "$ROOT$BACKUP${d#/etc/greybeard-ale}" "$ROOT$d" || rc=1
  done
  for d in ${PUT_NEW[@]+"${PUT_NEW[@]}"}; do
    step "9. $(basename "$d"), which was not there" $SUDO rm -f -- "$ROOT$d" || rc=1
  done
  [ $rc = 0 ] || { say "9. THE TABLES COULD NOT BE PUT BACK (above). The copies this run replaced are in $BACKUP. Nothing restarted"; exit 1; }
  # The tables are what the readers hold again: this run owes no restart. One owed from before stays.
  [ -z "$CHANGED" ] || [ -n "$PENDING_WAS" ] || step "9. no restart is owed" $SUDO rm -f -- "$ROOT$PENDING" || true
  CHANGED=
}

tables_write() {
  local why=
  if ! tables_put_all; then
    why="a table could not be written (above)"
  elif [ -n "$DRY" ]; then
    say "9. would compare what is installed with the checked copy, and put the tables back when they differ"
    return 0
  else
    say "9. what is installed, against the checked copy:"
    tables_verify || why="what is installed is not what the loaders checked (above)"
  fi
  [ -n "$why" ] || { say "9. the tables as installed are the checked copy, root's"; return 0; }
  tables_restore
  die "$why: the tables are restored as they were, from $BACKUP. Nothing restarted"
}

OWED=  # set when this run ends with the tables written and a restart still owed

unit_wait_active() {  # UNIT: active within the wait
  local t=0
  until systemctl is-active --quiet "$1" 2>/dev/null; do
    [ "$t" -lt "$RESTART_WAIT_S" ] || return 1
    sleep 1; t=$((t + 1))
  done
}

keyer_cgroup() {  # gale-key's own word on the controller's control group; nothing when it does not answer
  local out t=0
  until out=$(gale-key --status 2>/dev/null) && [ -n "$out" ]; do
    [ "$t" -lt "$RESTART_WAIT_S" ] || return 0
    sleep 1; t=$((t + 1))
  done
  python3 -I -c 'import json, sys
print(json.loads(sys.argv[1].splitlines()[-1]).get("controller_cgroup", ""))' "$out" 2>/dev/null || true
}

keyer_predates_cgroup() {  # true when the running gale-key answers --status without controller_cgroup
  local out
  out=$(gale-key --status 2>/dev/null) && [ -n "$out" ] || return 1
  python3 -I -c 'import json, sys
try:
    st = json.loads(sys.argv[1].splitlines()[-1])
except ValueError:
    sys.exit(1)
sys.exit(0 if isinstance(st, dict) and "controller_cgroup" not in st else 1)' "$out" 2>/dev/null
}

tables_restart() {
  local u p up=() problems=() left=()
  if [ -z "$CHANGED" ] && [ ! -e "$ROOT$PENDING" ]; then
    say "10. the tables are already current and in force: nothing restarted"; return 0
  fi
  [ -n "$CHANGED" ] || say "10. an earlier run wrote tables that were never put into force (its restart failed, or --no-restart)"
  if [ -n "$NO_RESTART" ]; then
    say "10. --no-restart: RESTART PENDING. The tables written are NOT in force: each running program that reads them keeps the tables it started with. The next run without --no-restart restarts them"
    OWED=1
    return 0
  fi
  # A gale-key older than the controller's control group (its --status has no controller_cgroup)
  # cannot pass the check after the restarts: refused before anything is restarted, with the fix.
  if systemctl is-active --quiet "$CONTROLLER" 2>/dev/null && systemctl is-active --quiet "$KEYER" 2>/dev/null \
     && keyer_predates_cgroup; then
    say "10. REFUSED, nothing restarted: the running gale-key is older than this install (gale-key --status has no controller_cgroup), so after the restart it could not say whether it takes the controller's orders"
    say "10. The fix: install gale-key from this checkout first (scripts/install_gale_key.sh, with the settings it was installed with), then run this again. The tables written are NOT in force until then: RESTART PENDING"
    exit 2
  fi
  # One at a time, in order, each active before the next is asked. After a failure the rest are
  # left as they run: gale-key restarted with no controller would refuse every order.
  for u in "${TABLE_READERS[@]}"; do
    if ! systemctl is-active --quiet "$u" 2>/dev/null; then
      say "10. $u is not running: not started (it reads the tables when it starts)"
    elif [ ${#problems[@]} != 0 ]; then
      left+=("$u")
    elif ! step "10. $u, which reads the tables" $SUDO systemctl try-restart "$u"; then
      problems+=("$u: the restart failed")
    elif [ -n "$DRY" ]; then
      :
    elif unit_wait_active "$u"; then
      up+=("$u")
    else
      problems+=("$u is not active, $RESTART_WAIT_S s after its restart")
    fi
  done
  [ -z "$DRY" ] || return 0
  # Each once more, now that all were asked: a unit that started and stopped again shows here.
  for u in ${up[@]+"${up[@]}"}; do
    systemctl is-active --quiet "$u" 2>/dev/null || problems+=("$u is not active: it started and stopped again")
  done
  case " ${up[*]-} " in *" $KEYER "*)
    case " ${up[*]} " in
      *" $CONTROLLER "*)
        case $(keyer_cgroup) in
          resolved) ;;
          unresolved) problems+=("$KEYER is active but did not find the controller's control group (controller_cgroup: unresolved): it refuses every order from the controller") ;;
          *) problems+=("$KEYER is active but its status could not be read (gale-key --status): whether it takes the controller's orders is not known") ;;
        esac ;;
      *) say "10. NOTE $CONTROLLER is not running: $KEYER, restarted without it, refuses every order until it is restarted after $CONTROLLER is started" ;;
    esac ;;
  esac
  if [ ${#problems[@]} != 0 ]; then
    say "10. THE RESTART FAILED. The tables are written but NOT in force in every program that reads them:"
    for p in "${problems[@]}"; do say "      $p"; done
    [ ${#left[@]} = 0 ] || say "      not restarted, each keeping the tables it started with: ${left[*]}"
    say "10. The restart is still owed. See journalctl -u UNIT for the unit named, then run this again"
    exit 1
  fi
  $SUDO rm -f -- "$ROOT$PENDING"
}

tables_done() {  # the last line about the tables
  if [ -n "$OWED" ]; then echo "written, RESTART PENDING: not in force until the programs that read them are restarted"
  else echo "written and in force"; fi
}

tables_stage
if [ -n "$TABLES_ONLY" ]; then
  tables_write
  tables_restart
  say "done: the tables are $(tables_done)"
  exit 0
fi

[ -f "$REPO/tools/udev/$RULE" ] || { say "no tools/udev/$RULE in $REPO"; exit 1; }
[ -f "$REPO/tools/wireplumber/$WP" ] || { say "no tools/wireplumber/$WP in $REPO"; exit 1; }
# The staged unit must be gale-rx's, with no gale-ptt group (the controller orders each key from
# gale-key and never holds the PTT port itself): read before it is installed.
if [ -f "$STAGED" ]; then
  grep -q '^ExecStart=.*gale_rx.py run$' "$STAGED" || { say "$STAGED is not gale-rx's unit"; exit 2; }
  ! grep -q 'gale-ptt\|gale_key' "$STAGED" || { say "$STAGED names gale-ptt or gale_key: refused"; exit 2; }
  grep -q "^SupplementaryGroups=$GROUP$" "$STAGED" || { say "$STAGED lacks SupplementaryGroups=$GROUP"; exit 2; }
fi

if python3 -I -c 'import serial' 2>/dev/null; then
  say "1. pyserial already importable: nothing to install"
else
  step "1. pyserial for the CAT port" sudo apt-get install -y python3-serial
fi
if getent group "$GROUP" >/dev/null; then
  say "2. group $GROUP already there"
else
  step "2. the CODEC's group" sudo groupadd --system "$GROUP"
fi
if cmp -s "$REPO/tools/udev/$RULE" "/etc/udev/rules.d/$RULE"; then
  say "3. /etc/udev/rules.d/$RULE already current"
else
  step "3. the SCU-17 CODEC rule" sudo install -m 644 "$REPO/tools/udev/$RULE" /etc/udev/rules.d/
fi
RELOAD=
if [ ! -f "$STAGED" ]; then
  say "4. no staged unit at $STAGED: run scripts/install_rx_sched.sh --profile alpha first"
elif cmp -s "$STAGED" "$UNIT"; then
  say "4. $UNIT already current"
else
  step "4. gale-rx's system unit" sudo install -m 644 "$STAGED" "$UNIT"
  RELOAD=1
fi
step "5. udev reads its rules again" sudo udevadm control --reload
[ -z "$RELOAD" ] || step "5. systemd reads its units again" sudo systemctl daemon-reload
# gale-rx starts at boot on a station, and gale-key after it (gale-key's unit has After=gale-rx.service).
# Enabled here, never started or restarted by this step: the first start opens the radio's CAT port,
# which the first-open safety check (docs/rx-scheduler.md) comes before. On a host without the SCU-17 the
# controller's preflight refuses at start with exit 2, and the unit's RestartPreventExitStatus=2 keeps it
# down: no restart loop. No approval is given here (bench, confirm-ptt-line, on-air): gale-key's are its own.
if [ ! -f "$STAGED" ] && [ ! -f "$UNIT" ]; then
  say "5. no gale-rx unit to enable: install_rx_sched.sh --profile alpha stages one"
elif systemctl is-enabled --quiet gale-rx.service 2>/dev/null; then
  say "5. gale-rx.service already enabled"
else
  step "5. gale-rx enabled, to start at boot (not started now)" sudo systemctl enable gale-rx.service
fi

# 6. The WirePlumber rule, system-wide and for the kiosk user.
if cmp -s "$REPO/tools/wireplumber/$WP" "$WP_SYS/$WP"; then
  say "6. $WP_SYS/$WP already current"
else
  step "6. the CODEC disabled for every session" sudo install -D -m 644 "$REPO/tools/wireplumber/$WP" "$WP_SYS/$WP"
fi
KHOME=$(getent passwd "$KIOSK" | cut -d: -f6 || true)
if [ -z "$KHOME" ]; then
  say "6. no user $KIOSK: the system-wide rule covers every session"
else
  KDIR=$KHOME/.config/wireplumber/main.lua.d
  if sudo -n test -f "$KDIR/$WP" 2>/dev/null && sudo -n cmp -s "$REPO/tools/wireplumber/$WP" "$KDIR/$WP"; then
    say "6. $KDIR/$WP already current"
  else
    step "6. the CODEC disabled for $KIOSK's session" sudo install -D -m 644 -o "$KIOSK" -g "$KIOSK" \
      "$REPO/tools/wireplumber/$WP" "$KDIR/$WP"
  fi
fi

# 7. The CODEC's nodes as they are now, by its card id, after checking its USB ids.
CN=$(readlink "/proc/asound/$CARD" 2>/dev/null || true)
if [[ ! $CN =~ ^card([0-9]+)$ ]]; then
  say "7. no ALSA card $CARD now: the 71- rule sets its nodes when it is plugged in"
else
  N=${BASH_REMATCH[1]}
  USBDEV=$(readlink -f "/sys/class/sound/card$N/device/..")
  IDS="$(cat "$USBDEV/idVendor" 2>/dev/null):$(cat "$USBDEV/idProduct" 2>/dev/null)"
  if [ "$IDS" != "$CODEC_USB" ]; then
    say "7. card $CARD is USB $IDS, not the SCU-17's $CODEC_USB: its nodes are left as they are"; exit 2
  fi
  NODES=()
  for f in /dev/snd/controlC$N /dev/snd/pcmC${N}D* /dev/snd/hwC${N}D*; do [ -e "$f" ] && NODES+=("$f"); done
  step "7. the seat's ACL off the CODEC's nodes" sudo setfacl -b "${NODES[@]}"
  step "7. the CODEC's nodes to $GROUP" sudo chown root:"$GROUP" "${NODES[@]}"
  step "7. the CODEC's nodes 0660" sudo chmod 0660 "${NODES[@]}"
fi

# 8. WirePlumber, only when asked: the kiosk's and this user's session read the rule and let go.
if [ -n "$RESTART_WP" ]; then
  [ -z "$KHOME" ] || step "8. $KIOSK's WirePlumber" sudo systemctl --user -M "$KIOSK@" restart wireplumber
  step "8. this user's WirePlumber" systemctl --user restart wireplumber
else
  say "8. WirePlumber not restarted: the rule takes effect at each session's next WirePlumber start (--restart-wireplumber)"
fi
tables_write
tables_restart
say "done: the tables are $(tables_done). The 71- rule holds from the next plug-in of the SCU-17 (never udevadm trigger with the radio connected)"
