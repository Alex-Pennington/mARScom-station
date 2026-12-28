"""Stage 8 row 3.3. Never an unattended queue step.
Before reboot, run python3 -I tools/first_send_live.py --check-disk gangleri|har.
On encrypted stations a person at the host must enter the disk passphrase.
After the attended reboot run scripts/test-menu.sh first-send-live --station gangleri|har
within 300s of root mount on encrypted hosts or kernel boot otherwise.
"""
import datetime as dt
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
import agent_walk as walk
import emcon_start
import station_read
from power_primitive import ROOT_DISK

LABELS = {'gangleri': 'A', 'har': 'B'}
MAX_AGE = 300
# Alex, 2026-12-28: after a restart the release of EMCON (F11 and y) counts, and the send takes at most 11 keys.
# With EMCON released already it takes fewer than 10.
AFTER_RESTART, RELEASED = 11, 9
# appliance-core serves gale-web. Monotonic activation times are microseconds since
# boot, immune to the wall clock stepping when the terminal synchronizes.
# The core is a unit of the station's user (station_read.py reads it so too), the kiosk a unit of the system.
UNITS = ('appliance-core.service', 'gale-kiosk.service')
MANAGER = {'appliance-core.service': '--user', 'gale-kiosk.service': '--system'}
PROBE = f"""disk=$(
{ROOT_DISK}
) || exit 1
set -e
if [ "$disk" = encrypted ]; then
  systemctl show -p ActiveEnterTimestampMonotonic --value -- -.mount
else
  echo plain
fi
{chr(10).join(f'systemctl {MANAGER[u]} show {u} -p ActiveState -p ActiveEnterTimestampMonotonic' for u in UNITS)}
cut -d' ' -f1 /proc/uptime"""


def check_disk(station):
    rc, raw = station_read.on(station, ROOT_DISK)
    if rc or raw.strip() not in ('plain', 'encrypted'):
        print('REFUSED: cannot verify root disk. Do not reboot.')
        return 2
    print(f'{station}: {raw.strip()} root. Never queue first-send-live.')
    if raw.strip() == 'encrypted':
        print('Reboot needs a person at the host to enter the disk passphrase.')
    return 0


def boot(station):
    rc, raw = station_read.on(station, PROBE)
    if rc:
        return None, 'cannot read terminal uptime and unit activation times'
    lines = raw.splitlines()
    try:
        uptime = float(lines.pop())
        if not math.isfinite(uptime) or uptime < 0:
            raise ValueError
    except (ValueError, IndexError):
        return None, 'invalid terminal uptime'
    try:
        root = lines.pop(0)
        mounted = 0 if root == 'plain' else int(root)
        if root != 'plain' and not 0 < mounted <= uptime * 1_000_000:
            raise ValueError
    except (IndexError, ValueError):
        return None, 'cannot verify root mount activation'
    age = uptime - mounted / 1_000_000
    if age >= MAX_AGE:
        clock = 'time since root mount' if mounted else 'terminal uptime'
        return age, f'{clock} must be under {MAX_AGE}s. Retry after an attended reboot.'
    if len(lines) != 2 * len(UNITS):
        return age, 'missing unit activation data'
    for i, unit in enumerate(UNITS):
        try:
            fields = dict(line.split('=', 1) for line in lines[i*2:i*2+2])
            entered = int(fields['ActiveEnterTimestampMonotonic'])
        except (ValueError, KeyError):
            return age, f'cannot verify {unit} activation'
        if fields.get('ActiveState') != 'active' or not mounted < entered <= uptime * 1_000_000:
            return age, f'{unit} must be active with an activation after boot'
    return age, ''


class NotInEmcon(RuntimeError):
    """The station does not follow the rule that each start is in EMCON."""


