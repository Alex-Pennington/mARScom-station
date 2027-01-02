#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Install the MARS message core (appliance-core) on a station, run from munin over ssh, with
# its operator screen (gale-web) port. No gale-term and no tty is touched.
#
#   scripts/install_core.sh HOST --core DIR [options]
#   scripts/install_core.sh HOST --remove [--root DIR --local] [--no-systemctl]
#   scripts/install_core.sh --help
#
# What it does on HOST (the ssh login user's home is ~):
#   ~/.local/lib/greybeard-ale/appliance-core
#                           built here on munin from DIR's src/appliance-core at --core-ref
#                           (committed files only, Release, no -march=native), then copied;
#                           appliance-core.DEPLOYED beside it records the commit and the
#                           binary's sha256
#   ~/.local/lib/greybeard-ale/appliance-core-launch, appliance.conf.default
#                           the launcher and the first settings file
#   /etc/systemd/system/appliance-core.service (+ multi-user.target.wants link, and on a
#                           store host the store mount unit's .wants link: WantedBy= both,
#                           so a store mounted after boot starts the core then)
#                           a system unit run as the ssh user: User=, Nice=10,
#                           CPUQuota=25%, Restart=on-failure, with no After, Wants or
#                           Requires on the scanner's user units or on any share
#   ~/.local/lib/greybeard-ale/prev/YYYYmmddTHHMMSSZ/
#                           what this run replaces, in a new directory each run
# The core listens on 127.0.0.1 only: its API on --core-port (4100), and gale-web's files and
# WebSocket on --web-port (4101) from --web-root (/opt/gale/web; this script does not put
# gale-web there, and a missing root only means 404s). gale-web needs a core with --web-port
# (phoenix_nest_mars d10c6d7 or later); an older one is refused before anything is changed.
#
# Where the core keeps its data. Its settings (DIR/appliance.conf, never overwritten), its
# state (DIR/core.json) and the station's own address (DIR/own_address.txt) are under --dir.
# Its data, --db-dir (messages, station book, logs and every file the core keeps beside
# them), --outbox and the --captures it watches, depend on HOST:
#   - a station with a data store (HOST has /srv/greybeard-store): on the store, the primary
#     copy. STORE is /srv/greybeard-store/greybeard-ale/HOST (--store), and
#       --db-dir STORE/core   --outbox STORE/core/outbox   --captures STORE/captures
#     The store must be mounted (mountpoint -q), STORE there, have at least the floor free
#     (max(1 GiB, 1% of the store) free to users, from stat -f; an answer that is not three
#     numbers fails closed) and take a write (a probe file made, synced and removed in
#     STORE/.probe, never STORE/core), each within 5 s, or the run stops before anything is
#     changed: a store can turn read-only while still mounted (emergency_ro). Each probe
#     runs in the background and is never waited on past its 5 s (one stuck on a dead
#     drive is left behind), here on HOST and in the launcher alike. The core stops when the
#     store is read-only or missing, and never falls back to a copy under --dir (Alex's
#     ruling):
#     - the unit has RequiresMountsFor=, BindsTo= and After= the store's mount unit, so
#       systemd stops the core when the store is unmounted (BindsTo is not tested on a real
#       systemd here, only the unit's text);
#     - the launcher checks the store at start (mounted, the floor free, and a write to
#       STORE/core, each within 5 s) and does not start the core without it: one
#       "STORE NOT MOUNTED", "STORE NOT WRITABLE", "STORE FULL" or "STORE NOT ANSWERING"
#       line. Below the floor is FULL, so a stop that frees a few blocks does not let the
#       core start;
#     - while the core runs, the launcher checks the same every GALE_STORE_WATCH_S (10) s
#       and stops the core when 3 checks in a row fail, saying why. The unit then fails;
#       systemd starts the launcher again after RestartSec, which refuses until the store is
#       back. The core staying down is meant; the scanner falls back to local/ on its own;
#     - the launcher holds a lock beside the core's data (STORE/core.lock, or DIR/core.lock),
#       closed for the core it runs, so a second launcher on the same data does not start;
#     - the launcher gives the core its call on the command line, always: appliance.conf's
#       last station that is not blank, else own_address.txt (the launcher's own policy;
#       the core never reads it), else STORE/core/station-call (the core's own first-start
#       call), else none and no start. It starts the core only on exactly <call>.id, the
#       only top-level *.id, with <call>.db beside it: "NO STATION IDENTITY ON THE STORE:
#       refusing, so a new one is not minted" (the core makes a new one when it finds
#       none), STATION IDENTITY MISMATCH, or NO STATION DATABASE, each exit 78, which the
#       unit does not retry (RestartPreventExitStatus=78). The same under --dir on a host
#       without a store. A new station, with no data anywhere, is installed with
#       --new-station: its first start may make the identity, once (DIR/new-station, which
#       holds the switch's run id and counts only while that switch runs; every start
#       removes it, used or not);
#     - a probe left stuck is recorded (DIR/.store-probe-stuck), and while it still runs a
#       start refuses at once without starting another. So the refusal lasts as long as
#       that process lives: only its exit (the store's I/O back) or a reboot clears it.
#       The unit has
#       StartLimitIntervalSec=0, RestartSec=10 and TimeoutStopSec=30.
#     The launcher's state file core.json stays under --dir, not on the store, so that it
#     can say "store not mounted" or "store not writable" when the store cannot. After any
#     stop (systemctl stop, BindsTo, a crash) the unit's ExecStopPost turns a "running"
#     core.json into "stopped", touching nothing on the store.
#     Nothing waits on, mounts or needs uror; nothing executable goes on the store (noexec).
#     Moving to the store: the old core's data (the running core's own --db-dir, which must
#     be the one its launcher names, else the run stops; the launcher's when none runs: the
#     .db, .id, .keys, .cipher, .forms, .guide, .training, -work, outbox, captures-seen
#     file, everything in it) is copied with rsync -a, with the old core stopped, and every
#     file checked by SHA-256 on both sides; the station identity (the one *.id) on the
#     store must be the old one before the new core starts. The old copy is never deleted
#     or changed. A store that already holds the same identity with the same files is not
#     copied again; the same identity with other files (an earlier move rolled back while
#     the old core went on) is moved aside to core.prev-<UTC> and copied fresh. Another
#     identity on the store, or no single identity in the old data, stops the run before
#     anything is changed.
#   - any other host: DIR/core, DIR/core/outbox and DIR/captures.
# The launcher puts these places, the ports, --link-socket (the scanner's control socket)
# and the way a message leaves on the core's command line, which wins over appliance.conf.
#
# How a message leaves (roadmap greybeard-ale #18, decision D11, "lean SIS now"; the core's
# docs/api.md, "Keying"; docs/station-controller.md). A core that has the link (its --help
# lists --controller-sis-dir) is started with
#   --link controller --controller-sis-dir CTL --controller-socket CTL/control.sock
# CTL being --controller-dir (/run/gale-rx). It hands each message's frame to the station
# controller (gale-rx) over STANAG 5066 SIS, one Unix socket per service that transmits,
# CTL/sis-<service>.sock, with nothing added; the service is the socket. On CTL/control.sock
# it only reads the controller's status and sends grant and revoke. The controller builds
# the burst and orders gale-key. Such a core is given no --tx-cmd and no gale-key socket: the
# old path from the core to gale-key's socket retires. A core from before the link is
# started as it was, with --tx-cmd (~/.local/bin/gale-tx), and writes burst WAVs to its
# outbox, which nothing here reads, plays or forwards.
#
# The controller serves SIS to one peer: the control group systemd gives for the unit its
# settings name (gale-rx.conf, core-unit; tools/sis.py unit_cgroup). That check guards against
# mistakes only (docs/station-controller.md): the unit's launcher is a file the station user
# owns and core-unit is in a file that user writes, so it does not keep out a program
# running as the station user. So the core stays the
# system unit appliance-core.service, running in the unit's own control group, and with the
# link this installer tells the controller so: when --controller-conf (gale-rx's
# gale-rx.conf) names no core-unit, it adds the one line core-unit = appliance-core.service
# (every other line kept, mode 600), under a lock on the file's directory (flock, waited for
# up to GALE_CTL_LOCK_WAIT_S, 10 s), so that two installers changing the file at once do not
# lose a line. The line goes in inside the switch, and only once the
# new core is active: until then the file is as it was, and a switch that rolls back after
# it takes that one line out again (a file it made, with nothing else in it, is removed).
# So a failed install never leaves the controller naming a unit that is not there; and
# --remove, which takes the unit away, takes the line out too (however it is written, every
# other line kept), for the same reason. gale-rx
# reads the file at its next start; this installer does not restart gale-rx. A file that
# sets core-cgroup is left as it is (systemd is not asked then); one that names another
# core-unit stops the run. With no directory for the file there is no controller on HOST:
# nothing is made, and a note says what it will need.
#
# "done" is not "the station can send". When this run added core-unit, gale-rx has not read it
# yet and refuses the core on every SIS socket until it is restarted; with no controller on
# HOST nothing answers the link at all. In both cases the run's last line is
#   SEND PATH NOT LIVE until gale-rx is restarted
# and says why. A host that is to have no station controller (a practice or test stand) is
# installed with --no-controller: the core is not given the link and keeps the burst path
# (the core's docs/api.md keeps link = burst for those), with --tx-cmd as before the link.
#
# A file that sets tx-cmd, tx-arg or advisor, or the transmit route (link, s5066-peers,
# s5066-port, s5066-sap, s5066-ttl, s5066-confirm, s5066-broadcast, appa-port, and with the
# controller's link gale-key-socket or controller-socket), is "bad settings" and the core is
# not started. The station is `station` in the file, else the first address in
# DIR/own_address.txt; with neither the run refuses before it begins (--own-address ADDR).
#
# Before it changes anything it refuses when: sudo -n fails; the --dir directory is missing;
# another install's switch runs (LIB/switch.lock); a core runs on a place with no data, or
# data is at DIR/core that no running or installed core names; the call the settings give is
# not the one the old data (or the data in place) is for, or that data has no <call>.db;
# there is no data at all (unless --new-station), or --new-station meets data anywhere;
# /srv/greybeard-store is there but not mounted, or --no-store is given there without
# --force-no-store;
# --own-address meets a different own_address.txt; the ssh user has a user unit
# appliance-core; a port is held by anything but this installer's own appliance-core; there
# is no station; the core has no --web-port (unless --no-web). Before anything is copied to
# HOST it checks that the installed appliance-core (the one a rollback restarts) still takes
# DIR/appliance.conf: a key only the new core knows stops the run, as the old core would
# refuse the whole file and a rollback could not start it. With the controller's link it also
# refuses there when DIR/appliance.conf sets gale-key-socket or controller-socket, or when the
# controller's settings name another core-unit. None of these leaves a staged copy behind.
# Then it checks the staged appliance-core on HOST: its --check with the first settings
# file, and that it takes the station's own DIR/appliance.conf, as was asked of the installed
# core. A key the new core dropped stops the run here and the staged copy is removed again:
# its launcher would not start it, and the switch would stop the old core only to roll back.
# Then the backup (prev/) and the own address. Then the
# switch, one script on HOST started with setsid nohup, holding LIB/switch.lock, with its
# own EXIT trap, so a dropped or stalled ssh link changes nothing there: stop the old core,
# never disabling it (until the new unit replaces it under the same name, a kill or power
# loss leaves it enabled, to boot on its untouched data; its unit and launcher are in
# prev/ too), and move its data (as
# above), the core's files, its unit, daemon-reload, restart appliance-core, wait up to
# GALE_CORE_WAIT_S (20) s for its ports (ss), is-active, the controller's core-unit (above),
# the DEPLOYED record. Any failure
# in the switch rolls back there: prev/'s binary, launcher, settings default and unit are put
# back (so the old launcher points at the old data) and enabled as it was; a core-unit line
# this run added is taken out of the controller's settings again; then a store
# copy the new core may have written is set aside (kept, named in the log), and the old
# core is restarted when it was running. Each rollback step is checked before the next:
# the first that fails (the stop, a restore, the core-unit line, the set-aside, the
# daemon-reload, the restart)
# is "MIXED STATE" naming it, and nothing after it is done: no copy set aside, no core
# started. This side waits on the
# switch's status file: exit 0 done, 1 rolled back (or
# refused), 2 MIXED STATE, 3 the state on HOST is not known here: the link was lost, no
# result came within GALE_SWITCH_DEADLINE_S (1800) s, or the switch ended without one (its
# log and status are LIB/switch-<UTC>.log and .status, to read there). The
# switch outliving the ssh session needs logind's KillUserProcesses=no (the Ubuntu and Mint
# default). ssh runs with ConnectTimeout and ServerAlive, so a stalled link fails. It
# restarts appliance-core and nothing else.
#
# Options (paths on HOST; a leading ~/ is HOST's home):
#   --core DIR         phoenix_nest_mars checkout on munin (required to install)
#   --core-ref REF     its commit to build (default: the commit the core installed on HOST was
#                      built from, the core= line of LIB/appliance-core.DEPLOYED, so a run
#                      without it puts the same core back and never an older one). With no
#                      core installed, or a record that names no commit, the run is refused:
#                      give --core-ref. So is a record that is not the installed binary's:
#                      its sha256= line is not the sha256 of the appliance-core there (the
#                      record is written last, so a run that died after the new core was put
#                      in place leaves the old commit's record), or it has no such line
#                      (written before the record carried one).
#                      No commit is kept in this script as a default; the
#                      one it had went stale (greybeard-ale#19). An older core is installed
#                      only when --core-ref names it.
#                      A one-commit export (a commit with no parent, made by git archive of the
#                      source commit, git init and one commit) is recorded by the commit it was
#                      exported from when its message carries the trailer
#                      "Source-Commit: <40-hex SHA>" (git commit -m export -m "Source-Commit: SHA"):
#                      core= is then that commit and core-export= the export's own. The trailer
#                      is the export's word, not checked here. With no trailer, core= is the
#                      commit built, as for any other commit
#   --dir DIR          settings, state, own address (default ~/greybeard-ale/local)
#   --core-port N      the core's API             (default 4100)
#   --web-port N       gale-web's port            (default 4101)
#   --web-root DIR     gale-web's built files     (default /opt/gale/web)
#   --no-web           no --web-port or --web-root
#   --control PATH     the scanner's control socket (default /run/user/UID/ale-scan.sock)
#   --controller-dir DIR   where the station controller's sockets are: control.sock and
#                      sis-<service>.sock (default /run/gale-rx)
#   --controller-conf FILE the station controller's settings, where core-unit is set when
#                      absent, once the new core is active
#                      (default ~/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf)
#   --no-controller    do not give the core the station controller's link, although it has
#                      it: it keeps the burst path (gale-tx's burst WAVs in its outbox), for
#                      a practice or test stand with no controller. The controller's
#                      settings are not read or changed
#   --own-address ADDR the station's own ALE address (A-Z 0-9 -, 1 to 16): writes
#                      DIR/own_address.txt when absent; one that says else stops the run
#   --store DIR        the station's directory on the data store
#                                       (default /srv/greybeard-store/greybeard-ale/HOST)
#   --no-store         the places under --dir; on a host with a data store only with
#   --force-no-store   as well
#   --new-station      a new station with no data anywhere (not on the store, not under
#                      --dir, not the old core's): its first start may make its identity on
#                      the store, once. Refused when there is data
#   --build-dir DIR    munin build directory      (default ~/.cache/greybeard-ale/core-build);
#                      its core-src/ is emptied each build, and its core-build/ when the
#                      commit is not the one last built there, so it must be under
#                      ~/.cache/greybeard-ale, the repo's .tmp/ or $CLAUDE_JOB_DIR
#   --remove           stop and disable appliance-core and remove its unit and link (backed
#                      up to prev/ first); the core's program and data stay, and the station
#                      has no core until the next install. core-unit = appliance-core.service
#                      is taken out of --controller-conf, so the station controller is not
#                      left naming a unit that is gone
# Test options:
#   --root DIR         prefix every HOST path with DIR (the unit's too), write /etc under DIR
#                      without sudo (mountpoint is still asked: tests put a stand-in first on PATH)
#   --no-systemctl     run no systemctl command on HOST
#   --local            run the HOST side with bash on this machine, not over ssh (needs --root)
#
# scripts/install_gale_term.sh --core installs the same core, from these same functions
# (it sources this file), with its places under --dir and no web port. The way a message
# leaves, and the refusals that go with it, are one function for both (core_link), and both
# write LIB/appliance-core.DEPLOYED: neither can put the other's core on another route, and a
# run here without --core-ref keeps the commit of a core either of them installed.
set -euo pipefail

