# SPDX-License-Identifier: GPL-3.0-or-later
"""Controller-only release authorization for a paired mARScom fresh deployment."""
from pathlib import Path
import hashlib
import json
import os
import subprocess
import sys
import urllib.request

INDEX = 'https://raw.githubusercontent.com/Alex-Pennington/mARScom/main/'
BRANCH = 'marscom-release'
# Saga's bare repositories. Where mARScom.git is there, the version list is read from it, not from GitHub.
BARE = os.environ.get('MARSCOM_BARE_REPOS') or '/opt/repos'


def bare_index():
    path = os.path.join(BARE, 'mARScom.git')
    return path if os.path.isdir(path) else None


def source():
    return (bare_index() + ' main') if bare_index() else 'GitHub main'


def published():
    bare = bare_index()
    if bare:
        def git_index(*args):
            return subprocess.check_output(['git', '--no-replace-objects', '--git-dir', bare, *args], timeout=30)
        at = git_index('rev-parse', '--verify', 'main^{commit}').decode().strip()

    def read(name):
        if bare:
            return git_index('cat-file', 'blob', at + ':' + name)
        url = INDEX + name
        with urllib.request.urlopen(url, timeout=15) as response:
            if response.geturl() != url:
                raise ValueError('unexpected release redirect')
            return response.read(65536)
    data = json.loads(read('station-candidate.json'))
    pins = read('station-pins.txt')
    if hashlib.sha256(pins).hexdigest() != data['station-pins.txt']:
        raise ValueError('inconsistent published pins')
    return data


def git(repo, *args):
    return subprocess.check_output(['git', '--no-optional-locks', '--no-replace-objects', '-C', repo,
                                    '-c', 'core.fsmonitor=false', *args], text=True, timeout=30).strip()


def check(repo, data):
    if data.get('format') != 'marscom-pair-1':
        raise ValueError('a published paired release is required')
    if any(k in os.environ for k in ('GALE_DEPLOY_COMMIT', 'GALE_PIN_TREE', 'GALE_CORE_SAGA_REPO',
                                     'GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY')):
        raise ValueError('conflicting pin or Git override')
    station = Path(repo).resolve()
    core = station.parent / 'station-core/P'
    for root, prefix in ((station, ''), (core, 'core_')):
        if Path(git(root, 'rev-parse', '--show-toplevel')).resolve() != root:
            raise ValueError('wrong release root')
        if git(root, 'replace', '-l') or git(root, 'status', '--porcelain', '--untracked-files=no'):
            raise ValueError('dirty or replaced release objects')
        if git(root, 'rev-list', '--parents', '-1', 'HEAD').split() != [data[prefix+'commit'], data[prefix+'base']]:
            raise ValueError('wrong release or parent: ' + root.name)
        if git(root, 'rev-parse', 'HEAD^{tree}') != data[prefix+'tree']:
            raise ValueError('wrong release tree')
    if git(core, 'rev-parse', 'refs/heads/'+BRANCH) != data['core_commit']:
        raise ValueError('wrong core bundle reference')
    return core


def validate_plan(data, commits):
    by_name = {c['repo']: c for c in commits}
    if len(by_name) != len(commits):
        raise ValueError('duplicate checkout')
    for name, prefix in [('greybeard-ale',''), ('phoenix_nest_mars','core_'), ('draws','core_')]:
        if name == 'draws' and name not in by_name:
            continue
        c = by_name.get(name, {})
        target = data[prefix+'commit']
        # mARScom#4: a station on another pair of the same base may move sideways; the move is verified where it runs.
        sibling = c.get('sibling') == data[prefix+'base'] and c.get('from') != data[prefix+'base']
        if (c.get('sha') != target or (c.get('from') not in (data[prefix+'base'], target) and not sibling)
                or c.get('public_switch') or c.get('pinned') or ('sibling' in c and not sibling)):
            raise ValueError('unexpected source or target for '+name)


if __name__ == '__main__':
    try:
        check(Path(__file__).resolve().parents[1], published())
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit('REFUSED mARScom pair: '+str(exc))
    print('Verified published mARScom station and core (version list: ' + source() + ')')
