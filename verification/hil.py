"""Receive-only FT-897D bench acceptance. No tuning, keying or playback."""
import argparse
import json
import math
from pathlib import Path
import re
import shutil
import statistics
import struct
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tools'))
import radio_drivers as rd

SPEC = rd.parse_radio_file((ROOT/'plans/radios/ft897d.json').read_bytes(), 'ft897d.json')
READ = (bytes.fromhex('0000000003'), bytes.fromhex('00000000e7'))
RATE = 48000


class ReadOnly:
    def __init__(self, port):
        self.port = port

    def __getattr__(self, name):
        return getattr(self.port, name)

    @property
    def timeout(self):
        return self.port.timeout

    @timeout.setter
    def timeout(self, value):
        self.port.timeout = value

    def write(self, frame):
        if frame not in READ:
            raise ValueError('non-read CAT frame blocked')
        return self.port.write(frame)


def assess(pcm):
    if len(pcm)!=RATE*2:
        raise ValueError('capture length')
    samples = struct.unpack('<48000h', pcm)
    power = sum(x*x for x in samples)/RATE
    if max(map(abs,samples))>=32760 or not 100**2 <= power <= 20000**2:
        raise ValueError('clipping or level')
    # One-second 1 kHz calibration tone. Check each 20 ms block for dropout.
    basis = [complex(math.cos(math.tau*i/48),math.sin(math.tau*i/48)) for i in range(48)]
    for i in range(0,RATE,960):
        block = samples[i:i+960]
        energy = sum(x*x for x in block)
        tone = sum(x*basis[j%48] for j,x in enumerate(block))
        if energy==0 or 2*abs(tone)**2 < .80*len(block)*energy:
            raise ValueError('missing calibration tone')
    return round(10*math.log10(power/32768**2),2)


def check(port, capture, expected_hz):
    radio = rd.open_driver(SPEC,port=ReadOnly(port))
    times = []
    for i in range(11):
        start = time.monotonic()
        hz, mode = radio.read_freq_mode()
        radio.read_rx_status()
        elapsed = (time.monotonic()-start)*1000
        if hz!=expected_hz or mode & 127 != 10:
            raise ValueError('unexpected dial or mode')
        if i:
            times.append(elapsed)
        if i==5:
            db = assess(capture())
    return dict(read_pairs=len(times), median_ms=round(statistics.median(times),3),
                max_ms=round(max(times),3),tone_dbfs=db)


def simulated():
    sys.path.insert(0,str(ROOT/'tests'))
    from radio_sims import SimPort, SimYaesu5
    radio = SimYaesu5(mode=10)
    pcm = struct.pack('<48000h',*(int(5000*math.sin(math.tau*i/48)) for i in range(RATE)))
    result = check(SimPort(radio),lambda:pcm,radio.freq)
    if bytes(radio.wire)!=b''.join(READ)*11:
        raise ValueError('unexpected serial traffic')
    return result


def hardware(args):
    path = Path(args.cat or '.')
    if not (args.ptt_disconnected and path.parent==Path('/dev/serial/by-id')
            and path.is_symlink() and path.is_char_device()
            and re.fullmatch(r'tty(?:USB|ACM)[0-9]+',path.resolve().name)
            and args.hz and args.hz>0 and args.hz%10==0
            and re.fullmatch(r'hw:[0-9]+,[0-9]+',args.card or '')
            and Path('/dev/snd').is_dir() and shutil.which('arecord')):
        raise ValueError('bench missing or preflight incomplete')

    def capture():
        return subprocess.run(['arecord','-q','-D',args.card,'-t','raw','-f','S16_LE',
                               '-c','1','-r','48000','-d','1'],check=True,timeout=5,
                              stdout=subprocess.PIPE,stderr=subprocess.PIPE).stdout

    port = rd.open_serial(str(path),SPEC)
    try:
        return check(port,capture,args.hz)
    finally:
        port.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('mode',choices=['simulate','hardware'])
    parser.add_argument('--cat')
    parser.add_argument('--card')
    parser.add_argument('--hz',type=int)
    parser.add_argument('--ptt-disconnected',action='store_true')
    args = parser.parse_args()
    try:
        result = simulated() if args.mode=='simulate' else hardware(args)
    except Exception as exc:
        print(json.dumps(dict(mode=args.mode,status='failed',reason=str(exc) if
                              type(exc)==ValueError else type(exc).__name__)))
        return 1
    print(json.dumps(dict(mode=args.mode,status='passed',**result)))
    return 0


if __name__=='__main__':
    sys.exit(main())