# ---- shared with scripts/install_gale_term.sh, which sources this file ----------------
# What the caller sets: PROG (the message prefix), HOST, LOCAL, ROOT; after host_facts: LIB,
# BIN, UNITDIR, CORE_UNIT, CORE_WANTS, DATA, PREV, SUDO, NO_SYSTEMCTL, OPT_CONTROL; for the
# core: CORE_DIR, CORE_COMMIT, CORE_PORT, BUILD, STAGE, INC, COMMIT, CORE_WAIT_S, CORE_DB,
# CORE_OUTBOX, CORE_CAPS, CORE_STORE_MOUNT (no store: empty),
# WEB_PORT and WEB_ARGS (empty: no web port), CORE_REMOVE_HINT, CORE_FAIL_NOTE, and OWN_SET,
# OWN_ADDR for the own address; CTL_DIR and CTL_CONF, where the station controller's sockets
# and settings are (HOST paths; CTL_DIR_DEF and CTL_CONF_DEF when the caller has no option).
# core_link then sets SIS_ARGS: the station controller's link (--link controller and its
# sockets), or empty, and the core writes gale-tx's burst WAVs. NO_CONTROLLER, when set, keeps
# it empty for a core that has the link (--no-controller).
CORE_FILES=(appliance-core appliance-core-launch appliance.conf.default)
# Where the station controller (gale-rx) keeps its sockets and its settings.
CTL_DIR_DEF=/run/gale-rx
CTL_CONF_DEF='~/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf'
# The core's unit by its whole name: what the station controller's core-unit must say (below).
CORE_UNIT_NAME=appliance-core.service
# With the station controller's link, the settings file may not say where the controller is,
# nor point the core at gale-key: the installer fixes the route (core_launch).
SIS_REFUSED='gale-key-socket|controller-socket'

# R CMD: run CMD (one string) in a shell on HOST; stdin goes through.
# A link that stalls fails within about 40 s instead of hanging (ServerAlive*).
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=10 -o ServerAliveCountMax=3)
R() {
  if [ -n "$LOCAL" ]; then bash -c "$1"; else ssh "${SSH_OPTS[@]}" "$HOST" "$1"; fi
}
q() { printf '%q' "$1"; }
say() { echo "$PROG: $*"; }
die() { echo "$PROG: $*" >&2; exit 1; }

# host_facts: HOST's home, user, group and uid (RHOME RUSER RGROUP RUID).
host_facts() {
  read -r RHOME RUSER RGROUP RUID < <(R 'printf "%s %s %s %s\n" "$HOME" "$(id -un)" "$(id -gn)" "$(id -u)"') \
    || die "cannot reach $HOST"
  [ -n "$RUID" ] || die "cannot read the user on $HOST"
}
hp() { # a HOST path as written on HOST: ~/ expanded, then --root prefixed
  local p=$1
  case $p in "~/"*) p=$RHOME/${p#\~/} ;; "~") p=$RHOME ;; esac
  printf '%s%s' "$ROOT" "$p"
}

# backup PATH...: copy the PATHs that exist into a new directory PREV/<UTC time>[-N],
# never one that is already there; print it (nothing when nothing was there to copy).
backup() {
  local list= p
  for p in "$@"; do list+=" $(q "$p")"; done
  R "set -e; prev=$(q "$PREV"); mkdir -p \"\$prev\"; s=\$(date -u +%Y%m%dT%H%M%SZ); b=\$prev/\$s; n=1
     while ! mkdir \"\$b\" 2>/dev/null; do n=\$((n+1)); [ \$n -lt 1000 ]; b=\$prev/\$s-\$n; done
     c=0; for p in $list; do if [ -f \"\$p\" ]; then cp -p \"\$p\" \"\$b/\"; c=\$((c+1)); fi; done
     if [ \$c = 0 ]; then rmdir \"\$b\"; else echo \"\$b\"; fi"
}

# Stop and disable appliance-core, then remove its unit and link (already backed up).
remove_core_unit() {
  if [ -z "$NO_SYSTEMCTL" ]; then
    R "$SUDO systemctl stop appliance-core.service && $SUDO systemctl disable -q appliance-core.service" \
      || die "cannot stop and disable appliance-core on $HOST"
    say "stopped and disabled appliance-core"
  fi
  # Only this unit's own links, multi-user.target's and the store mount's, and only when
  # they point at this unit: never a sweep across every .wants directory.
  local l links=$(q "$CORE_WANTS")
  l=$(CORE_STORE_MOUNT=${CORE_STORE_MOUNT:-} core_mount_wants)
  [ -z "$l" ] || links+=" $(q "$l")"
  R "for l in $links; do [ ! -L \"\$l\" ] || [ \"\$(readlink \"\$l\")\" != ../appliance-core.service ] || $SUDO rm -f \"\$l\" || exit 1; done
     $SUDO rm $(q "$CORE_UNIT")"
  say "removed $CORE_UNIT and its own .wants links; the core's program and data stay"
}

# own_check: with --own-address, OWN_STATE is absent or same, or the run stops; with the core
# or --own-address, DATA must be there. Before anything on HOST is changed.
own_check() {
OWN_FILE=$DATA/own_address.txt
if [ -n "$OWN_SET" ] || [ -n "$CORE_DIR" ]; then
  R "test -d $(q "$DATA")" || die "no data directory $DATA on $HOST (--dir); nothing was changed"
fi
if [ -n "$OWN_SET" ]; then
  OWN_STATE=$(R "f=$(q "$OWN_FILE"); if [ ! -e \"\$f\" ]; then echo absent; \
                elif printf '%s\n' $(q "$OWN_ADDR") | cmp -s - \"\$f\"; then echo same; else echo different; fi") \
    || die "cannot read $OWN_FILE on $HOST"
  case $OWN_STATE in
    absent|same) ;;
    *) die "$OWN_FILE on $HOST already says something other than $OWN_ADDR; it is not overwritten and nothing was changed" ;;
  esac
fi
}

# own_write: with --own-address, write DATA/own_address.txt when it is absent.
own_write() {
if [ -n "$OWN_SET" ]; then
  if [ "$OWN_STATE" = absent ]; then
    R "set -e; f=$(q "$OWN_FILE"); [ ! -e \"\$f\" ]
       printf '%s\n' $(q "$OWN_ADDR") > \"\$f.new\"; mv -n \"\$f.new\" \"\$f\"; [ ! -e \"\$f.new\" ]" \
      || die "cannot write $OWN_FILE on $HOST"
    say "wrote $OWN_FILE: $OWN_ADDR"
  else
    say "$OWN_FILE already says $OWN_ADDR"
  fi
fi
}

# core_port_check PORT: free on HOST, or held by this installer's own appliance-core (a
# reinstall); else the run stops.
core_port_check() {
  local port=$1 MAINPID_CMD PORT_STATE
  if [ -n "$NO_SYSTEMCTL" ]; then MAINPID_CMD='echo 0'; else MAINPID_CMD='systemctl show -p MainPID --value appliance-core.service'; fi
  PORT_STATE=$(R "l=\$(ss -Hltnp 'sport = :$port' 2>/dev/null) || { echo 'no ss'; exit; }
     [ -n \"\$l\" ] || { echo free; exit; }
     m=\$($MAINPID_CMD 2>/dev/null)
     for p in \$(printf '%s\n' \"\$l\" | grep -o 'pid=[0-9]*' | cut -d= -f2); do
       [ \"\$p\" != \"\$m\" ] || { echo ours; exit; }
       [ \"\$(ps -o ppid= -p \"\$p\" 2>/dev/null | tr -d ' ')\" != \"\$m\" ] || { echo ours; exit; }
     done
     echo taken") || die "cannot check port $port on $HOST"
  case $PORT_STATE in
    free|ours) ;;
    *) die "port $port on $HOST: $PORT_STATE (not free, and not this installer's appliance-core); nothing was changed" ;;
  esac
}

# core_preflight: the core's refusals, before anything on HOST is changed.
core_preflight() {
  # A user unit of the same name would be a second core (the core's own packaging installs one).
  # Only systemctl's own "No files found" lets the install go on; any other failure of
  # the check (no bus, an ssh error) refuses, as a unit that is there does.
  if [ -z "$NO_SYSTEMCTL" ]; then
    USER_CORE=$(R 'e=$(LC_ALL=C systemctl --user cat appliance-core.service 2>&1 >/dev/null); rc=$?
                   if [ $rc = 0 ]; then echo there
                   elif printf "%s\n" "$e" | grep -q "^No files found for appliance-core.service"; then echo none
                   else printf "error: %s\n" "$(printf "%s" "$e" | head -n 1)"; fi') || USER_CORE="error: cannot reach $HOST"
    case $USER_CORE in
      none) ;;
      there) die "$RUSER on $HOST has a user unit appliance-core (systemctl --user cat appliance-core); nothing was changed" ;;
      *) die "cannot check for a user unit appliance-core on $HOST (${USER_CORE:-no answer}); nothing was changed" ;;
    esac
  fi
  core_port_check "$CORE_PORT"
  [ -z "$WEB_PORT" ] || core_port_check "$WEB_PORT"
  # A station, or the core would only wait in "no station".
  if [ "${OWN_STATE:-}" != absent ] && [ "${OWN_STATE:-}" != same ]; then
    R "grep -Eq '^[[:space:]]*station[[:space:]]*=[[:space:]]*[^[:space:]#]' $(q "$DATA/appliance.conf") 2>/dev/null || \
       sed -e 's/#.*//' $(q "$OWN_FILE") 2>/dev/null | grep -q '[^[:space:]]'" \
      || die "no station for the core on $HOST: no $OWN_FILE and no station in $DATA/appliance.conf (--own-address ADDR); nothing was changed"
  fi
}

# build_dir_ok DIR: DIR may hold core-src/, which each build empties. It must be under the
# installer's build roots (~/.cache/greybeard-ale, the repo's .tmp/ for tests, or
# $CLAUDE_JOB_DIR), and never /, $HOME, the repo itself, or above any of them.
build_dir_ok() {
  local d top r
  d=$(realpath -m -- "$1") || return 1
  for top in / "$(realpath -m -- "$HOME")" "$(realpath -m -- "$REPO")"; do
    case $top/ in "$d"/*|"$d"//*) return 1 ;; esac
  done
  for r in "$HOME/.cache/greybeard-ale" "$REPO/.tmp" ${CLAUDE_JOB_DIR:+"$CLAUDE_JOB_DIR"}; do
    r=$(realpath -m -- "$r")
    case $d/ in "$r"/?*) return 0 ;; esac
  done
  return 1
}

# mount_unit PATH: systemd's name for the mount unit of PATH (as systemd-escape --path
# --suffix=mount writes it).
mount_unit() {
  local p=${1#/} out= c i
  p=${p%/}
  [ -n "$p" ] || { echo "-.mount"; return; }
  for ((i = 0; i < ${#p}; i++)); do
    c=${p:i:1}
    case $c in
      /) out+=- ;;
      [A-Za-z0-9_:]) out+=$c ;;
      .) if [ "$i" = 0 ]; then out+='\x2e'; else out+=.; fi ;;
      *) out+=$(printf '\\x%02x' "'$c") ;;
    esac
  done
  printf '%s.mount\n' "$out"
}

# core_build: appliance-core at CORE_COMMIT, built here into STAGE.
core_build() {
  # The core at CORE_REF, committed files only, as scripts/build_image.sh --core does.
  # Release, with the project's own flags: no -march=native, so it runs on HOST's CPU.
  say "building appliance-core from $CORE_DIR at $CORE_COMMIT"
  # A fresh source tree each build: nothing left from another commit or another checkout.
  build_dir_ok "$BUILD" || die "--build-dir $BUILD: not a build directory this installer empties (see build_dir_ok); nothing was changed"
  [ ! -d "$BUILD/core-src" ] || find "$BUILD/core-src" -mindepth 1 -delete
  mkdir -p "$BUILD/core-src"
  git -C "$CORE_DIR" archive --format=tar "$CORE_COMMIT" -- src/appliance-core | tar -x -C "$BUILD/core-src"
  # Another commit than the one last built here starts from no objects. git archive gives
  # every file its commit's time, so after a build of a newer commit an older commit's
  # sources are older than the objects: make would rebuild nothing and link the newer
  # commit's objects again, to be installed and recorded under the older commit's name.
  # core-build.commit names the commit whose objects are there; it is written after a build
  # that went well, and removed before one begins.
  if [ "$(cat "$BUILD/core-build.commit" 2>/dev/null)" != "$CORE_COMMIT" ]; then
    [ ! -d "$BUILD/core-build" ] || find "$BUILD/core-build" -mindepth 1 -delete
  fi
  rm -f "$BUILD/core-build.commit"
  env -u CXXFLAGS -u CFLAGS -u LDFLAGS cmake -S "$BUILD/core-src/src/appliance-core" -B "$BUILD/core-build" \
    -DCMAKE_BUILD_TYPE=Release > "$BUILD/core-cmake.log" 2>&1 \
    || { tail -20 "$BUILD/core-cmake.log" >&2; die "cmake failed for appliance-core"; }
  nice cmake --build "$BUILD/core-build" -j"$(nproc)" --target appliance-core > "$BUILD/core-build.log" 2>&1 \
    || { tail -20 "$BUILD/core-build.log" >&2; die "the appliance-core build failed"; }
  if grep -rqs -- '-march=native' "$BUILD/core-build/CMakeCache.txt" "$BUILD/core-build/CMakeFiles"; then
    die "the appliance-core build uses -march=native; the binary would not be portable"
  fi
  printf '%s\n' "$CORE_COMMIT" > "$BUILD/core-build.commit"
  install -m 755 "$BUILD/core-build/appliance-core" "$STAGE/appliance-core"
  if [ -n "$WEB_PORT" ]; then
    "$STAGE/appliance-core" --help 2>/dev/null | grep -q -- '--web-port' \
      || die "appliance-core at $CORE_COMMIT has no --web-port: gale-web needs phoenix_nest_mars d10c6d7 or later (--core-ref); nothing was changed"
  fi
}

# store_probe_fns: the store check, as bash functions, shared by the launcher (it calls
# store_check at start and in its watch) and by this installer's pre-flight on HOST.
store_probe_fns() {
  cat <<'EOF'
# bgrun SECS CMD...: CMD in the background. BG_RC is its exit status and BG_OUT its output;
# when it has not ended within SECS, BG_RC=124 and it is sent TERM and left behind
# (disowned), never waited on: a probe stuck on a dead drive (D state, deaf to every signal)
# cannot hold this up. Its output goes through a file in BG_DIR (local), never a pipe it
# could keep open.
# A probe left behind is written to BG_STUCK (a local file: pid and start time), so a later
# check, in this run or the next start, sees it still stuck and does not start another
# (stuck_probe): no pile-up of stuck probes while the store stays dead. The trade-off: the
# refusal lasts as long as that stuck process lives. Only its own exit (the store's I/O
# coming back) or a reboot clears it; a store that recovers while the probe stays stuck
# is still refused.
starttime() { sed 's/^.*) //' "/proc/$1/stat" 2>/dev/null | awk '{print $20}'; }
stuck_probe() {  # true, with STUCK_PID, when a probe left behind earlier still runs
  local pid st keep=
  STUCK_PID=
  [ -f "$BG_STUCK" ] || return 1
  while read -r pid st; do
    [ -n "$pid" ] && [ -n "$st" ] || continue
    if [ "$(starttime "$pid")" = "$st" ]; then keep+="$pid $st"$'\n'; STUCK_PID=$pid; fi
  done < "$BG_STUCK"
  if [ -n "$keep" ]; then printf '%s' "$keep" > "$BG_STUCK"; else rm -f "$BG_STUCK"; fi
  [ -n "$STUCK_PID" ]
}
bgrun() {
  local secs=$1 pid i out
  shift
  out=$(mktemp "$BG_DIR/.store-probe.XXXXXX") || { BG_RC=125 BG_OUT=; return 0; }
  "$@" > "$out" 2>&1 < /dev/null 8>&- &
  pid=$!
  for ((i = 0; i < secs * 10; i++)); do
    if ! kill -0 "$pid" 2>/dev/null; then
      wait "$pid"; BG_RC=$?
      BG_OUT=$(cat "$out"); rm -f "$out"
      return 0
    fi
    sleep 0.1
  done
  kill -TERM "$pid" 2>/dev/null
  printf '%s %s\n' "$pid" "$(starttime "$pid")" >> "$BG_STUCK"
  disown "$pid" 2>/dev/null
  BG_RC=124 BG_OUT=
  rm -f "$out"
  return 0
}
# store_check MOUNT SDIR: why the store cannot hold the station's data now, in WHY (empty
# when it can). Each step within 5 s, else STORE NOT ANSWERING: MOUNT a mount point; SDIR
# (the station's directory) there; free space over the floor, max(1 GiB, 1% of the store)
# free to users from statfs, where an answer that is not three numbers fails closed; and a
# write, a file made, synced and removed in SDIR/.probe, never in SDIR/core. A store can
# turn read-only while still mounted (emergency_ro), so the write is what counts. Below the
# floor is FULL, so a stop that frees a few blocks does not let the core start again.
store_check() {
  local mount=$1 sdir=$2 free floor
  WHY=
  if stuck_probe; then
    WHY="STORE NOT ANSWERING: a probe from an earlier check (pid $STUCK_PID) is still stuck; no new one is started"
    return 0
  fi
  bgrun 5 mountpoint -q "$mount"
  case $BG_RC in
    0) ;;
    124|125) WHY="STORE NOT ANSWERING: $mount did not answer within 5 s"; return 0 ;;
    *) WHY="STORE NOT MOUNTED: $mount is not a mount point"; return 0 ;;
  esac
  bgrun 5 test -d "$sdir"
  case $BG_RC in
    0) ;;
    124|125) WHY="STORE NOT ANSWERING: $sdir did not answer within 5 s"; return 0 ;;
    *) WHY="STORE NOT SET UP: $sdir is not there"; return 0 ;;
  esac
  bgrun 5 stat -f -c '%a %b %S' "$mount"
  set -- $BG_OUT
  if [ "$BG_RC" != 0 ] || [ $# != 3 ] || [[ $1$2$3 == *[!0-9]* ]]; then
    WHY="STORE NOT ANSWERING: $mount gave no free space (statfs) within 5 s"; return 0
  fi
  free=$(( $1 * $3 )); floor=$(( $2 * $3 / 100 ))
  [ "$floor" -ge 1073741824 ] || floor=1073741824
  if [ "$free" -lt "$floor" ]; then
    WHY="STORE FULL: $mount has $((free >> 20)) MiB free, under the floor of $((floor >> 20)) MiB"; return 0
  fi
  bgrun 5 env LC_ALL=C sh -c 'mkdir -p "$1" && printf "probe\n" > "$1/$2" && sync "$1/$2" && rm -f "$1/$2"' \
    sh "$sdir/.probe" "w.$$"
  case $BG_RC:$BG_OUT in
    0:*) ;;
    124:*|125:*) WHY="STORE NOT ANSWERING: a write to $sdir did not finish within 5 s" ;;
    *"No space left"*) rm -f "$sdir/.probe/w.$$" 2>/dev/null; WHY="STORE FULL: $sdir has no space left" ;;
    *) rm -f "$sdir/.probe/w.$$" 2>/dev/null; WHY="STORE NOT WRITABLE: $sdir refuses a write" ;;
  esac
  return 0
}
# station_of CONF OWNFILE [CALLFILE]: the call the core will run as, in this order:
#   1. the last `station =` in CONF that is not blank, as the core's config.cpp reads it
#      (phoenix_nest_mars 0fb6c5b src/appliance-core/src/config.cpp: # notes and the
#      surrounding quotes taken off, then "if (val.empty()) continue": a blank line, or "",
#      is not set; a later line wins);
#   2. the first address in OWNFILE, in capitals: this launcher's own policy (gale-term's own
#      address), kept from before. The core itself never reads own_address.txt for its call;
#   3. CALLFILE, DB/station-call, the call the core saved at its first start: the first
#      line, CR and spaces taken off its end, used only when it is a call (A-Z, 0-9, -, at
#      most 16, not ALL). The core reads it only with no --station and no call in its
#      settings (main.cpp:472-475, first_start.cpp:40-50). It is on the store, so it is read
#      through bgrun;
#   4. none: nothing printed, and the launcher does not start the core (it guesses no call).
# The launcher always gives the call as --station, which wins over the settings file (the
# core reads the file first, then its command line: main.cpp, "The config file's settings
# come first, so the command line wins", and --station at :342). The core's files are then
# DB/<call>.db and DB/<call>.id (main.cpp:645, :221 and :238).
station_of() {
  local s
  s=$(awk '{ sub(/#.*/, "") } /^[ \t]*station[ \t]*=/ { v = $0; sub(/^[^=]*=[ \t]*/, "", v); sub(/[ \t\r]+$/, "", v)
             if (v ~ /^".*"$/ && length(v) >= 2) v = substr(v, 2, length(v) - 2)
             if (v != "") last = v } END { print last }' "$1" 2>/dev/null)
  [ -n "$s" ] || s=$(sed -e 's/#.*//' "$2" 2>/dev/null | awk 'NF {print toupper($1); exit}')
  if [ -z "$s" ] && [ -n "${3:-}" ]; then
    bgrun 5 sh -c 'head -n 1 "$1" 2>/dev/null' sh "$3"
    if [ "$BG_RC" = 0 ]; then
      s=$(printf '%s' "$BG_OUT" | sed -e 's/[\r ]*$//')
      [[ $s =~ ^[A-Z0-9-]{1,16}$ ]] && [ "$s" != ALL ] || s=
    fi
  fi
  printf '%s\n' "$s"
}
EOF
}

