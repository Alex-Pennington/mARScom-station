import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

tools = Path(__file__).resolve().parents[1]/"tools"
sys.path.insert(0,str(tools))
from e17_records import hours, project, record


def fixture(mode="2400L", seed="0123456789abcdef", minute=0):
    def side(direction):
        path = dict(sender="har",receiver="gangleri",direction=direction,call="N0CALL")
        stage = dict(band="40m",dial_hz=7100123,channel="SECRET",path=path,
                     utc_start=f"2026-12-20T00:{minute:02d}:00.000000Z",
                     utc_end=f"2026-12-20T0{(minute+30)//60}:{(minute+30)%60:02d}:00.000000Z")
        return dict(stage8=stage,choice="e17",direction=direction,mode=mode,burst=seed,
                    payload_bytes=len(f"MODEM TEST {mode} {seed}"),key="SECRET",audio="local.wav")
    meter = dict(status="observed",samples=2,min=0,median=2,max=4,reason="N0CALL")
    tx,rx = side("tx"),side("rx")
    tx.update(exit=0,drive_dbfs=-6,radio=dict(tx=dict(alc=meter,pwr=meter,po=meter)))
    rx.update(tx_exit=0,exact=True,bit_errors=0,radio=dict(rx=dict(sig=meter,
        snr=dict(status="observed",db=18.0,source="decoder"))))
    profile = dict(edition="110B",table="Table XX",row_id="110B-2400L-2f-5ms-1hz",
                   rate_bps=2400,interleaver="long",commit="a"*40,build_flags=["-O3","-DNDEBUG"])
    return tx,rx,profile


class Evidence(unittest.TestCase):
    def test_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            def run(op,*values):
                paths = []
                for i,value in enumerate(values):
                    p = Path(tmp)/str(i)
                    p.write_text(json.dumps(value))
                    paths.append(p)
                text = subprocess.check_output([sys.executable,"-IB",tools/"e17_records.py",op,*paths],text=True)
                for bad in ("N0CALL","7100123","SECRET","channel","dial","local.wav",'"key"'):
                    self.assertNotIn(bad,text)
                return json.loads(text)
            tx,rx,p = fixture()
            r = run("round",run("project",tx),run("project",rx),p)
            self.assertEqual(r,record(tx,rx,p))
            self.assertEqual(r["bits_sent"],tx["payload_bytes"]*8)
            self.assertEqual(r["radio"]["tx"]["alc"]["max"],4)
            self.assertEqual(r["radio"]["tx"]["swr"]["status"],"unavailable")
            self.assertEqual(r["radio"]["rx"]["snr"]["db"],18)
            self.assertEqual(r["radio"]["rx"]["sig"]["min"],0)
            self.assertEqual(r["path"],dict(sender="har",receiver="gangleri"))
            self.assertEqual(r["modem"]["commit"],p["commit"])
            self.assertEqual(r["seeds"]["data"],tx["burst"])
            self.assertEqual(r["pass_line"]["max_errors"],0)
            self.assertFalse(r["conformance"])
            self.assertEqual(run("hours",r)[0]["hours"],.5)

    def test_group_and_failed_attempt(self):
        first = record(*fixture())
        tx,rx,p = fixture(seed="b"*16,minute=30)
        rx.update(exact=False,bit_errors=None)
        second = record(tx,rx,p)
        self.assertEqual(second["result"],"fail")
        self.assertIsNone(second["bit_errors"])
        other = record(*fixture(seed="c"*16))
        other["modem"]["commit"] = "b"*40
        third = record(*fixture(seed="d"*16))
        third.update(mode="600S")
        third["modem"]["commit"] = "c"*40
        totals = hours([second,other,first,third])
        self.assertEqual(len(totals),3)
        self.assertTrue(totals[0]["airtime_met"])
        self.assertEqual(totals[0]["passed_us"],1800000000)
        self.assertFalse(totals[1]["airtime_met"])
        with self.assertRaises(ValueError):
            hours([first,first])
        with self.assertRaises(ValueError):
            hours([first,record(*fixture(seed="e"*16))])

    def test_two_modes_one_commit(self):
        a = record(*fixture())
        tx,rx,p = fixture("C9600VL",seed="a"*16,minute=30)
        p.update(rate_bps=9600,interleaver="very-long",table="Table C-XVII",row_id="110B-C-9600VL-poor")
        b = record(tx,rx,p)
        self.assertEqual([r["hours"] for r in hours([a,b])],[.5,.5])
        tx,rx,p = fixture("D2L",seed="e"*16)
        p.update(rate_bps=300,edition="110D",table="Table D-LXIV",row_id="110D-D-static-3k-wid2L")
        self.assertEqual(record(tx,rx,p)["mode"],"D2L")

    def test_reject(self):
        tx,rx,p = fixture()
        for bad in (dict(burst="f"*16),dict(mode="300L"),dict(tx_exit=1),dict(bit_errors=3)):
            with self.assertRaises(ValueError):
                record(tx,dict(rx,**bad),p)
        for bad in (dict(commit="N0CALL"),dict(build_flags=["-DSECRET"]),dict(conditions="7100123"),
                    dict(row_id="110B-2400L-N0CALL"),dict(rate_bps=1200)):
            with self.assertRaises(ValueError):
                record(tx,rx,dict(p,**bad))
        tx["stage8"]["path"]["sender"]="N0CALL"
        with self.assertRaises(ValueError):
            project(tx)


if __name__=="__main__":
    unittest.main()
