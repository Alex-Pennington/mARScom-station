# SPDX-License-Identifier: GPL-3.0-or-later
"""Target manifest and path matching shared by the harness and mode picker."""
import json
import os
import re

MANIFEST = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'harness_targets.json')


def load(path=MANIFEST):
    with open(path) as f:
        m = json.load(f)
    m['by_id'] = {t['id']: t for t in m['targets']}
    for t in m['targets']:
        if 'paths_from' in t:
            t['paths'].extend(m['by_id'][t['paths_from']]['paths'])
    m['order'] = {t['id']: i for i, t in enumerate(m['targets'])}
    return m


def glob_re(pattern):
    out, i = '', 0
    while i < len(pattern):
        if pattern.startswith('**', i):
            out += '.*'
            i += 2
            if pattern.startswith('/', i):
                i += 1
        elif pattern[i] == '*':
            out += '[^/]*'
            i += 1
        elif pattern[i] == '?':
            out += '[^/]'
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out + r'\Z')


def run_files(t):
    """The files a target runs (a unit target's run list, any target's files), which map to it as its declared
    paths do; a unit target's tests/test_X.py also maps tools/X.py, the module it is named for."""
    if t['kind'] != 'unit':
        return list(t.get('files', []))
    files = list(t['run'])
    for f in t['run']:
        stem = os.path.basename(f)[len('test_'):-len('.py')]
        files.append(f'tools/{stem}.py')
    return files


def target_paths(t):
    return list(t.get('paths', [])) + run_files(t)