# ---- the core's launcher, first settings file and unit -------------------------
# Modelled on the image's opt/greybeard-ale/libexec/appliance-core-launch and
# usr/lib/systemd/system/appliance-core.service, with this host's paths.
core_launch() {
  cat <<EOF
#!/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# The MARS message core (appliance-core) for gale-term on this host: unit
# appliance-core.service, as $RUSER. Written by greybeard-ale
# scripts/$PROG.sh at $COMMIT ($PROG.sh --help).
L=$(q "$DATA")
DB=$(q "$CORE_DB")
OUTBOX=$(q "$CORE_OUTBOX")
CAPS=$(q "$CORE_CAPS")
STORE_MOUNT=$(q "$CORE_STORE_MOUNT")
WEB=($WEB_ARGS)
RADIO=(${RADIO_ARGS:-})
SIS=(${SIS_ARGS:-})
SIS_REFUSED=$(q "$SIS_REFUSED")
LIB=$(q "$LIB")
ID_GUARD=$(q "${CORE_ID_GUARD:-}")
PORT=$CORE_PORT
LINK=$(q "$(hp "$OPT_CONTROL")")
TX=$(q "$BIN/gale-tx")
EOF
  cat <<'EOF'
# The places are fixed on the command line, which wins over the settings file:
#   --db-dir DB               messages, station book, nets, logs (one SQLite file), and
#                             every file the core keeps beside them
#   --captures CAPS           where decoded bursts arrive (made here when missing)
#   --outbox OUTBOX           where the core writes what it sends: each message's frame
#                             with SIS, else gale-tx's burst WAV. Nothing here reads, plays
#                             or forwards it
#   --api-port PORT           127.0.0.1 only; gale-term has --core-port PORT
#   --link-socket LINK        ale-scan's control socket; the core runs without it
#   SIS                       the station controller's link, when the core has it (roadmap
#                             greybeard-ale #18, decision D11; docs/station-controller.md):
#                             --link controller, --controller-sis-dir (one SIS socket per
#                             service, sis-<service>.sock: STANAG 5066 Annex A, nothing
#                             added) and --controller-socket (its status, grant and revoke).
#                             The controller builds the burst and orders gale-key; the core
#                             never talks to gale-key and runs no gale-tx
#   --tx-cmd TX               without SIS only: the installed gale-tx
#   WEB                       --web-port and --web-root for gale-web, when set
#   RADIO                     on the store: where gale-web's radio side reads the scanner's
#                             words, ale-scan.log and wwv/ (the store's places, as the
#                             scanner writes them), --store-root, LQA's database
#                             (lqa/lqa.sqlite, read only) and the health check's
#                             health/health.json, and a service's own words (the core's
#                             --<service>-words, where the service's table keeps them:
#                             data.word_log), each when the core has its flag
# DB, OUTBOX and CAPS are on the station's data store when STORE_MOUNT is set: the primary
# copy, and the only one. A store that is not mounted at start: the core does not start
# (one "STORE NOT MOUNTED" line in the journal, and core.json says so), and systemd tries
# again later; the unit has RequiresMountsFor= as well. Never a second store under L.
# The settings file L/appliance.conf may not set tx-cmd, tx-arg or advisor (programs the
# core starts, or their arguments). The way a message leaves is fixed here, so the file
# may not set link (the route) either, or the keys that point the core at another route:
# s5066-peers, s5066-port, s5066-sap, s5066-ttl, s5066-confirm, s5066-broadcast (a
# STANAG 5066 node on 127.0.0.1) and appa-port (an Appendix A modem on 127.0.0.1). With SIS
# it may not set gale-key-socket or controller-socket: the old gale-key socket retires, and
# the controller is where the installer says. A file that sets any of them is "bad
# settings", naming the key.
# The station's call: `station` in the file, else the first address in
# L/own_address.txt (gale-term's own address). With neither, the unit stays active in a
# "no station" state (systemctl status appliance-core, L/core.json) and does nothing
# more until the next start. The same for settings refused here or by --check.
set -u
CONF=$L/appliance.conf
CORE=$LIB/appliance-core
FIXED=(--db-dir "$DB" --captures "$CAPS" --outbox "$OUTBOX" --api-port "$PORT"
       --link-socket "$LINK" "${WEB[@]}" "${RADIO[@]}")
# How a message leaves: over SIS to the station controller, or else as gale-tx's burst WAV.
if [ ${#SIS[@]} -gt 0 ]; then FIXED+=("${SIS[@]}"); else FIXED+=(--tx-cmd "$TX"); fi
cd "$L" || exit 1

status() { systemd-notify --status="$1" 2>/dev/null || true; }
core_json() {  # STATE WHY
  local why=${2//[[:cntrl:]]/ }
  why=${why//\\/\\\\}
  why=${why//\"/\\\"}
  printf '{"t": %s, "core": "%s", "why": "%s"}\n' "$(date +%s)" "$1" "$why" > "$L/core.json.new"
  mv -f "$L/core.json.new" "$L/core.json"
}
wait_here() {  # STATE WHY: stay active, doing nothing, in a clear state, until the next start
  core_json "$1" "$2"
  status "$1: $2"
  echo "appliance-core not started; $1: $2"
  exec sleep infinity
}

EOF
  store_probe_fns
  cat <<'EOF'
# store_bad: why the store cannot hold the core's data now, in WHY (empty when it can): the
# shared store_check, on the store and the station's directory above DB.
BG_DIR=$L BG_STUCK=$L/.store-probe-stuck
store_bad() { store_check "$STORE_MOUNT" "${DB%/*}"; }
store_down() {  # WHY: say it once, in the journal, core.json and the unit's status
  local state
  state=$(printf '%s' "${1%%:*}" | tr '[:upper:]' '[:lower:]')
  core_json "$state" "$1"
  status "$1"
  echo "$1; $2"
}
# --stopped: the unit's ExecStopPost, after every stop (systemctl stop, BindsTo when the store
# goes, a crash, the watch). core.json that still says running then says stopped. A state
# the launcher wrote on its way out (store full, not writable, no station...) is kept. It
# reads and writes only L/core.json, never the store.
if [ "${1:-}" = --stopped ]; then
  if grep -q '"core": "running"' "$L/core.json" 2>/dev/null; then
    core_json stopped "the core stopped (${SERVICE_RESULT:-stop}${EXIT_STATUS:+, exit status $EXIT_STATUS})"
  fi
  exit 0
fi
if [ -n "$STORE_MOUNT" ]; then
  store_bad
  [ -z "$WHY" ] || { store_down "$WHY" "the core does not start (its data is on the store)"; exit 1; }
fi
# Every touch of the store between the check and the start is bounded the same way: the
# lock file made, CAPS made, the core's --check (which reads DB), the identity's files.
on_store() {  # SECS WHAT CMD...: bgrun; past SECS the core does not start (STORE NOT ANSWERING)
  local secs=$1 what=$2; shift 2
  bgrun "$secs" "$@"
  case $BG_RC in
    124) store_down "${STORE_MOUNT:+STORE }NOT ANSWERING: $what did not finish within $secs s" "the core does not start"; exit 1 ;;
    125) store_down "${STORE_MOUNT:+STORE }NOT ANSWERING: $what could not be run (no probe file in $BG_DIR)" "the core does not start"; exit 1 ;;
  esac
}
# One launcher, one core, per db: a lock beside the db directory (not inside it), on fd 8,
# which every child but the core this launcher execs (no store) gets closed. A second
# launcher only says so: core.json is the first one's.
on_store 5 "making $DB.lock" sh -c ': >> "$1"' sh "$DB.lock"
exec 8>>"$DB.lock" || { echo "cannot open $DB.lock; the core does not start"; exit 1; }
flock -n 8 || { echo "another launcher runs the core on $DB ($DB.lock); this one does not start"; exit 1; }
on_store 5 "making $CAPS" mkdir -p "$CAPS"
[ "$BG_RC" = 0 ] || exit 1
[ -f "$CONF" ] || { cp "$LIB/appliance.conf.default" "$CONF.new" && chmod 644 "$CONF.new" && mv -f "$CONF.new" "$CONF"; }

REFUSED='tx-cmd|tx-arg|advisor|link|s5066-peers|s5066-port|s5066-sap|s5066-ttl|s5066-confirm|s5066-broadcast|appa-port'
KEY=$(sed -n -E "s/^[[:space:]]*($REFUSED)[[:space:]]*=.*/\\1/p" "$CONF" | head -n 1)
[ -z "$KEY" ] || wait_here "bad settings" "$KEY is set in appliance.conf; the installer fixes it: remove that line"
if [ ${#SIS[@]} -gt 0 ]; then
  KEY=$(sed -n -E "s/^[[:space:]]*($SIS_REFUSED)[[:space:]]*=.*/\\1/p" "$CONF" | head -n 1)
  [ -z "$KEY" ] || wait_here "bad settings" "$KEY is set in appliance.conf; the core reaches the station controller where the installer says, and never gale-key: remove that line"
fi

# The call, always on the command line (station_of): the core runs as exactly STATION.
STATION=$(station_of "$CONF" "$L/own_address.txt")
if [ -z "$STATION" ]; then
  # DB/station-call is on the store: a read that hangs or cannot run stops here, as the
  # store not answering, never as "no station".
  on_store 5 "reading $DB/station-call" sh -c 'head -n 1 "$1" > /dev/null 2>&1; true' sh "$DB/station-call"
  STATION=$(station_of "$CONF" "$L/own_address.txt" "$DB/station-call")
fi
[ -n "$STATION" ] || wait_here "no station" "set station in appliance.conf, or an address in own_address.txt (no --station is guessed)"
ARGS=(--config "$CONF" "${FIXED[@]}" --station "$STATION")

# The core's own check. Its problems stop the start, except a gale-tx that is not there.
on_store 30 "the core's --check" "$CORE" "${ARGS[@]}" --check
CHECK=$BG_OUT
# The core says its service tables first ("services: ..." lines, 2>&1), then the settings
# line. Those lines are skipped; the first line left must be the settings line, so a core
# that says an error first is still refused.
CHECK_FIRST=$(printf '%s\n' "$CHECK" | grep -v '^services: ' | head -n 1 || true)
case $CHECK_FIRST in
  'appliance-core settings'*) ;;
  *) wait_here "bad settings" "$(printf '%s\n' "$CHECK_FIRST" | sed "s|$L/||g")" ;;
esac
PROBLEM=$(printf '%s\n' "$CHECK" | sed -n 's/^problem: //p' | grep -v '^tx-cmd: ' | head -n 1)
[ -z "$PROBLEM" ] || wait_here "bad settings" "$PROBLEM"
TX_NOTE=$(printf '%s\n' "$CHECK" | sed -n 's/^problem: \(tx-cmd: .*\)/\1/p' | head -n 1)

# The station's identity (installed by install_core.sh: ID_GUARD). The core makes a new
# identity when it finds none, and a new one on a station that has one is a split station.
# So the core starts only on exactly DB/STATION.id, the only top-level *.id there, and
# DB/STATION.db beside it. A new station's first start (no *.id and no .db) may make them,
# once: the installer's --new-station leaves L/new-station, holding its switch's run id,
# valid only while that switch runs (LIB/switch.run says the same id, its lock is held).
# The permit is removed at every start, used or not. Messages never name the call.
# A refusal on the identity is not cured by waiting: it exits ID_REFUSED (78, EX_CONFIG),
# which the unit lists in RestartPreventExitStatus=, so systemd stops starting it again
# until someone does. A store that is not ready exits 1 and is tried again.
ID_REFUSED=78
if [ -n "$ID_GUARD" ]; then
  PERMIT=$(cat "$L/new-station" 2>/dev/null)
  rm -f "$L/new-station"
  [ ! -e "$L/new-station" ] || { echo "cannot remove $L/new-station; the core does not start"; exit 1; }
  permit_ok() {
    [ -n "$PERMIT" ] && [ "$PERMIT" = "run=$(cat "$LIB/switch.run" 2>/dev/null)" ] \
      && ! flock -n "$LIB/switch.lock" true 2>/dev/null
  }
  on_store 5 "reading $DB" sh -c 'cd "$1" 2>/dev/null || exit 0
    for f in *.id; do [ -f "$f" ] && printf "%s\n" "$f"; done
    [ ! -f "$2.db" ] || echo "DB:yes"' sh "$DB" "$STATION"
  IDS=$(printf '%s\n' "$BG_OUT" | grep -v -x 'DB:yes' | grep .)
  HASDB=; printf '%s\n' "$BG_OUT" | grep -q -x 'DB:yes' && HASDB=1
  if [ -n "$STORE_MOUNT" ]; then WHERE="ON THE STORE"; else WHERE="UNDER --dir"; fi
  if [ "$IDS" = "$STATION.id" ] && [ -n "$HASDB" ]; then
    :
  elif [ -z "$IDS" ] && [ -z "$HASDB" ] && permit_ok; then
    echo "NEW STATION: no station identity $WHERE yet; this one start may make it (the permission is used up)"
  elif [ -z "$IDS" ]; then
    store_down "NO STATION IDENTITY $WHERE: refusing, so a new one is not minted" "the core does not start ($DB holds no *.id)"
    exit $ID_REFUSED
  elif [ "$(printf '%s\n' "$IDS" | grep -c .)" != 1 ]; then
    store_down "MORE THAN ONE STATION IDENTITY $WHERE: refusing" "the core does not start"
    exit $ID_REFUSED
  elif [ "$IDS" != "$STATION.id" ]; then
    store_down "STATION IDENTITY MISMATCH $WHERE: refusing, the identity in $DB is not the call the settings give" "the core does not start"
    exit $ID_REFUSED
  else
    store_down "NO STATION DATABASE $WHERE: refusing, $DB holds the identity but not its .db" "the core does not start"
    exit $ID_REFUSED
  fi
fi

core_json running "${TX_NOTE:-ready}"
status "running on 127.0.0.1:$PORT${TX_NOTE:+; $TX_NOTE}"
echo "appliance-core starting: ${ARGS[*]}${TX_NOTE:+ ($TX_NOTE)}"
[ -n "$STORE_MOUNT" ] || exec "$CORE" "${ARGS[@]}"
# On the store: the core runs as this launcher's child, and the store is checked every
# WATCH_S seconds. When it goes (unmounted, read-only while mounted, full, or not answering)
# for 3 checks in a row, the core is stopped and the unit fails; systemd starts this launcher
# again after RestartSec, and it refuses until the store is back. One failed check alone is
# not acted on. The core staying down is meant: never a second store under L.
# Each check is at most about 5 s a step (store_check never waits on a stuck probe), and
# stopping the core is bounded too: TERM, 10 s, KILL, 5 s, then this launcher exits anyway
# and leaves what is left to systemd. So the watch always reaches the stop.
WATCH_S=${GALE_STORE_WATCH_S:-10}
BAD=0
"$CORE" "${ARGS[@]}" 8>&- &
CPID=$!
stop_core() {
  local i
  kill -TERM "$CPID" 2>/dev/null
  for ((i = 0; i < 100; i++)); do kill -0 "$CPID" 2>/dev/null || { wait "$CPID" 2>/dev/null; return 0; }; sleep 0.1; done
  kill -KILL "$CPID" 2>/dev/null
  for ((i = 0; i < 50; i++)); do kill -0 "$CPID" 2>/dev/null || { wait "$CPID" 2>/dev/null; return 0; }; sleep 0.1; done
  echo "the core (pid $CPID) did not end; left to systemd"
  disown "$CPID" 2>/dev/null
}
trap 'stop_core; exit 143' TERM INT HUP
while kill -0 "$CPID" 2>/dev/null; do
  sleep "$WATCH_S" 8>&- & wait $!
  kill -0 "$CPID" 2>/dev/null || break
  store_bad
  if [ -z "$WHY" ]; then BAD=0; continue; fi
  BAD=$((BAD + 1))
  [ "$BAD" -ge 3 ] || { echo "$WHY (check $BAD of 3)"; continue; }
  store_down "$WHY" "stopping the core"
  stop_core
  exit 1
done
wait "$CPID"
EOF
}

core_conf_default() {
  cat <<EOF
# The MARS message core (appliance-core) on this host: its one settings file.
#
# It is $DATA/appliance.conf, copied from
# $LIB/appliance.conf.default at the first start and never overwritten by the
# installer. One setting a line, key = value; lines starting with # are notes. The core
# reads it at every start: sudo systemctl restart appliance-core.
#
# The launcher fixes where things are and which programs the core starts, on the
# command line: db-dir, captures, outbox, api-port, link-socket, and the way a message
# leaves. That is the station controller (gale-rx) over STANAG 5066 SIS when the core has
# that link, else gale-tx's burst WAV (tx-cmd). Do not set tx-cmd, tx-arg or advisor here,
# nor link or any s5066-* or appa-port setting; nor, with the station controller's link,
# gale-key-socket or controller-socket (the core never talks to gale-key). With any of
# them the core does not start, and systemctl status appliance-core says which line to
# remove.
#
# Keep channel plans and frequencies out of this file. The core never needs them.

# This station's call: capital letters, digits and -. Blank: the first address in
# $DATA/own_address.txt.
station =

# The 110A mode gale-tx (which turns a message into a burst WAV) sends in. With the
# station controller's link the controller runs gale-tx and this is not used; a core
# without that link does not start without it, so it stays.
tx-mode = 600S

# Hold each message until the scanner reports a link to its station. The scanner
# does not report links yet, so leave this off.
link-gate = no

# Answer each received message with an ACK (no-acks = yes turns that off), and how
# many times a send may fail before the message is marked failed.
no-acks = no
max-attempts = 3
EOF
}

core_unit() {
  # On a store host, after ConditionPathExists=: RequiresMountsFor= the store, and BindsTo=
  # and After= its mount unit, so the core is stopped when the store is unmounted. (A store
  # that turns read-only while mounted is the launcher's watch.) Through ENVIRON, so awk
  # keeps the unit name's backslashes.
  # WantedBy= the mount unit as well: a store mounted after boot starts the core then.
  local extra= wanted=multi-user.target
  if [ -n "$CORE_STORE_MOUNT" ]; then
    extra="RequiresMountsFor=$CORE_STORE_MOUNT"$'\n'"BindsTo=$(mount_unit "$CORE_STORE_MOUNT")"$'\n'"After=$(mount_unit "$CORE_STORE_MOUNT")"
    wanted+=" $(mount_unit "$CORE_STORE_MOUNT")"
  fi
  EXTRA=$extra awk '{print} /^ConditionPathExists=/ && ENVIRON["EXTRA"] != "" {print ENVIRON["EXTRA"]}' <<EOF
# The MARS message core (appliance-core) for gale-term, on 127.0.0.1:$CORE_PORT only.
# Written by greybeard-ale scripts/$PROG.sh at $COMMIT.
# $CORE_REMOVE_HINT stops it and removes this file.
# No After, Wants or Requires on ale-scan or ale-engine-link: the core runs without them.
# The station controller (gale-rx) serves STANAG 5066 SIS to one control group: it takes a
# peer only when its control group is, whole, the one systemd gives for the unit its
# gale-rx.conf names (core-unit = $CORE_UNIT_NAME; docs/station-controller.md). So the core
# stays a unit of the system manager under this name, in the unit's own control group:
# never a user unit, and no Delegate or Slice setting here.
# That check guards against mistakes only, as the design says of it. ExecStart below is a
# file $RUSER owns, and core-unit is in a file $RUSER writes, so a program running as
# $RUSER can have itself served: the check is no barrier against the station user's own
# software.
[Unit]
Description=MARS message core (queue, acks, station book, nets, log)
# Never given up on: it is started again every RestartSec for as long as it fails (a store
# that is down), and the launcher refuses at once while a stuck probe of its own still runs.
StartLimitIntervalSec=0
ConditionPathExists=$LIB/appliance-core

[Service]
User=$RUSER
Group=$RGROUP
Environment=HOME=$RHOME LANG=C.UTF-8
ExecStart=$LIB/appliance-core-launch
# After every stop, BindsTo's included: L/core.json no longer says running. Local files only.
ExecStopPost=-$LIB/appliance-core-launch --stopped
NotifyAccess=all
Nice=10
CPUQuota=25%
Restart=on-failure
RestartSec=10
# 78: the launcher refused on the station's identity (mismatch, none, no .db): no retry.
RestartPreventExitStatus=78
# The launcher's own stop takes at most 15 s (TERM, 10 s, KILL, 5 s); 30 s bounds a stop,
# then systemd kills what is left.
TimeoutStopSec=30

[Install]
WantedBy=$wanted
EOF
}
# core_mount_wants: the unit's link in the store mount unit's .wants (WantedBy= it), or
# nothing with no store.
core_mount_wants() {
  [ -z "$CORE_STORE_MOUNT" ] || printf '%s/%s.wants/appliance-core.service\n' "$UNITDIR" "$(mount_unit "$CORE_STORE_MOUNT")"
}

# core_stage: the launcher, the first settings file, into STAGE.
core_stage() {
  core_launch > "$STAGE/appliance-core-launch"
  chmod 755 "$STAGE/appliance-core-launch"
  core_conf_default > "$STAGE/appliance.conf.default"
}

# core_staged_check: the staged appliance-core in INC on HOST runs --check.
core_staged_check() {
  # It runs on HOST's libraries and reads the first settings file. The core says its service
  # tables first ("services: ..." lines, on stderr); those are skipped, and the first line
  # left must be the settings line: an error said first still fails.
  # Its problems (no gale-tx yet, no captures yet) are the launcher's business, not this one's.
  R "cd $(q "$INC") && ./appliance-core --config ./appliance.conf.default --station CHECK --check 2>&1 \
     | grep -v '^services: ' | head -n 1 | grep -q '^appliance-core settings'" \
    || die "the staged appliance-core --check failed on $HOST (staged in $INC; nothing replaced)"
  say "staged copy: appliance-core --check runs"
}

# inc_drop: take the staged core out of INC again, and INC itself when that leaves it empty.
inc_drop() {
  R "for f in ${CORE_FILES[*]}; do rm -f $(q "$INC")/\$f; done; rmdir $(q "$INC") 2>/dev/null; true" || true
}

# core_staged_conf_check: the staged appliance-core in INC must take the station's own
# settings file, DATA/appliance.conf, and not only the first settings file that
# core_staged_check gives it. It is asked as core_old_conf_check asks the installed core:
# --help with --config, which reads the file, opens no port and starts nothing. A key the new
# core dropped makes it refuse the whole file ("config: ..."): its launcher would then never
# start it, at the cost of a stop of the old core, a failed start and a rollback. The run
# stops here, before anything is replaced, and the staged core is taken off HOST again. With
# no settings file yet (a first install) there is nothing to check.
core_staged_conf_check() {
  local out
  out=$(R "conf=$(q "$DATA/appliance.conf"); [ -f \"\$conf\" ] || exit 0
           cd $(q "$INC") || exit 1
           ./appliance-core --config \"\$conf\" --help 2>&1 >/dev/null | grep '^config: ' || true") \
    || die "cannot run the staged appliance-core on $HOST to check $DATA/appliance.conf (staged in $INC; nothing replaced)"
  if [ -n "$out" ]; then
    inc_drop
    die "the new appliance-core refuses $DATA/appliance.conf (${out#config: }): its launcher would not start it. Remove that line, or name a core that takes it (--core-ref), and run again. Nothing was replaced"
  fi
  say "staged copy: appliance-core takes $DATA/appliance.conf"
}

# core_old_conf_check: the installed appliance-core (the one a rollback restarts) must still
# take the station's settings file, DATA/appliance.conf, or the run stops before anything is
# replaced. A key only the new core knows (one that 0fb6c5b added, 2026-11-26) makes the
# old core refuse the whole file ("config: ... isn't a setting"), so a rollback would restart
# a core that cannot start: MIXED STATE, and no core on the station. It asks the old core
# for --help with --config: the core reads the file before its arguments and stops on a bad
# one, and --help reads no data, opens no port and starts nothing. Only a "config:" line
# refuses; with no old core or no settings file there is nothing to check.
core_old_conf_check() {
  local out
  out=$(R "old=$(q "$LIB/appliance-core"); conf=$(q "$DATA/appliance.conf")
           [ -x \"\$old\" ] && [ -f \"\$conf\" ] || exit 0
           \"\$old\" --config \"\$conf\" --help 2>&1 >/dev/null | grep '^config: ' || true") \
    || die "cannot run the installed appliance-core on $HOST to check $DATA/appliance.conf; nothing was replaced"
  [ -z "$out" ] || die "the installed appliance-core refuses $DATA/appliance.conf (${out#config: }): a rollback could not start it; remove that line, or move the setting to this installer, and run again. Nothing was replaced"
}

# core_route_conf_check: with the station controller's link, DATA/appliance.conf may not set
# gale-key-socket or controller-socket (SIS_REFUSED). The launcher refuses such a file and the
# new core would never start, so the run stops here, before anything is replaced.
core_route_conf_check() {
  [ -n "${SIS_ARGS:-}" ] || return 0
  local key
  key=$(R "sed -n -E 's/^[[:space:]]*($SIS_REFUSED)[[:space:]]*=.*/\\1/p' $(q "$DATA/appliance.conf") 2>/dev/null | head -n 1") \
    || die "cannot read $DATA/appliance.conf on $HOST; nothing was replaced"
  [ -z "$key" ] || die "$key is set in $DATA/appliance.conf on $HOST: the core reaches the station controller over SIS, where this installer says, and never gale-key. Remove that line and run again (the launcher would not start the core with it). Nothing was replaced"
}

# ctl_fns: bash functions that read and change the station controller's settings file
# (gale-rx's own gale-rx.conf), for the switch, which runs on HOST by itself, and for this
# installer's own calls there.
#
# Every change is made under a lock: flock on the directory that holds the file, held from
# before the file is read until after the new one is renamed over it. The file is replaced by
# rename, so a lock on the file itself would be on the old copy; the directory stays, and the
# lock leaves no file of its own in it. scripts/install_rx_sched.sh, which writes scu17-serial
# into the same file, takes the same lock with the same wait (tests/test_install_rx_sched.py
# runs the two at once); any other program that rewrites gale-rx.conf has to take it too for
# it to count. CTL_LOCK_WAIT_S (10) is how long the lock is waited for; without it nothing is
# written.
CTL_LOCK_WAIT_S=${GALE_CTL_LOCK_WAIT_S:-10}
ctl_fns() {
  cat <<'EOF'
# ctl_state FILE: what the station controller's settings say of the core's unit, read as
# gale-rx reads them (key = value, # starts a note, the last line of a key wins). One line:
#   nodir       no directory for the file: no controller is installed here
#   absent      no core-unit and no core-cgroup, or no file yet
#   unreadable  the file is there and cannot be read
#   cgroup      core-cgroup is set: systemd is not asked
#   unit NAME   core-unit names NAME
ctl_state() {
  local f=$1
  [ -d "${f%/*}" ] || { echo nodir; return 0; }
  [ -e "$f" ] || { echo absent; return 0; }
  [ -f "$f" ] && [ -r "$f" ] || { echo unreadable; return 0; }
  awk '{ sub(/#.*/, ""); i = index($0, "="); if (!i) next
         k = tolower(substr($0, 1, i - 1)); v = substr($0, i + 1)
         gsub(/^[ \t\r]+|[ \t\r]+$/, "", k); gsub(/^[ \t\r]+|[ \t\r]+$/, "", v)
         if (k == "core-unit") u = v
         if (k == "core-cgroup") c = v }
       END { if (c != "") print "cgroup"; else if (u != "") print "unit " u; else print "absent" }' "$f"
}
# ctl_set FILE UNIT: add the one line "core-unit = UNIT" at the end of FILE when it names no
# core-unit and no core-cgroup (a new file beside it, mode 600, renamed over it; every other
# line kept). The file is read again here, so a line written since the pre-flight is seen.
# Prints what it did: added (to a file that was there), created (the file is this call's), or
# the state that kept it from writing (same, cgroup, nodir, "unit OTHER", unreadable). Fails
# when the file cannot be written, or, saying so, when the lock on its directory is not had
# within WAIT seconds (ctl_lock).
ctl_lock() {  # WAIT: the lock on fd 9, the settings directory; else say why and fail
  flock -w "$1" 9 || { echo "the lock on the settings directory was not had in $1 s: another installer is changing them"; return 1; }
}
ctl_set() {
  local f=$1 unit=$2 wait=${3:-10} st how=added t
  [ -d "${f%/*}" ] || { echo nodir; return 0; }
  (
    ctl_lock "$wait" || exit 1
    st=$(ctl_state "$f")
    case $st in
      absent) ;;
      "unit $unit") echo same; exit 0 ;;
      *) echo "$st"; exit 0 ;;
    esac
    umask 077
    [ -e "$f" ] || how=created
    t=$(mktemp "$f.XXXXXX") || exit 1
    trap 'rm -f "$t"' EXIT
    if [ -e "$f" ]; then
      cat "$f" > "$t" || exit 1
      [ -z "$(tail -c 1 "$t")" ] || echo >> "$t"
    fi
    printf 'core-unit = %s\n' "$unit" >> "$t" && chmod 600 "$t" && mv -f "$t" "$f" || exit 1
    echo "$how"
  ) 9< "${f%/*}"
}
# ctl_unset FILE UNIT HOW: take back what ctl_set did (HOW: added or created). The last line
# that is exactly "core-unit = UNIT" is removed and every other line kept; a file ctl_set
# created, with nothing else in it, is removed. Under the same lock.
ctl_unset() {
  local f=$1 unit=$2 how=$3 wait=${4:-10} t
  [ -e "$f" ] || return 0
  (
    ctl_lock "$wait" > /dev/null || exit 1
    umask 077
    t=$(mktemp "$f.XXXXXX") || exit 1
    trap 'rm -f "$t"' EXIT
    awk -v want="core-unit = $unit" '{ a[NR] = $0; if ($0 == want) last = NR }
         END { for (i = 1; i <= NR; i++) if (i != last) print a[i] }' "$f" > "$t" || exit 1
    if [ "$how" = created ] && [ ! -s "$t" ]; then rm -f "$f" || exit 1
    else chmod 600 "$t" && mv -f "$t" "$f" || exit 1; fi
  ) 9< "${f%/*}"
}
# ctl_forget FILE UNIT: for a UNIT that is removed. When FILE's core-unit is UNIT (ctl_state:
# no core-cgroup, and the last core-unit names it), every line that sets core-unit to UNIT is
# taken out, read as ctl_state reads a line, and every other line kept. Under the same lock.
# Prints "removed" when it did that and nothing when there was nothing to do; fails, saying
# why, when the lock is not had or the file cannot be written.
ctl_forget() {
  local f=$1 unit=$2 wait=${3:-10} t
  [ -f "$f" ] || return 0
  (
    ctl_lock "$wait" || exit 1
    [ "$(ctl_state "$f")" = "unit $unit" ] || exit 0
    umask 077
    t=$(mktemp "$f.XXXXXX") || { echo "no temporary file beside it"; exit 1; }
    trap 'rm -f "$t"' EXIT
    awk -v want="$unit" '{ s = $0; sub(/#.*/, "", s); i = index(s, "=")
           if (i) { k = tolower(substr(s, 1, i - 1)); v = substr(s, i + 1)
                    gsub(/^[ \t\r]+|[ \t\r]+$/, "", k); gsub(/^[ \t\r]+|[ \t\r]+$/, "", v)
                    if (k == "core-unit" && v == want) next }
           print }' "$f" > "$t" && chmod 600 "$t" && mv -f "$t" "$f" || { echo "it cannot be written"; exit 1; }
    echo removed
  ) 9< "${f%/*}"
}
EOF
}