def in_emcon(station, ask, read=None):
    """Before the operator's keys: EMCON is on by the restart, and nothing was keyed since the core started."""
    s = ask({'cmd': 'status'})
    if s.get('emcon') is not True or s.get('emcon_cause') != 'restart':
        raise NotInEmcon('the station is not in EMCON after the restart')
    bad = emcon_start.key_problems((read or emcon_start.ssh_read(station))())
    if bad:
        raise NotInEmcon('; '.join(bad))


def within(audit):
    """The count of keydowns is in the limit of its case. A file that does not name its case is not."""
    after = audit.get('after_restart')
    return type(after) is bool and 0 < len(audit.get('keydowns', [])) <= (AFTER_RESTART if after else RELEASED)


def browser(station):
    with tempfile.TemporaryDirectory() as scratch:
        evidence = Path(scratch) / 'audit.json'
        port = walk._free_port()
        tunnel = walk.open_tunnel(station, True, port, None, scratch)
        try:
            in_emcon(station, emcon_start.line_ask(port))
            env = dict(os.environ, GALE_WEB_URL=f'http://127.0.0.1:{walk.WEB_PORT}/',
                       GALE_API=str(port), GALE_FIRST_SEND_EVIDENCE=str(evidence),
                       GALE_FIRST_SEND_OUTPUT=str(Path(scratch) / 'output'))
            # Never relay a Playwright diagnostic or page snapshot to the menu log.
            rc, _ = walk._run_group(['node_modules/.bin/playwright', 'test', '--project=first-send-live',
                                     'first-send.spec.ts'], walk.GALE_WEB, env=env, timeout=150)
            return rc, json.loads(evidence.read_text()) if evidence.exists() else {}
        finally:
            walk._stop(tunnel)


def run(station, results=ROOT / 'local/test-results', out=print):
    now = dt.datetime.now(dt.timezone.utc)
    label = LABELS[station]
    commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    age, reason = boot(station)
    count = 0
    rc = 2
    if not reason:
        try:
            status, audit = browser(station)
            events = audit.get('keydowns', [])
            if not isinstance(events, list) or any(type(n) is not int or n <= 0 for n in events):
                raise ValueError
            count = len(events)
            if not audit:
                reason = 'browser did not report a start screen'
            elif audit.get('cold') is not True:
                reason = 'start screen was not cold MAIN in OPERATE'
            elif type(after := audit.get('after_restart')) is not bool:
                reason = 'browser did not report after_restart'
            elif not after:
                reason = 'the live step is the case after a restart'
            elif status or audit.get('confirmed') is not True or not within(audit):
                rc, reason = 1, f'first send not confirmed in at most {AFTER_RESTART} keydowns, EMCON release included'
            else:
                rc = 0
        except NotInEmcon as e:
            rc, count, reason = 1, 0, str(e)
        except (OSError, subprocess.SubprocessError, walk.DriverError, ValueError, AttributeError):
            count, reason = 0, 'tunnel, browser or audit read failed'
    result = 'FAIL' if rc else 'PASS'
    row = dict(mode='first-send', station=label, commit=commit, utc=now.isoformat(),
               keystrokes=count, result=result, boot_age_s=age)
    results.mkdir(parents=True, exist_ok=True)
    path = results / f'first-send-{label}-{now:%Y%m%dT%H%M%S%fZ}.json'
    path.write_text(json.dumps(row) + '\n')
    out(f'first-send {label} {result} ({count} keydowns)' + (f' {reason}' if reason else ''))
    return rc


if __name__ == '__main__':
    if sys.argv[1:] in (['--help'], ['-h']):
        print(__doc__)
        sys.exit(0)
    if len(sys.argv) == 3 and sys.argv[1] == '--check-disk' and sys.argv[2] in LABELS:
        sys.exit(check_disk(sys.argv[2]))
    if not sys.stdin.isatty():
        print(__doc__)
        sys.exit(2)
    if len(sys.argv) != 2 or sys.argv[1] not in LABELS or not os.getenv('GALE_STATION_LOCK_FD'):
        sys.exit('Use scripts/test-menu.sh first-send-live --station NAME')
    sys.exit(run(sys.argv[1]))
