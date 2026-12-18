import argparse
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parent))
import hil
sys.path.insert(0,str(hil.ROOT/'tests'))
from radio_sims import SimPort, SimYaesu5


class Bench(unittest.TestCase):
    def test_success(self):
        self.assertEqual(hil.simulated()['read_pairs'],10)

    def test_wrong_radio_response(self):
        for radio in [SimYaesu5(mute=True),SimYaesu5(mode=1),SimYaesu5(mode=10,freq=7000000)]:
            with self.assertRaises((ValueError,hil.rd.CatError)):
                hil.check(SimPort(radio),lambda:self.fail('capture before CAT validation'),5432100)

    def test_guard(self):
        port = SimPort(SimYaesu5())
        for op in range(256):
            if op not in (3,231):
                with self.assertRaises(ValueError):
                    hil.ReadOnly(port).write(bytes([0,0,0,0,op]))
        with self.assertRaises(ValueError):
            hil.ReadOnly(port).write(bytes.fromhex('0100000003'))
        self.assertFalse(port.written)

    def test_bad_audio(self):
        for pcm in (b'', bytes(96000), struct.pack('<h',32767)*48000, struct.pack('<h',500)*48000):
            with self.assertRaises(ValueError):
                hil.assess(pcm)

    def test_missing_bench(self):
        with patch.object(hil.rd,'open_serial') as opener:
            for flag in (True,False):
                with self.assertRaises(ValueError):
                    hil.hardware(argparse.Namespace(cat='/dev/null',hz=7000000,card='default',
                                                    ptt_disconnected=flag))
            opener.assert_not_called()


if __name__=='__main__':
    unittest.main()