# controller_check: what the station controller's settings (CTL_CONF, gale-rx's own
# gale-rx.conf) say of the core's unit, in CTL_STATE; only with the controller's link.
# The controller serves SIS to one control group: the one systemd gives for its core-unit
# (tools/gale_rx.py core_cgroup, tools/sis.py unit_cgroup), or its core-cgroup when that is
# set. The file is read on HOST by ctl_state (ctl_fns):
#   nodir    no directory for the file: no controller is installed here
#   absent   no core-unit and no core-cgroup (or no file yet): core-unit is set once the new
#            core is active (ctl_set, in the switch)
#   same     core-unit names this core's unit
#   cgroup   core-cgroup is set: systemd is not asked, and the file is left as it is
# Another core-unit would have the controller refuse this core on every SIS socket: the run
# stops, before anything is replaced, and the file is not overwritten.
controller_check() {
  CTL_STATE=
  [ -n "${SIS_ARGS:-}" ] || return 0
  CTL_STATE=$( { ctl_fns; echo 'ctl_state "$1"'; } | R "bash -s -- $(q "$CTL_CONF")") \
    || die "cannot read $CTL_CONF on $HOST; nothing was replaced"
  case $CTL_STATE in
    nodir|absent|cgroup) ;;
    "unit $CORE_UNIT_NAME") CTL_STATE=same ;;
    "unit "*) CTL_STATE=${CTL_STATE#unit }
              die "$CTL_CONF on $HOST names another core-unit (${CTL_STATE:0:64}), not $CORE_UNIT_NAME: the station controller would refuse this core on SIS. The file is not overwritten: correct that line and run again. Nothing was replaced" ;;
    *) die "cannot read $CTL_CONF on $HOST (${CTL_STATE:-no answer}); nothing was replaced" ;;
  esac
}

