# SPDX-License-Identifier: GPL-3.0-or-later
"""tools/state_tap.py and the key lines of tools/t6_video.py: the tap says it is alive through a quiet station, shows
every failed read as an error row, ends with its ssh session, and reports the controller's keyed state on both stations."""
import importlib.util
import json
import os
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(REPO, 'tools', name + '.py'))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


tap_mod, video = load('state_tap'), load('t6_video')


def radios(**keyed):
    return {'ok': True, 'radios': [{'radio': r, 'radioKeyed': k, 'radioChannel': '14BALE', 'service': 'amateur'}
                                   for r, k in keyed.items()]}


class Rig:
    """A Tap over fakes: api and ctl answer from the lists the test sets, the clock is the test's."""
    def __init__(self):
        self.rows, self.errs, self.now = [], [], 1000.0
        self.api_fn = lambda req: {'ok': True, 'calls': [], 'messages': []}
        self.ctl_fn = lambda: radios(ft897d=False)
        self.tap = tap_mod.Tap(api=lambda r: self.api_fn(r), ctl=lambda: self.ctl_fn(), keylog='/nonexistent/keylog',
                               emit=lambda **kw: self.rows.append(kw), clock=lambda: self.now, err=self.errs.append)

    def of(self, src):
        return [r for r in self.rows if r['src'] == src]


class QuietStation(unittest.TestCase):
    def test_quiet_station_still_gives_heartbeats(self):
        # the recorded failure: nothing changed on Gangleri for 14 minutes, and the tap wrote nothing
        g = Rig()
        for n in range(8 * 60):          # two minutes of ticks, nothing changing
            g.now += 0.25
            g.tap.tick(n)
        beats = g.of('tap')
        self.assertGreaterEqual(len(beats), 11)
        self.assertTrue(all(b['ok'] is False or b['ok'] is True for b in beats))
        self.assertEqual([r for r in g.rows if r['src'] in ('msg', 'ale_call', 'key')], [])

    def test_failed_read_is_an_error_row_once_and_clears(self):
        g = Rig()
        g.api_fn = lambda req: {'ok': False, 'why': 'busy'}
        for n in range(8):
            g.now += 0.25
            g.tap.tick(n)
        errs = [r for r in g.rows if r['src'] == 'tap_error' and r['what'] == 'ale_calls']
        self.assertEqual(len(errs), 1)
        self.assertIn('not ok', errs[0]['error'])
        self.assertFalse(g.of('tap')[0]['ok'])
        g.api_fn = lambda req: {'ok': True, 'calls': [], 'messages': []}
        g.tap.tick(8)
        cleared = [r for r in g.rows if r['src'] == 'tap_error' and r['error'] == '']
        self.assertTrue(cleared)

    def test_exception_in_a_read_is_named_not_swallowed(self):
        g = Rig()
        def boom(req):
            raise TypeError('calls is not a list')
        g.api_fn = boom
        g.tap.tick(0)
        self.assertEqual(g.of('tap_error')[0]['what'], 'api')
        self.assertIn('TypeError', g.of('tap_error')[0]['error'])
        self.assertTrue(any('TypeError' in e for e in g.errs))
        self.assertEqual(g.of('tap')[0]['last_error'], 'TypeError')

    def test_a_reset_core_is_not_hidden(self):
        # the core was restarted: the socket refuses, then answers; both show
        g = Rig()
        def refuse(req):
            raise ConnectionRefusedError(111, 'refused')
        g.api_fn = refuse
        g.tap.tick(0)
        g.api_fn = lambda req: {'ok': True, 'calls': [{'claim': 'C-1', 'placed': 'p', 'state': 'calling'}],
                                'messages': [{'id': 'QQ0TST-1', 'state': 'sent', 'sends': 1, 'direction': 'out'}]}
        g.tap.tick(4)
        self.assertEqual(len(g.of('ale_call')), 1)
        self.assertEqual(len(g.of('msg')), 1)


class KeyedState(unittest.TestCase):
    def test_keyed_and_unkeyed_rows_per_radio(self):
        g = Rig()
        g.tap.tick(1)                                  # baseline: unkeyed, no row
        self.assertEqual(g.of('key'), [])
        g.ctl_fn = lambda: radios(ft897d=True)
        g.tap.tick(2)
        g.tap.tick(3)                                  # still keyed: no second row
        g.ctl_fn = lambda: radios(ft897d=False)
        g.tap.tick(4)
        self.assertEqual([(r['radio'], r['state']) for r in g.of('key')], [('ft897d', 'keyed'), ('ft897d', 'unkeyed')])

    def test_head_radio_on_har(self):
        g = Rig()
        g.ctl_fn = lambda: radios(draws857=False, rsp2=False)
        g.tap.tick(1)
        g.ctl_fn = lambda: radios(draws857=True, rsp2=False)
        g.tap.tick(2)
        self.assertEqual([(r['radio'], r['state']) for r in g.of('key')], [('draws857', 'keyed')])

    def test_keyed_at_the_first_read_shows(self):
        g = Rig()
        g.ctl_fn = lambda: radios(ft897d=True)
        g.tap.tick(1)
        self.assertEqual(g.of('key')[0]['state'], 'keyed')

    def test_unreadable_controller_is_an_error_row(self):
        g = Rig()
        def nosock():
            raise FileNotFoundError(2, 'no socket')
        g.ctl_fn = nosock
        g.tap.tick(1)
        self.assertEqual(g.of('tap_error')[0]['what'], 'status')

    def test_stops_when_stdout_closes(self):
        g = Rig()
        def broken(**kw):
            raise BrokenPipeError()
        g.tap.emit = broken
        g.ctl_fn = lambda: radios(ft897d=True)
        with self.assertRaises(BrokenPipeError):
            g.tap.poll_ctl()

    def test_main_ends_when_the_parent_is_gone(self):
        orig = tap_mod.os.getppid
        seq = iter([100, 1])
        tap_mod.os.getppid = lambda: next(seq)
        try:
            self.assertEqual(tap_mod.main(['-'], sleep=lambda s: None), 0)   # one tick, then the parent has changed
        finally:
            tap_mod.os.getppid = orig


class VideoLines(unittest.TestCase):
    def run_rows(self, rows):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR') or None) as d:
            with open(os.path.join(d, 'state-gangleri.jsonl'), 'w') as f:
                for r in rows:
                    f.write(json.dumps(r) + '\n')
            return video.parse_states(d, 'gangleri', {'offset': {'gangleri': 0.0}, 'start': 100.0})

    def test_key_rows_become_transmitting_lines(self):
        out = self.run_rows([{'t': 110.0, 'src': 'key', 'radio': 'ft897d', 'state': 'keyed'},
                             {'t': 114.5, 'src': 'key', 'radio': 'ft897d', 'state': 'unkeyed'},
                             {'t': 130.0, 'src': 'tap', 'state': 'alive', 'ok': True},
                             {'t': 131.0, 'src': 'tap_error', 'what': 'api', 'error': 'x'}])
        self.assertEqual(len(out), 1)
        self.assertAlmostEqual(out[0][0], 10.0)
        self.assertEqual(out[0][1], 'transmitting: key down 4.5 s')

    def test_keyed_at_the_end_is_shown(self):
        out = self.run_rows([{'t': 110.0, 'src': 'key', 'radio': 'draws857', 'state': 'keyed'}])
        self.assertEqual([o[1] for o in out], ['transmitting'])


if __name__ == '__main__':
    unittest.main()