# controller_note: what controller_check found, said before anything is replaced. Nothing is
# written here: with CTL_STATE absent, core-unit goes into CTL_CONF only once the new core is
# active (ctl_set), so a core that never starts leaves the controller's settings as they were.
controller_note() {
  case ${CTL_STATE:-} in
    "") ;;
    nodir) say "note: no station controller's settings on $HOST (no ${CTL_CONF%/*}): once gale-rx is installed, its gale-rx.conf needs core-unit = $CORE_UNIT_NAME before it serves SIS to this core" ;;
    cgroup) say "$CTL_CONF sets core-cgroup: the station controller serves SIS to that control group and does not ask systemd; left as it is" ;;
    same) say "$CTL_CONF already names $CORE_UNIT_NAME (core-unit): the station controller serves SIS to this core's unit" ;;
    absent) say "$CTL_CONF names no core-unit: core-unit = $CORE_UNIT_NAME is added once the new core is active" ;;
  esac
}

# controller_set: for an installer with no switch (core_install, below): with CTL_STATE
# absent, add core-unit to CTL_CONF now, the new core being active (ctl_set, on HOST).
# install_core.sh does the same inside its switch, which can also take the line out again.
controller_set() {
  [ "${CTL_STATE:-}" = absent ] || return 0
  local how
  how=$( { ctl_fns; echo 'ctl_set "$1" "$2" "$3"'; } | R "bash -s -- $(q "$CTL_CONF") $(q "$CORE_UNIT_NAME") $(q "$CTL_LOCK_WAIT_S")") \
    || core_fail "cannot set core-unit in $CTL_CONF${how:+: $how}"
  case $how in
    added|created) say "set core-unit = $CORE_UNIT_NAME in $CTL_CONF: the station controller serves SIS to this core's unit. gale-rx reads it at its next start (this installer does not restart gale-rx)" ;;
    same) say "$CTL_CONF already names $CORE_UNIT_NAME (core-unit), written since this run began; left as it is" ;;
    cgroup) say "$CTL_CONF sets core-cgroup now, written since this run began; left as it is" ;;
    nodir) say "note: the station controller's settings directory ${CTL_CONF%/*} is gone; core-unit is not set" ;;
    *) core_fail "$CTL_CONF names another core-unit now, or cannot be read (${how:-no answer})" ;;
  esac
}

# controller_forget: after the core's unit is removed (--remove; install_gale_term.sh
# --remove-core and --uninstall), the station controller's settings no longer name it. With
# core-unit left naming a unit the system manager does not have, the controller would look for
# a user unit of that name at its next start (tools/sis.py unit_cgroup), and any process of the
# station user can start one: the same state a rolled-back first install is kept out of. So
# core-unit = appliance-core.service is taken out of CTL_CONF (ctl_forget, on HOST, under the
# lock), every other line kept. Settings that name another core-unit or set core-cgroup, and a
# host with no controller, are left as they are. The next install adds the line again. When
# the line cannot be taken out the run fails and says so: the unit is removed all the same.
controller_forget() {
  local how
  how=$( { ctl_fns; echo 'ctl_forget "$1" "$2" "$3"'; } | R "bash -s -- $(q "$CTL_CONF") $(q "$CORE_UNIT_NAME") $(q "$CTL_LOCK_WAIT_S")") \
    || die "appliance-core's unit is removed from $HOST, but core-unit = $CORE_UNIT_NAME could not be taken out of $CTL_CONF (${how:-no answer}). With no system unit of that name the station controller would serve SIS to a user unit of it: remove that line by hand"
  [ "$how" != removed ] \
    || say "took core-unit = $CORE_UNIT_NAME out of $CTL_CONF: the unit is gone, and the station controller is not left naming it (gale-rx reads the file at its next start; the next install adds the line again)"
}

# core_link: how a message leaves the core built in STAGE, and the refusals that go with that
# route. One function for scripts/install_core.sh and scripts/install_gale_term.sh --core, so
# that the two cannot disagree: run one after the other, they start the same core on the same
# route. It reads only what is on HOST already, so it runs before anything is copied there.
#
# The route (roadmap greybeard-ale #18, decision D11, "lean SIS now"; the core's docs/api.md,
# "Keying"; docs/station-controller.md): a core that has the link (its --help lists
# --controller-sis-dir) hands each frame to the station controller over STANAG 5066 SIS, one
# Unix socket per service, CTL_DIR/sis-<service>.sock, and reads the controller's status on
# CTL_DIR/control.sock (grant and revoke go there too). The service is the socket; nothing is
# added to SIS. Such a core runs no gale-tx and is given no gale-key socket: the old path from
# the core to gale-key retires. A core from before the link is started as it was, with gale-tx.
#
# With NO_CONTROLLER (--no-controller) a core that has the link is not given it: the core's
# docs/api.md keeps link = burst, with no controller, for practice and test stands.
#
# It sets CORE_HELP (the built core's --help), SIS_ARGS (the launcher's link arguments, or
# empty) and CTL_STATE (controller_check), and stops the run on core_old_conf_check,
# core_route_conf_check or controller_check.
core_link() {
  CORE_HELP=$("$STAGE/appliance-core" --help 2>/dev/null || true)
  SIS_ARGS=
  if grep -q -- '--controller-sis-dir' <<< "$CORE_HELP" && [ -n "${NO_CONTROLLER:-}" ]; then
    say "--no-controller: the core at $CORE_COMMIT has the station controller's link and is not given it. It keeps the burst path (gale-tx's burst WAVs in its outbox), for a practice or test stand: nothing it sends reaches a station controller, and the controller's settings are left alone"
  elif grep -q -- '--controller-sis-dir' <<< "$CORE_HELP"; then
    SIS_ARGS="--link controller --controller-socket $(q "$CTL_DIR/control.sock") --controller-sis-dir $(q "$CTL_DIR")"
    say "the core reaches the station controller over SIS: ${CTL_DIR#"$ROOT"}/sis-<service>.sock, with its status on ${CTL_DIR#"$ROOT"}/control.sock; it runs no gale-tx and never asks gale-key"
  else
    say "note: the core at $CORE_COMMIT has no link to the station controller (--controller-sis-dir): it writes gale-tx's burst WAVs to its outbox, as before"
  fi
  core_old_conf_check
  core_route_conf_check
  controller_check
}

# core_deployed_record: the text of LIB/appliance-core.DEPLOYED, which both installers write:
# this repo's commit, then core= the commit the core was built from, or for a one-commit export
# the commit it was exported from (core_source; install_gale_term.sh runs no core_source and
# records the commit built), with core-export= the export's own last (core_ref_installed reads
# it), then when, then sha256= of the appliance-core binary it describes (the one in STAGE,
# which is the one copied). The record is written last, so a run that dies after the new
# binary is in place leaves the old record: its sha256 is then not the binary's, and
# core_ref_installed refuses to take its commit.
core_deployed_record() {
  local sum
  sum=$(sha256sum < "$STAGE/appliance-core") || die "cannot take the sha256 of $STAGE/appliance-core"
  printf '%s\ncore=%s\ninstalled=%s\nsha256=%s\n' "$COMMIT" "${CORE_SOURCE:-$CORE_COMMIT}" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${sum%% *}"
  [ -z "${CORE_EXPORT:-}" ] || printf 'core-export=%s\n' "$CORE_EXPORT"
}

# send_path_note: the last line of a run that went well and yet left the station unable to
# send. With the controller's link the core's only way out is the station controller, and:
#   CTL_STATE absent  this run added core-unit; gale-rx reads its settings only at its start,
#                     and until then says "no core-unit is set: every SIS client is refused"
#   CTL_STATE nodir   there is no controller on HOST
# Nothing is said for same or cgroup (the settings named the core before this run), or for a
# core on the burst path. This installer never restarts gale-rx.
send_path_note() {
  case ${CTL_STATE:-} in
    absent) say "SEND PATH NOT LIVE until gale-rx is restarted: this run added core-unit to $CTL_CONF, and gale-rx reads its settings only when it starts. Until then the station controller refuses the core on every SIS socket, and no message leaves $HOST" ;;
    nodir) say "SEND PATH NOT LIVE until gale-rx is restarted: $HOST has no station controller (no ${CTL_CONF%/*}), and this core sends only through one. Install gale-rx, put core-unit = $CORE_UNIT_NAME in its gale-rx.conf and restart it: until then no message leaves $HOST. On a practice or test stand that is to have no controller, --no-controller keeps the burst path" ;;
  esac
}

core_fail() {
  if [ -z "$NO_SYSTEMCTL" ]; then
    echo "$PROG: the last 20 lines of appliance-core's journal on $HOST:" >&2
    R "$SUDO journalctl -u appliance-core.service -n 20 --no-pager" >&2 || true
    # Not left restarting every 10 s: stopped and disabled, its files left in place.
    if R "$SUDO systemctl stop appliance-core.service; $SUDO systemctl disable -q appliance-core.service"; then
      echo "$PROG: stopped and disabled appliance-core; its files stay" >&2
    else
      echo "$PROG: could not stop and disable appliance-core on $HOST" >&2
    fi
  fi
  die "appliance-core on $HOST: $1. $CORE_FAIL_NOTE"
}

# core_listening PORT: something listens on PORT on HOST within CORE_WAIT_S seconds (ss, as
# the port check reads it; no /dev/tcp, so any login shell will do).
core_listening() {
  R "for i in \$(seq 1 $((CORE_WAIT_S * 2))); do ss -Hltn 'sport = :$1' 2>/dev/null | grep -q . && exit 0; sleep 0.5; done; exit 1"
}

# core_install: the core's files from INC, its unit, restart and answer (or core_fail); then,
# the core being active, the station controller's core-unit (controller_set) and the DEPLOYED
# record. For install_gale_term.sh; install_core.sh does the same steps in its switch.
core_install() {
  R "set -e; inc=$(q "$INC"); lib=$(q "$LIB"); mkdir -p \"\$lib\"
     for f in ${CORE_FILES[*]}; do install -m 755 \"\$inc/\$f\" \"\$lib/\$f.new\"; mv -f \"\$lib/\$f.new\" \"\$lib/\$f\"; rm -f \"\$inc/\$f\"; done
     chmod 644 \"\$lib/appliance.conf.default\"" \
    || core_fail "cannot put the core's files in $LIB"
  local mw mwl=true
  mw=$(core_mount_wants)
  [ -z "$mw" ] || mwl="$SUDO mkdir -p $(q "${mw%/*}") && $SUDO ln -sfn ../appliance-core.service $(q "$mw")"
  core_unit | R "$SUDO mkdir -p $(q "$UNITDIR/multi-user.target.wants") && \
                 $SUDO tee $(q "$CORE_UNIT.new") >/dev/null && $SUDO chmod 644 $(q "$CORE_UNIT.new") && \
                 $SUDO mv -f $(q "$CORE_UNIT.new") $(q "$CORE_UNIT") && \
                 $SUDO ln -sfn ../appliance-core.service $(q "$CORE_WANTS") && $mwl" \
    || core_fail "cannot write $CORE_UNIT"
  say "installed appliance-core at $CORE_COMMIT in $LIB; wrote $CORE_UNIT (enabled: multi-user.target.wants)"
  if [ -n "$NO_SYSTEMCTL" ]; then
    say "--no-systemctl: daemon-reload, restart appliance-core and its checks skipped"
  else
    R "$SUDO systemctl daemon-reload && $SUDO systemctl restart appliance-core.service" \
      || core_fail "the restart failed"
    local port
    for port in $CORE_PORT ${WEB_PORT:-}; do
      core_listening "$port" || core_fail "nothing listened on 127.0.0.1:$port within $CORE_WAIT_S s"
    done
    R "systemctl is-active appliance-core.service >/dev/null" || core_fail "the unit is not active"
    say "appliance-core: active, answering on 127.0.0.1:$CORE_PORT; $(R 'systemctl show -p StatusText --value appliance-core.service' || true)"
  fi
  controller_set
  core_deployed_record | R "cat > $(q "$LIB/appliance-core.DEPLOYED.new") && mv -fT $(q "$LIB/appliance-core.DEPLOYED.new") $(q "$LIB/appliance-core.DEPLOYED")" \
    || core_fail "cannot write $LIB/appliance-core.DEPLOYED"
}

# service_words: one line "SERVICE REL" for each service that has a table: REL is where the
# service's words are kept below the station's directory on the store, the table's
# data.word_log with its leading "<terminal>/" taken off (docs/services.md). Which services
# there are, and where each keeps its words, is the tables' to say and never this script's:
# they are read through the one loader, tools/services.py, from a private copy (the loader
# takes only files and a directory that no one else can write). The tables are this checkout's
# public ones, plans/services, or those in GALE_SERVICE_TABLES (the tests). A table the loader
# refuses gives a line "! WHY" instead (its file and the loader's reason, never a value), and
# a place that is not a plain relative path gives none.
service_words() {
  local src=${GALE_SERVICE_TABLES:-$REPO/plans/services} d=$BUILD/tables f
  mkdir -p "$d" && chmod 700 "$d" || return 1
  for f in "$d"/*.json; do [ ! -e "$f" ] || rm -f "$f" || return 1; done
  for f in "$src"/*.json; do
    [ ! -f "$f" ] || install -m 644 "$f" "$d/" || return 1
  done
  python3 -I -c 'import re, sys
sys.path.insert(0, sys.argv[1])
import services
tables = services.load_all(sys.argv[2], owner_uid=int(sys.argv[3]), caller="install_core", quiet=True)
for name, why in services.refused():
    print("! service table %s refused: %s" % (name, why))
head = "<terminal>/"
for name in sorted(tables):
    place = tables[name]["data"]["word_log"]
    rel = place[len(head):] if place.startswith(head) else ""
    if re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*(/[A-Za-z0-9_-][A-Za-z0-9_.-]*)*", rel):
        print(name, rel)' "$REPO/tools" "$d" "$(id -u)"
}

# ---- sourced: the functions above only ----------------------------------------------
[[ "${BASH_SOURCE[0]}" == "$0" ]] || return 0

# ---- scripts/install_core.sh HOST ----------------------------------------------------
PROG=install_core
usage() { sed -n '3,/^set -euo/{/^set -euo/d;s/^# \{0,1\}//;p}' "$0"; }
# core_commit: CORE_COMMIT, the commit CORE_REF names in the --core checkout, or the run stops.
core_commit() {
  CORE_COMMIT=$(git -C "$CORE_DIR" rev-parse --verify -q "$CORE_REF^{commit}") \
    || { echo "--core: no commit $CORE_REF in $CORE_DIR" >&2; exit 2; }
}
# core_source: CORE_SOURCE, the commit the core is recorded by (core= in the DEPLOYED record), and
# CORE_EXPORT. A commit with no parent whose message has a Source-Commit: trailer of 40 hex digits
# is a one-commit export of that commit: CORE_SOURCE is the trailer's, CORE_EXPORT the export's own.
# Any other commit is its own source, with no CORE_EXPORT.
core_source() {
  local src
  CORE_SOURCE=$CORE_COMMIT CORE_EXPORT=
  ! git -C "$CORE_DIR" rev-parse --verify -q "$CORE_COMMIT^1" >/dev/null || return 0
  src=$(git -C "$CORE_DIR" log -1 --format='%(trailers:key=Source-Commit,valueonly,separator=%x20)' "$CORE_COMMIT" | tr -d '[:space:]')
  [[ $src =~ ^[0-9a-f]{40}$ ]] || return 0
  CORE_SOURCE=$src CORE_EXPORT=$CORE_COMMIT
  say "the core at $CORE_COMMIT is a one-commit export of $CORE_SOURCE (its Source-Commit: trailer): recorded as core=$CORE_SOURCE, core-export=$CORE_COMMIT"
}
# core_ref_installed: with no --core-ref, CORE_REF is the commit the core installed on HOST was
# built from: the core= line of LIB/appliance-core.DEPLOYED, which every install here writes.
# So a run without --core-ref puts the same core back and can never put an older one in its
# place. This script keeps no commit of its own as a default: the one it had went stale, and an
# install without --core-ref would have downgraded the station (greybeard-ale#19). With no
# record, or one whose core= is not a commit's name (7 to 40 hex digits), there is nothing to
# keep and the run is refused.
# The record must be the installed binary's own: its sha256= line is the sha256 of
# LIB/appliance-core as it is on HOST now. The record is written last, so a run that died
# after the new binary was put in place left the old commit's record beside the new binary,
# and taking that commit would be the downgrade again. A record that does not match, or one
# with no sha256 (written before the record carried one), is refused the same way.
core_ref_installed() {
  local rec want have
  rec=$(R "f=$(q "$LIB/appliance-core.DEPLOYED"); [ -f \"\$f\" ] || exit 0
           printf 'core=%s\n' \"\$(sed -n 's/^core=//p' \"\$f\" | head -n 1)\"
           printf 'export=%s\n' \"\$(sed -n 's/^core-export=//p' \"\$f\" | head -n 1)\"
           printf 'want=%s\n' \"\$(sed -n 's/^sha256=//p' \"\$f\" | head -n 1)\"
           printf 'have=%s\n' \"\$(sha256sum < $(q "$LIB/appliance-core") 2>/dev/null | cut -d' ' -f1)\"") \
    || die "cannot read $LIB/appliance-core.DEPLOYED on $HOST; nothing was changed"
  CORE_REF=$(sed -n 's/^core=//p' <<< "$rec")
  # A core installed from an export records the commit it came from, and the export's own: in an
  # export checkout (which lacks the source commit) the export's is the one to build.
  local exp
  exp=$(sed -n 's/^export=//p' <<< "$rec")
  if [[ $exp =~ ^[0-9a-f]{40}$ ]] && ! git -C "$CORE_DIR" rev-parse --verify -q "$CORE_REF^{commit}" >/dev/null \
     && git -C "$CORE_DIR" rev-parse --verify -q "$exp^{commit}" >/dev/null; then
    CORE_REF=$exp
  fi
  if ! [[ $CORE_REF =~ ^[0-9a-f]{7,40}$ ]]; then
    echo "--core-ref REF is needed: $HOST has no installed core whose commit could be kept (no core= commit in $LIB/appliance-core.DEPLOYED), and this installer has no default commit; nothing was changed" >&2
    exit 2
  fi
  core_commit
  want=$(sed -n 's/^want=//p' <<< "$rec") have=$(sed -n 's/^have=//p' <<< "$rec")
  if ! [[ $want =~ ^[0-9a-f]{64}$ ]]; then
    echo "--core-ref REF is needed: $LIB/appliance-core.DEPLOYED on $HOST carries no sha256 of the core it describes (it was written before the record carried one), so it cannot be told whether it is the record of the appliance-core installed there now; nothing was changed" >&2
    exit 2
  fi
  if [ "$want" != "$have" ]; then
    echo "--core-ref REF is needed: the appliance-core installed on $HOST is not the one $LIB/appliance-core.DEPLOYED records (the sha256 differs: an install that died after the new core was put in place, or a core put there by hand), so the commit to keep cannot be told; nothing was changed" >&2
    exit 2
  fi
  say "no --core-ref: building the commit the installed core was built from, $CORE_REF"
}
HOST= ROOT= LOCAL= NO_SYSTEMCTL= CORE_DIR= CORE_REF= CORE_COMMIT= CORE_SOURCE= CORE_EXPORT= CORE_PORT=4100 OWN_ADDR= OWN_SET= REMOVE=
NO_CONTROLLER=
OPT_CTL_DIR=$CTL_DIR_DEF OPT_CTL_CONF=$CTL_CONF_DEF
OPT_DIR='~/greybeard-ale/local' OPT_CONTROL= WEB_PORT=4101 WEB_ROOT=/opt/gale/web NO_STORE= NEW_STATION= FORCE_NO_STORE=
CORE_ID_GUARD=1  # this installer's launcher starts the core only on its station's own identity
STORE_MOUNT_DEF=/srv/greybeard-store
STORE=
BUILD=$HOME/.cache/greybeard-ale/core-build
while [ $# -gt 0 ]; do
  case $1 in
    -h|--help) usage; exit 0 ;;
    --core) CORE_DIR=$2; shift 2 ;;
    --core-ref) CORE_REF=$2; shift 2 ;;
    --dir) OPT_DIR=$2; shift 2 ;;
    --core-port) CORE_PORT=$2; shift 2 ;;
    --web-port) WEB_PORT=$2; shift 2 ;;
    --web-root) WEB_ROOT=$2; shift 2 ;;
    --no-web) WEB_PORT=; shift ;;
    --control) OPT_CONTROL=$2; shift 2 ;;
    --controller-dir) OPT_CTL_DIR=$2; shift 2 ;;
    --controller-conf) OPT_CTL_CONF=$2; shift 2 ;;
    --no-controller) NO_CONTROLLER=1; shift ;;
    --own-address) OWN_ADDR=$2; OWN_SET=1; shift 2 ;;
    --store) STORE=$2; shift 2 ;;
    --no-store) NO_STORE=1; shift ;;
    --new-station) NEW_STATION=1; shift ;;
    --force-no-store) FORCE_NO_STORE=1; shift ;;
    --build-dir) BUILD=$2; shift 2 ;;
    --remove) REMOVE=1; shift ;;
    --root) ROOT=$2; shift 2 ;;
    --no-systemctl) NO_SYSTEMCTL=1; shift ;;
    --local) LOCAL=1; shift ;;
    -*) echo "unknown option $1 (see --help)" >&2; exit 2 ;;
    *) [ -z "$HOST" ] || { echo "one HOST only" >&2; exit 2; }; HOST=$1; shift ;;
  esac
done
[ -n "$HOST" ] || { echo "usage: install_core.sh HOST --core DIR [options] (see --help)" >&2; exit 2; }
[ -z "$LOCAL" ] || [ -n "$ROOT" ] || { echo "--local needs --root" >&2; exit 2; }
if [ -n "$ROOT" ]; then
  case $ROOT in /*) ;; *) echo "--root must be absolute" >&2; exit 2 ;; esac
  ROOT=${ROOT%/}
fi
if [ -z "$STORE" ]; then
  station=${HOST##*@}
  [[ $station =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ ]] || { echo "give --store DIR for this host" >&2; exit 2; }
  STORE=$STORE_MOUNT_DEF/greybeard-ale/$station
fi
case $STORE in /*) ;; *) echo "--store must be absolute" >&2; exit 2 ;; esac
case $OPT_CTL_DIR in /*) ;; *) echo "--controller-dir must be absolute" >&2; exit 2 ;; esac
OPT_CTL_DIR=${OPT_CTL_DIR%/}
case $OPT_CTL_CONF in /*|"~/"*) ;; *) echo "--controller-conf must be absolute, or start with ~/" >&2; exit 2 ;; esac
STORE=${STORE%/}
if [ -n "$REMOVE" ]; then
  [ -z "$CORE_DIR$OWN_SET$NEW_STATION$NO_CONTROLLER" ] || { echo "--core, --own-address, --new-station and --no-controller are for an install, not --remove" >&2; exit 2; }
else
  [ -n "$CORE_DIR" ] || { echo "--core DIR: the phoenix_nest_mars checkout to build (see --help)" >&2; exit 2; }
  [ -f "$CORE_DIR/src/appliance-core/CMakeLists.txt" ] \
    || { echo "--core: no src/appliance-core in $CORE_DIR (a phoenix_nest_mars checkout)" >&2; exit 2; }
  # Without --core-ref the commit is read from HOST, below (core_ref_installed).
  [ -z "$CORE_REF" ] || core_commit
fi
if [ -n "$OWN_SET" ]; then
  # The core's station rule, as tools/gale_msg.py is_station checks it.
  (LC_ALL=C; [[ $OWN_ADDR =~ ^[A-Z0-9-]{1,16}$ ]]) \
    || { echo "--own-address must be an ALE address: A-Z, 0-9 and -, 1 to 16 characters" >&2; exit 2; }
fi
for p in "$CORE_PORT" "$WEB_PORT"; do
  case $p in *[!0-9]*) echo "--core-port and --web-port must be numbers" >&2; exit 2 ;; esac
done
[ -z "$WEB_PORT" ] || [ "$WEB_PORT" != "$CORE_PORT" ] || { echo "--web-port must not be --core-port" >&2; exit 2; }
[ -z "$WEB_PORT" ] || case $WEB_ROOT in /*) ;; *) echo "--web-root must be absolute" >&2; exit 2 ;; esac

REPO=$(cd "$(dirname "$0")/.." && pwd)
host_facts
[ -n "$OPT_CONTROL" ] || OPT_CONTROL=/run/user/$RUID/ale-scan.sock
BIN=$(hp '~/.local/bin')
LIB=$(hp '~/.local/lib/greybeard-ale')
PREV=$LIB/prev
UNITDIR=$ROOT/etc/systemd/system
CORE_UNIT=$UNITDIR/appliance-core.service
CORE_WANTS=$UNITDIR/multi-user.target.wants/appliance-core.service
DATA=$(hp "$OPT_DIR")
CTL_DIR=$(hp "$OPT_CTL_DIR")
CTL_CONF=$(hp "$OPT_CTL_CONF")
if [ -n "$ROOT" ]; then SUDO=; else SUDO='sudo -n'; fi
CORE_WAIT_S=${GALE_CORE_WAIT_S:-20}
case $CORE_WAIT_S in ''|*[!0-9]*) die "GALE_CORE_WAIT_S must be a number of seconds" ;; esac
SWITCH_DEADLINE_S=${GALE_SWITCH_DEADLINE_S:-1800}
case $SWITCH_DEADLINE_S in ''|*[!0-9]*) die "GALE_SWITCH_DEADLINE_S must be a number of seconds" ;; esac
case $CTL_LOCK_WAIT_S in ''|*[!0-9]*) die "GALE_CTL_LOCK_WAIT_S must be a number of seconds" ;; esac
CORE_REMOVE_HINT="install_core.sh HOST --remove"

if [ -n "$REMOVE" ]; then
  CORE_STORE_MOUNT=$(hp "$STORE_MOUNT_DEF")  # its link too, when there is one
  if R "test -f $(q "$CORE_UNIT")"; then
    BK=$(backup "$CORE_UNIT")
    [ -z "$BK" ] || say "backed up to $BK"
    remove_core_unit
    if [ -z "$NO_SYSTEMCTL" ]; then R "$SUDO systemctl daemon-reload" || die "daemon-reload failed on $HOST"; fi
  else
    say "no appliance-core unit at $CORE_UNIT"
  fi
  controller_forget
  exit 0
fi

[ -n "$CORE_REF" ] || core_ref_installed
core_source
if [ -n "$SUDO" ]; then
  R 'sudo -n true' 2>/dev/null || die "sudo -n does not work for $RUSER on $HOST; nothing was changed"
fi

# ---- the old core's data, and the move to the store ------------------------------------
# installed_db: the --db-dir of the core installed now, from its launcher (DB=, or L= plus
# /core for a launcher from before DB=); nothing when there is none.
installed_db() {
  R "f=$(q "$LIB/appliance-core-launch"); [ -f \"\$f\" ] || exit 0
     d=\$(sed -n 's/^DB=//p' \"\$f\" | head -n 1); l=\$(sed -n 's/^L=//p' \"\$f\" | head -n 1)
     if [ -n \"\$d\" ]; then printf '%s\n' \"\$d\"; elif [ -n \"\$l\" ]; then printf '%s/core\n' \"\$l\"; fi" \
    | sed "s/^'\(.*\)'\$/\1/"
}
# running_db: the --db-dir of the core running now: systemd's MainPID, or its child (a
# launcher that watches the store runs the core as its child); nothing when none runs (no
# MainPID, or a launcher waiting in "no station" with sleep). "?" when an appliance-core
# process runs there but its --db-dir cannot be read: the caller refuses.
running_db() {
  [ -z "$NO_SYSTEMCTL" ] || return 0
  R "m=\$(systemctl show -p MainPID --value appliance-core.service 2>/dev/null)
     [ -n \"\$m\" ] && [ \"\$m\" != 0 ] || exit 0
     core=
     for p in \$m \$(pgrep -P \$m 2>/dev/null); do
       [ -r /proc/\$p/cmdline ] || continue
       d=\$(tr '\0' '\n' < /proc/\$p/cmdline | awk 'x {print; exit} \$0 == \"--db-dir\" {x = 1}')
       [ -z \"\$d\" ] || { printf '%s\n' \"\$d\"; exit 0; }
       [ \"\$(cat /proc/\$p/comm 2>/dev/null)\" != appliance-core ] || core=1
     done
     [ -z \"\$core\" ] || echo '?'"
}
# id_state OLD NEW: the station identity (the one *.id file) in each, compared by name and
# checksum on HOST; prints a word only, never a name or a key:
#   none     OLD holds no file: nothing to move
#   noid     OLD holds files but not exactly one *.id: its identity cannot be told
#   copy     NEW is absent or empty
#   same     NEW holds the same *.id (name and checksum)
#   partial  NEW holds no *.id, and its files are a strict subset of OLD's by name (rsync's
#            own temporary .NAME.XXXXXX files left aside): an interrupted copy
#   other    NEW holds another identity, or files that are not part of OLD
id_state() {
  R "old=$(q "$1"); new=$(q "$2")
     ids() { find \"\$1\" -maxdepth 1 -type f -name '*.id' 2>/dev/null; }
     one() { [ \"\$(ids \"\$1\" | wc -l)\" = 1 ]; }
     key() { f=\$(ids \"\$1\"); printf '%s ' \"\${f##*/}\"; sha256sum < \"\$f\"; }
     names() { (cd \"\$1\" && find . -type f | grep -Ev '/\\.[^/]+\\.[A-Za-z0-9]{6}\$' | LC_ALL=C sort); }
     [ -n \"\$(find \"\$old\" -type f 2>/dev/null | head -n 1)\" ] || { echo none; exit; }
     one \"\$old\" || { echo noid; exit; }
     [ -n \"\$(find \"\$new\" -mindepth 1 2>/dev/null | head -n 1)\" ] || { echo copy; exit; }
     if one \"\$new\"; then [ \"\$(key \"\$old\")\" = \"\$(key \"\$new\")\" ] && echo same || echo other; exit; fi
     [ -z \"\$(ids \"\$new\")\" ] || { echo other; exit; }
     t=\$(mktemp -d) || exit 1
     names \"\$old\" > \"\$t/old\"; names \"\$new\" > \"\$t/new\"
     if [ -z \"\$(LC_ALL=C comm -13 \"\$t/old\" \"\$t/new\")\" ] && [ \"\$(wc -l < \"\$t/new\")\" -lt \"\$(wc -l < \"\$t/old\")\" ]; then
       echo partial; else echo other; fi
     rm -f \"\$t/old\" \"\$t/new\"; rmdir \"\$t\""
}

# ---- the switch: one script on HOST, with its own rollback ------------------------------
# Stopping the old core, moving its data, installing and starting the new core, and rolling
# all of it back, run as one script on HOST (setsid nohup: no tie to this ssh link) with its
# own EXIT trap. A link that drops or stalls changes nothing there: the switch finishes, or
# rolls back, by itself. This side only reads its status file and log.
# It needs a login session that may leave a process behind when it ends (logind's
# KillUserProcesses=no, the Ubuntu and Mint default).
switch_script() {
  local f files=
  for f in "${CORE_FILES[@]}"; do files+=" $(q "$f")"; done
  cat <<EOF
#!/bin/bash
# The core's switch on this host, written by greybeard-ale scripts/install_core.sh at $COMMIT.
OLD_DB=$(q "$OLD_DB")
NEW_DB=$(q "$CORE_DB")
MOVE=$(q "$MOVE")
LIB=$(q "$LIB")
INC=$(q "$INC")
BK=$(q "$BK")
UNIT=$(q "$CORE_UNIT")
WANTS=$(q "$CORE_WANTS")
UNITDIR=$(q "$UNITDIR")
SUDO=$(q "$SUDO")
NO_SYSTEMCTL=$(q "$NO_SYSTEMCTL")
OLD_ACTIVE=$(q "$OLD_ACTIVE")
OLD_WANTS=$(q "$OLD_WANTS")
MWANTS=$(q "$(core_mount_wants)")
OLD_MWANTS=$(q "$OLD_MWANTS")
NEW_STATION=$(q "$NEW_STATION")
PERMIT=$(q "$DATA/new-station")
STATION=$(q "$STATION")
RUN=$(q "$SWITCH_RUN")
OLD_PORT=$(q "$CORE_PORT_OLD")
PORTS=$(q "$CORE_PORT ${WEB_PORT:-}")
WAIT_S=$(q "$CORE_WAIT_S")
STATUS=$(q "$SWITCH_STATUS")
CTL_CONF=$(q "$CTL_CONF")
CTL_UNIT=$(q "$CORE_UNIT_NAME")
CTL_SET=$(q "$([ "${CTL_STATE:-}" != absent ] || echo 1)")
CTL_LOCK_WAIT_S=$(q "$CTL_LOCK_WAIT_S")
CORE_FILES=($files)
EOF
  ctl_fns
  cat <<'EOF'
set -u
STEP="start" DONE= STARTED_NEW= CTL_HOW=
say() { echo "$*"; }
finish() { printf '%s\n' "$1" > "$STATUS.new" && mv -f "$STATUS.new" "$STATUS"; }
sysd() { [ -n "$NO_SYSTEMCTL" ] || $SUDO systemctl "$@"; }
listening() {  # PORT within WAIT_S seconds (ss, no /dev/tcp)
  [ -z "$NO_SYSTEMCTL" ] || return 0
  local i
  for i in $(seq 1 $((WAIT_S * 2))); do ss -Hltn "sport = :$1" 2>/dev/null | grep -q . && return 0; sleep 0.5; done
  return 1
}
fail() { say "failed: $STEP${1:+ ($1)}"; exit 1; }
sums() { (cd "$1" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum | sha256sum); }
idkey() { local f; f=$(find "$1" -maxdepth 1 -type f -name '*.id'); [ "$(printf '%s\n' "$f" | grep -c .)" = 1 ] || return 1
          printf '%s ' "${f##*/}"; sha256sum < "$f"; }

mixed() {  # STEP: MIXED STATE at that rollback step; nothing after it is done
  say "MIXED STATE: the rollback stopped at: $1. Nothing after that step was done (no copy set aside, no core started). Check appliance-core on this host by hand"
  finish "mixed: $1"
  exit 2
}
# The rollback, one step at a time, each checked before the next runs; the first that fails
# is MIXED STATE (mixed), and nothing after it is done:
#   stop the core; put prev/ back (binary, launcher, settings default, unit, its links as
#   they were); take back the new-station permit; take the core-unit line this run added out
#   of the station controller's settings again; set aside a store copy the new core may have
#   written; daemon-reload; restart the old core when it ran before.
rollback() {
  local f aside
  # It always finishes and writes its status: HUP, TERM and INT are ignored from here.
  trap '' HUP TERM INT
  say "rolling back to the core that was there before (failed at: $STEP)"
  if [ -z "$NO_SYSTEMCTL" ]; then
    # A unit systemd has not loaded counts as stopped; a failed stop of a loaded one is MIXED.
    if ! $SUDO systemctl stop appliance-core.service >/dev/null 2>&1 \
       && [ "$(systemctl show -p LoadState --value appliance-core.service 2>/dev/null)" = loaded ]; then
      mixed "stop the new core"
    fi
  fi
  for f in "${CORE_FILES[@]}" appliance-core.DEPLOYED; do
    if [ -n "$BK" ] && [ -f "$BK/$f" ]; then cp -p "$BK/$f" "$LIB/$f" || mixed "restore $f"; fi
  done
  if [ -n "$BK" ] && [ -f "$BK/appliance-core.service" ]; then
    # Enabled again only if it was enabled before.
    { $SUDO cp "$BK/appliance-core.service" "$UNIT" && \
      if [ -n "$OLD_WANTS" ]; then $SUDO mkdir -p "$UNITDIR/multi-user.target.wants" && $SUDO ln -sfn ../appliance-core.service "$WANTS"
      else $SUDO rm -f "$WANTS"; fi; } || mixed "restore the unit"
  else
    $SUDO rm -f "$WANTS" "$UNIT" || mixed "remove the new unit"
  fi
  if [ -n "$MWANTS" ] && [ -z "$OLD_MWANTS" ]; then $SUDO rm -f "$MWANTS" || mixed "remove the store mount's link"; fi
  rm -f "$PERMIT" || mixed "remove the new-station permission"
  # The controller is not left naming a unit this run took away again: with no system unit of
  # that name it would look for a user unit of it, which any process of the station user can
  # start. Only the line this run added (ctl_set said so); one that was there before stays.
  if [ -n "$CTL_HOW" ]; then
    ctl_unset "$CTL_CONF" "$CTL_UNIT" "$CTL_HOW" "$CTL_LOCK_WAIT_S" || mixed "take core-unit back out of the station controller's settings"
    say "took core-unit = $CTL_UNIT back out of $CTL_CONF: this run had added it"
  fi
  if [ -n "$BK" ] && [ -f "$BK/appliance-core.service" ]; then
    say "restored the core's files and unit from $BK"
  else
    say "there was no core before this run; its unit is removed again"
  fi
  if [ -n "$STARTED_NEW" ] && [ "$MOVE" != none ] && [ -d "$NEW_DB" ]; then
    aside="$NEW_DB.prev-$(date -u +%Y%m%dT%H%M%SZ)"
    mv -T "$NEW_DB" "$aside" || mixed "set the store copy aside"
    say "the new core had started on the store, so the store copy may hold newer writes than the old data; it is set aside, kept, at $aside"
  fi
  if [ -z "$NO_SYSTEMCTL" ]; then
    $SUDO systemctl daemon-reload || mixed "daemon-reload"
    if [ "$OLD_ACTIVE" = active ]; then
      { $SUDO systemctl restart appliance-core.service && listening "$OLD_PORT"; } || mixed "restart the old core"
      say "the old core is running again on 127.0.0.1:$OLD_PORT, on its old data"
    fi
  else
    say "--no-systemctl: the old core is not restarted"
  fi
  finish rolled-back
}
cleanup() {
  local f
  for f in "${CORE_FILES[@]}" appliance-core.service appliance-core.DEPLOYED switch.sh; do rm -f "$INC/$f"; done
  rmdir "$INC" 2>/dev/null
  rm -f "$PERMIT"
  [ "$(cat "$LIB/switch.run" 2>/dev/null)" != "$RUN" ] || rm -f "$LIB/switch.run"
}
# This run's id, for the new-station permit (the launcher takes a permit only from the
# switch that runs now, and only while it runs: it holds LIB/switch.lock). Before the trap:
# nothing is changed yet when it cannot be written.
printf '%s\n' "$RUN" > "$LIB/switch.run" || { finish "refused: cannot write $LIB/switch.run"; exit 1; }
trap 'rc=$?; trap - EXIT; if [ -z "$DONE" ]; then rollback; cleanup; exit 1; fi; cleanup; exit $rc' EXIT
trap 'exit 129' HUP
trap 'exit 143' TERM INT

if [ "$MOVE" != none ]; then
  # Stopped, never disabled: until the new unit replaces it under the same name, a kill or a
  # power loss anywhere leaves this enabled unit, which boots the old core on its untouched
  # old data.
  STEP="stop the old core"
  sysd stop appliance-core.service || fail
  say "stopped the old core, left enabled (its unit and launcher are kept in $BK too)"
  STEP="copy the core's data to the store"
  if [ -d "$NEW_DB" ] && [ "$(sums "$OLD_DB")" = "$(sums "$NEW_DB")" ]; then
    say "the store already holds the same data (same station identity, every file the same): not copied again"
  else
    if [ -n "$(find "$NEW_DB" -mindepth 1 2>/dev/null | head -n 1)" ]; then
      aside="$NEW_DB.prev-$(date -u +%Y%m%dT%H%M%SZ)"
      mv -T "$NEW_DB" "$aside" || fail "cannot set the store's earlier copy aside"
      say "the store's older or unfinished copy of this station's data is kept beside it, at $aside"
    fi
    mkdir -p "$NEW_DB" || fail
    rsync -a "$OLD_DB"/ "$NEW_DB"/ || fail "rsync"
    [ "$(sums "$OLD_DB")" = "$(sums "$NEW_DB")" ] || fail "the copy did not verify"
    say "copied the core's data to the store; every file verified by SHA-256; the old copy stays where it was"
  fi
  STEP="check the station identity"
  [ "$(idkey "$OLD_DB")" = "$(idkey "$NEW_DB")" ] || fail "the station identity on the store is not the old core's"
  say "the station identity on the store is the old core's"
fi
STEP="put the core's files in $LIB"
for f in "${CORE_FILES[@]}"; do
  install -m 755 "$INC/$f" "$LIB/$f.new" && mv -f "$LIB/$f.new" "$LIB/$f" || fail
done
chmod 644 "$LIB/appliance.conf.default" || fail
STEP="write $UNIT"
{ $SUDO mkdir -p "$UNITDIR/multi-user.target.wants" && $SUDO cp "$INC/appliance-core.service" "$UNIT.new" \
  && $SUDO chmod 644 "$UNIT.new" && $SUDO mv -f "$UNIT.new" "$UNIT" \
  && $SUDO ln -sfn ../appliance-core.service "$WANTS"; } || fail
if [ -n "$MWANTS" ]; then
  { $SUDO mkdir -p "${MWANTS%/*}" && $SUDO ln -sfn ../appliance-core.service "$MWANTS"; } || fail "the store mount's link"
  say "wrote $UNIT (enabled: multi-user.target.wants, and ${MWANTS%/*})"
else
  say "wrote $UNIT (enabled: multi-user.target.wants)"
fi
if [ -n "$NEW_STATION" ]; then
  STEP="leave the new station's one-start permission"
  printf 'run=%s\n' "$RUN" > "$PERMIT" || fail
  say "a new station: its first start may make its identity on the store, once ($PERMIT)"
fi
if [ -n "$NO_SYSTEMCTL" ]; then
  say "--no-systemctl: daemon-reload, restart appliance-core and its checks skipped"
else
  STEP="start the new core"
  sysd daemon-reload || fail "daemon-reload"
  STARTED_NEW=1
  sysd restart appliance-core.service || fail "the restart failed"
  for p in $PORTS; do listening "$p" || fail "nothing listened on 127.0.0.1:$p within $WAIT_S s"; done
  sysd is-active appliance-core.service >/dev/null || fail "the unit is not active"
  say "appliance-core: active, answering on 127.0.0.1:${PORTS%% *}"
  if [ -n "$NEW_STATION" ]; then
    STEP="the new station's identity"
    [ ! -e "$PERMIT" ] || fail "the new core's start did not take the permission"
    [ "$(find "$NEW_DB" -maxdepth 1 -type f -name '*.id' 2>/dev/null | grep -c .)" = 1 ] \
      && [ -f "$NEW_DB/$STATION.id" ] && [ -f "$NEW_DB/$STATION.db" ] \
      || fail "the new core made no single station identity, with its .db, for the call the settings give"
    say "the new station's identity is on the store"
  fi
fi
# The station controller is told the core's unit only now, with the new core active: until
# here its settings are as they were, and from here a rollback takes the line out again.
if [ -n "$CTL_SET" ]; then
  STEP="tell the station controller the core's unit"
  how=$(ctl_set "$CTL_CONF" "$CTL_UNIT" "$CTL_LOCK_WAIT_S") || fail "cannot set core-unit in $CTL_CONF${how:+: $how}"
  case $how in
    added|created)
      CTL_HOW=$how
      say "set core-unit = $CTL_UNIT in $CTL_CONF: the station controller serves SIS to this core's unit. gale-rx reads it at its next start (this installer does not restart gale-rx)" ;;
    same) say "$CTL_CONF already names $CTL_UNIT (core-unit), written since this run began; left as it is" ;;
    cgroup) say "$CTL_CONF sets core-cgroup now, written since this run began; left as it is" ;;
    nodir) say "note: the station controller's settings directory ${CTL_CONF%/*} is gone; core-unit is not set" ;;
    "unit "*) fail "$CTL_CONF names another core-unit now, written since this run began" ;;
    *) fail "cannot read $CTL_CONF (${how:-no answer})" ;;
  esac
fi
STEP="write $LIB/appliance-core.DEPLOYED"
cp -f "$INC/appliance-core.DEPLOYED" "$LIB/appliance-core.DEPLOYED.new" \
  && mv -fT "$LIB/appliance-core.DEPLOYED.new" "$LIB/appliance-core.DEPLOYED" || fail "cannot write it"
DONE=1
finish ok
EOF
}

# ---- pre-flight: every refusal comes before anything on HOST is changed ------------
# The data store: a station with /srv/greybeard-store keeps the core's data on it.
CORE_DB=$DATA/core CORE_OUTBOX=$DATA/core/outbox CORE_CAPS=$DATA/captures CORE_STORE_MOUNT=
# The store's checks are the launcher's own (store_check, each step within 5 s and never
# waiting on a stuck probe), run on HOST; its probe files go in a directory under HOST's home.
# A host with /srv/greybeard-store has a data store: its data goes there, or the run stops
# (never a fall-back under --dir: not mounted refuses). --no-store on such a host needs
# --force-no-store as well. A store probe left stuck by an earlier run is not started again.
S=$(hp "$STORE")
STORE_STATE=$( { store_probe_fns; cat <<'PROBE'
b=$3; while [ ! -d "$b" ]; do b=${b%/*}; [ -n "$b" ] || b=/; done
BG_DIR=$(mktemp -d "$b/.gale-store-probe.XXXXXX") || { echo "error: no probe directory under $b"; exit 0; }
BG_STUCK=$b/.gale-store-probe-stuck
bgrun 5 test -d "$1"
case $BG_RC:$4 in
  0:exists) echo exists ;;
  0:*) store_check "$1" "$2"; echo "${WHY:-ok}" ;;
  124:*) echo "STORE NOT ANSWERING: $1 did not answer within 5 s" ;;
  *) echo none ;;
esac
rmdir "$BG_DIR" 2>/dev/null
exit 0
PROBE
} | R "bash -s -- $(q "$(hp "$STORE_MOUNT_DEF")") $(q "$S") $(q "$(hp '~')") ${NO_STORE:+exists}") \
  || die "cannot check for a data store on $HOST; nothing was changed"
if [ -n "$NO_STORE" ]; then
  case $STORE_STATE in
    none) ;;
    exists) [ -n "$FORCE_NO_STORE" ] \
              || die "$HOST has a data store ($STORE_MOUNT_DEF): --no-store there needs --force-no-store as well; nothing was changed"
            say "--no-store --force-no-store: the core's data under --dir although $HOST has a data store" ;;
    *) die "$STORE_STATE, on $HOST; nothing was changed" ;;
  esac
  STORE_STATE=none
fi
case $STORE_STATE in
  none) ;;
  ok) ;;
  "STORE NOT MOUNTED"*)
    die "$HOST has a data store ($STORE_MOUNT_DEF) but it is not mounted (mountpoint -q); nothing was changed (--no-store keeps the core's data under --dir)" ;;
  "STORE NOT SET UP"*) die "$HOST's data store has no $STORE: not set up; nothing was changed" ;;
  STORE\ *) die "$STORE_STATE, on $HOST; nothing was changed" ;;
  *) die "cannot check the data store on $HOST (${STORE_STATE:-no answer}); nothing was changed" ;;
esac
if [ "$STORE_STATE" = ok ]; then
  CORE_DB=$S/core CORE_OUTBOX=$S/core/outbox CORE_CAPS=$S/captures
  CORE_STORE_MOUNT=$(hp "$STORE_MOUNT_DEF")
  say "$HOST has a data store: the core's data on $STORE"
fi
WEB_ARGS=
[ -z "$WEB_PORT" ] || WEB_ARGS="--web-port $WEB_PORT --web-root $(q "$WEB_ROOT")"
# Where the old core's data is: the running core's own --db-dir first, cross-checked against
# its installed launcher; the launcher's when no core runs. A running core whose data is
# somewhere its launcher does not say is a state this script does not know: it stops. So
# does data at DIR/core that neither names (it is never left behind by a "nothing to move").
# A switch already running (its lock held) stops this one too.
R "[ ! -e $(q "$LIB/switch.lock") ] || flock -n $(q "$LIB/switch.lock") true" \
  || die "another install's switch is running on $HOST ($LIB/switch.lock); nothing was changed"
INST_DB=$(installed_db) || die "cannot read the installed launcher on $HOST"
RUN_DB=$(running_db) || die "cannot read the running core on $HOST"
[ "$RUN_DB" != "?" ] || die "appliance-core runs on $HOST but its --db-dir cannot be read; nothing was changed"
if [ -n "$RUN_DB" ]; then
  [ -z "$INST_DB" ] || [ "$RUN_DB" = "$INST_DB" ] \
    || die "the running core keeps its data elsewhere than its launcher says; nothing was changed"
  OLD_DB=$RUN_DB
else
  OLD_DB=$INST_DB
fi
if [ -z "$OLD_DB" ] && [ "$DATA/core" != "$CORE_DB" ] \
   && R "[ -n \"\$(find $(q "$DATA/core") -type f 2>/dev/null | head -n 1)\" ]"; then
  die "a core's data is at $DATA/core but no installed or running core names it; nothing was changed"
fi
CORE_PORT_OLD=$(R "sed -n 's/^PORT=//p' $(q "$LIB/appliance-core-launch") 2>/dev/null | head -n 1" || true)
CORE_PORT_OLD=${CORE_PORT_OLD:-$CORE_PORT}
MOVE=none
if [ -n "$OLD_DB" ] && [ "$OLD_DB" != "$CORE_DB" ]; then
  MOVE=$(id_state "$OLD_DB" "$CORE_DB") || die "cannot read the core's data on $HOST"
  case $MOVE in
    none) [ -z "$RUN_DB" ] || die "a core runs on ${OLD_DB#$ROOT} but it holds no data to move; nothing was changed"
          if [ "$DATA/core" != "$OLD_DB" ] && R "[ -n \"\$(find $(q "$DATA/core") -type f 2>/dev/null | head -n 1)\" ]"; then
            die "the old core's place ${OLD_DB#$ROOT} is empty but a core's data is at ${DATA#$ROOT}/core; nothing was changed"
          fi
          say "the old core has no data at its place; the new core starts empty" ;;
    copy|same|partial)
      R "command -v rsync >/dev/null && command -v sha256sum >/dev/null && command -v setsid >/dev/null" \
        || die "$HOST has no rsync, sha256sum or setsid, needed to move the core's data; nothing was changed"
      case $MOVE in
        copy) say "the core's data moves from ${OLD_DB#$ROOT} to ${CORE_DB#$ROOT}" ;;
        same) say "the store holds this station's data already (same station identity) at ${CORE_DB#$ROOT}" ;;
        partial) say "the store holds an unfinished copy of this station's data (no identity yet) at ${CORE_DB#$ROOT}: it is set aside and copied again" ;;
      esac ;;
    noid) die "the old core's data has no single station identity (*.id); it is not moved and nothing was changed" ;;
    other) die "the store already holds another core (another station identity, or files that are not this station's) at ${CORE_DB#$ROOT}; nothing was changed" ;;
    *) die "cannot compare the core's data on $HOST (${MOVE:-no answer}); nothing was changed" ;;
  esac
fi
own_check
core_preflight

# The station's identity, before anything is stopped. The launcher starts the core only on
# exactly <call>.id, the only top-level *.id, with <call>.db beside it, <call> being the call
# the settings give (station_of, on HOST: appliance.conf's station, else own_address.txt, or
# the --own-address this run writes). So the old data to move, or the data already in place,
# must be exactly that; a new station, with no data anywhere, says so with --new-station,
# and its first start may make them, once. Messages never name the call.
STATION=$( { store_probe_fns; echo 'station_of "$1" "$2"'; } \
           | R "bash -s -- $(q "$DATA/appliance.conf") $(q "$DATA/own_address.txt")") \
  || die "cannot read the station's settings on $HOST; nothing was changed"
[ -n "$STATION" ] || [ -z "$OWN_SET" ] || STATION=$OWN_ADDR
[[ $STATION =~ ^[A-Za-z0-9-]{1,16}$ ]] \
  || die "the station call the settings give on $HOST is not a call (A-Z, 0-9, -); nothing was changed"
ident() {  # DIR: "IDS MATCH DB FILES": how many top-level *.id, STATION.id there, STATION.db there, any file
  R "bash -s -- $(q "$1") $(q "$STATION")" <<'IDENT'
d=$1 st=$2 n=0 m=0
for f in "$d"/*.id; do [ -f "$f" ] || continue; n=$((n + 1)); [ "${f##*/}" != "$st.id" ] || m=1; done
db=0; [ ! -f "$d/$st.db" ] || db=1
fl=0; [ -z "$(find "$d" -type f 2>/dev/null | head -n 1)" ] || fl=1
echo "$n $m $db $fl"
IDENT
}
case $MOVE in
  copy|same|partial) ID_DIR=$OLD_DB ID_WHAT="the old core's data" ;;
  *) ID_DIR=$CORE_DB ID_WHAT="the station's data at ${CORE_DB#$ROOT}" ;;
esac
read -r ID_N ID_M ID_DB ID_FILES < <(ident "$ID_DIR") || die "cannot read $ID_DIR on $HOST; nothing was changed"
if [ -n "$NEW_STATION" ]; then
  [ "$MOVE" = none ] && [ "$ID_FILES" = 0 ] \
    && R "[ -z \"\$(find $(q "$CORE_DB") $(q "$DATA/core") ${OLD_DB:+$(q "$OLD_DB")} -type f 2>/dev/null | head -n 1)\" ]" \
    || die "--new-station: $HOST already has station data (${CORE_STORE_MOUNT:+on the store, }under --dir or the old core's); it is not a new station and nothing was changed"
  say "a new station: no data anywhere; its first start makes its identity at ${CORE_DB#$ROOT}"
elif [ "$ID_N" = 0 ]; then
  [ -z "$CORE_STORE_MOUNT" ] || ID_WHAT+=", and no data of an old core to move"
  die "no station identity in $ID_WHAT: the core would refuse to start. A new station with no data anywhere: --new-station. Nothing was changed"
elif [ "$ID_N" != 1 ]; then
  die "$ID_WHAT holds more than one station identity (*.id); nothing was changed"
elif [ "$ID_M" != 1 ]; then
  die "the station call the settings give (appliance.conf station, else own_address.txt) is not the one $ID_WHAT is for (its *.id); nothing was changed"
elif [ "$ID_DB" != 1 ]; then
  die "$ID_WHAT holds the station's identity but not its .db; nothing was changed"
fi

# ---- build and stage here -------------------------------------------------------------
COMMIT=$(git -C "$REPO" rev-parse HEAD)
build_dir_ok "$BUILD" || die "--build-dir $BUILD: not a build directory this installer empties; nothing was changed"
mkdir -p "$BUILD"
STAGE=$BUILD/stage
mkdir -p "$STAGE"
for f in "${CORE_FILES[@]}"; do rm -f "$STAGE/$f"; done
core_build
# How a message leaves the core, and the three refusals that go with the route: one function
# for this installer and install_gale_term.sh --core (core_link, above). The refusals read only
# what is on HOST already (the installed core, the station's settings, the controller's), so
# they come before anything is copied there: a refusal leaves no staged copy of the new core.
core_link
# On the store: gale-web's radio side reads the scanner's files where the scanner writes them
# (scripts/install_scan_unit.sh's store values), when the core has those flags.
# LQA's database and the health check's file are on the store too, where ale-lqa and
# ale-health write them (the ALE side's store paths, feat/decode-local-first): STORE/lqa/
# lqa.sqlite, which the core only reads, and STORE/health/health.json. Each only when the
# core has its flag. The engine status stays local (the core's own default under --dir).
RADIO_ARGS=
if [ -n "$CORE_STORE_MOUNT" ]; then
  if grep -q -- '--store-root' <<< "$CORE_HELP"; then
    RADIO_ARGS="--store-root $(q "$CORE_STORE_MOUNT") --words $(q "$S/words/words") --scan-log $(q "$S/scan-log/ale-scan.log") --wwv-dir $(q "$S/wwv")"
    say "gale-web's radio side reads the scanner's words, ale-scan.log and wwv/ on the store"
    # A service's own words, where the scanner writes them: the core's --<service>-words, for
    # each service that has a table and whose flag the core has (service_words: the names and
    # the places are the tables'). On the command line only, never in appliance.conf, which an
    # older core refuses whole.
    SVC_WORDS=$(service_words) \
      || die "cannot read the service tables (plans/services, tools/services.py); nothing was changed"
    while read -r svc rel; do
      [ -n "$svc" ] && [ -n "$rel" ] || continue
      if [ "$svc" = '!' ]; then
        say "note: $rel: the core is given no words of that service"
      elif grep -qF -- "--$svc-words" <<< "$CORE_HELP"; then
        RADIO_ARGS+=" --$svc-words $(q "$S/$rel/words")"
        say "the core reads service $svc's words on the store ($rel/words)"
      fi
    done <<< "$SVC_WORDS"
  else
    say "note: the core at $CORE_COMMIT has no radio side (--store-root); none is set up"
  fi
  if grep -q -- '--lqa-db' <<< "$CORE_HELP"; then
    RADIO_ARGS+="${RADIO_ARGS:+ }--lqa-db $(q "$S/lqa/lqa.sqlite")"
    say "the core reads LQA's database on the store (lqa/lqa.sqlite)"
  fi
  if grep -q -- '--health-file' <<< "$CORE_HELP"; then
    RADIO_ARGS+="${RADIO_ARGS:+ }--health-file $(q "$S/health/health.json")"
    say "the core reads the health check's file on the store (health/health.json)"
  fi
  # The receive event log (rx_log): the day files the decoders write on the store, and the
  # writer's fallback while the store fails, under --dir (local/modem-rx).
  if grep -q -- '--modem-rx-fallback' <<< "$CORE_HELP"; then
    RADIO_ARGS+="${RADIO_ARGS:+ }--modem-rx $(q "$S/modem-rx") --modem-rx-fallback $(q "$DATA/modem-rx")"
    say "the core reads the receive event log on the store (modem-rx), and its fallback (modem-rx under --dir)"
  fi
fi
if grep -q -- '--idle-cpu-file' <<< "$CORE_HELP"; then
  RADIO_ARGS+="${RADIO_ARGS:+ }--idle-cpu-file $(q "$RHOME/.local/state/greybeard-health/idle-cpu.json")"
fi
core_stage

# ---- copy to HOST and check the staged copy before anything is replaced ---------
R "mkdir -p $(q "$LIB")" || die "cannot make $LIB on $HOST; nothing was changed"
INC=$(R "mktemp -d $(q "$LIB/.incoming.XXXXXX")") || die "cannot make a staging directory on $HOST"
[ -n "$INC" ] || die "cannot make a staging directory on $HOST"
(cd "$STAGE" && tar -cf - "${CORE_FILES[@]}") | R "tar -xf - -C $(q "$INC")" \
  || die "cannot copy the staged core to $HOST ($INC); nothing was replaced"
core_staged_check
core_staged_conf_check

BK=$(backup "${CORE_FILES[@]/#/$LIB/}" "$CORE_UNIT" "$LIB/appliance-core.DEPLOYED") \
  || die "cannot back up the installed core on $HOST; nothing was replaced"
if [ -n "$BK" ]; then say "backed up to $BK"; else say "nothing there to back up"; fi
OLD_WANTS= OLD_MWANTS=
R "test -L $(q "$CORE_WANTS")" && OLD_WANTS=1
MW=$(core_mount_wants)
[ -z "$MW" ] || ! R "test -L $(q "$MW")" || OLD_MWANTS=1
OLD_ACTIVE=
if [ -z "$NO_SYSTEMCTL" ]; then OLD_ACTIVE=$(R "systemctl is-active appliance-core.service" 2>/dev/null || true); fi
own_write
controller_note

# ---- the switch, on HOST ---------------------------------------------------------------
UTC=$(date -u +%Y%m%dT%H%M%SZ)
SWITCH_STATUS=$LIB/switch-$UTC.status
SWITCH_RUN=$UTC-$$
SWITCH_LOG=$LIB/switch-$UTC.log
core_unit | R "cat > $(q "$INC/appliance-core.service")" || die "cannot stage the unit on $HOST; nothing was replaced"
core_deployed_record \
  | R "cat > $(q "$INC/appliance-core.DEPLOYED")" || die "cannot stage the DEPLOYED record on $HOST; nothing was replaced"
switch_script | R "cat > $(q "$INC/switch.sh")" || die "cannot stage the switch on $HOST; nothing was replaced"
# flock -o holds LIB/switch.lock for the whole switch, not passed on to what it starts: a
# second switch waits up to 10 s for it, then only says so ("busy").
SWITCH_LOCK=$LIB/switch.lock
unknown() {  # the state on HOST cannot be told from here
  echo "$PROG: $1. The switch may be running on $HOST or may have died: check $SWITCH_STATUS and $SWITCH_LOG there" >&2
  exit 3
}
if ! R "cd $(q "$LIB") && setsid nohup sh -c 'flock -w 10 -o -E 75 \"\$1\" bash \"\$2\"; [ \$? != 75 ] || printf \"busy\\n\" > \"\$3\"' sh $(q "$SWITCH_LOCK") $(q "$INC/switch.sh") $(q "$SWITCH_STATUS") > $(q "$SWITCH_LOG") 2>&1 < /dev/null &"; then
  # It may have begun before the link failed: look before saying anything was or was not done.
  if R "test -e $(q "$SWITCH_LOG")" 2>/dev/null; then
    say "the start of the switch reported an error, but it began; waiting for it"
  elif R true 2>/dev/null; then
    die "cannot start the switch on $HOST; nothing was replaced"
  else
    unknown "lost the link to $HOST while starting the switch"
  fi
fi
say "the switch runs on $HOST by itself (log $SWITCH_LOG); waiting for it"
ST= LOST=0 FREE=0
# No status, and the lock free, on 3 reads in a row: the switch ended without a result (killed
# with -9, or the host lost power). The status is written before the lock is let go, so a
# free lock with no status, read after it, is no race.
POLL="s=\$(cat $(q "$SWITCH_STATUS") 2>/dev/null); if [ -n \"\$s\" ]; then printf '%s\n' \"\$s\"
      elif flock -n $(q "$SWITCH_LOCK") true 2>/dev/null; then s=\$(cat $(q "$SWITCH_STATUS") 2>/dev/null)
        if [ -n \"\$s\" ]; then printf '%s\n' \"\$s\"; else echo '-free'; fi; fi; true"
DEADLINE=$(( $(date +%s) + SWITCH_DEADLINE_S ))
while :; do
  [ "$(date +%s)" -lt "$DEADLINE" ] || unknown "no result from the switch within $SWITCH_DEADLINE_S s"
  if ST=$(R "$POLL"); then
    LOST=0
    if [ "$ST" = -free ]; then
      FREE=$((FREE + 1)); ST=
      [ "$FREE" -lt 3 ] || unknown "the switch ended on $HOST without a result (its lock is free and it wrote no status)"
    else
      FREE=0
    fi
    [ -z "$ST" ] || break
  else
    LOST=$((LOST + 1))
    if [ "$LOST" -ge 3 ]; then
      unknown "lost the link to $HOST while the switch runs there (it goes on by itself and rolls back on failure)"
    fi
  fi
  sleep 1
done
LOGTEXT=$(R "cat $(q "$SWITCH_LOG")" || true)
case $ST in
  ok)
    printf '%s\n' "$LOGTEXT" | sed "s/^/$PROG: /"
    say "done: appliance-core at $CORE_COMMIT on $HOST, API 127.0.0.1:$CORE_PORT${WEB_PORT:+, gale-web 127.0.0.1:$WEB_PORT}; its data in ${CORE_DB%/core}"
    send_path_note ;;
  rolled-back)
    printf '%s\n' "$LOGTEXT" | sed "s/^/$PROG: /" >&2
    if [ -n "$BK" ] && [ "$OLD_ACTIVE" = active ]; then
      die "the switch on $HOST failed and rolled back: the core that was there before serves the station"
    elif [ -n "$BK" ]; then
      die "the switch on $HOST failed and rolled back: the core that was there before is back, not running, as it was"
    else
      die "the switch on $HOST failed and rolled back: there was no core before this run, and none is installed now"
    fi ;;
  busy)
    R "for f in ${CORE_FILES[*]} appliance-core.service appliance-core.DEPLOYED switch.sh; do rm -f $(q "$INC")/\$f; done; rmdir $(q "$INC")" || true
    die "another switch was running on $HOST ($SWITCH_LOCK); this one did nothing and nothing was replaced" ;;
  mixed*)
    printf '%s\n' "$LOGTEXT" | sed "s/^/$PROG: /" >&2
    echo "$PROG: MIXED STATE on $HOST: ${ST#mixed: }" >&2
    exit 2 ;;
  *) die "the switch on $HOST ended with '$ST' (log $SWITCH_LOG)" ;;
esac
