"""Offline e17 station projections, paired JSON records and stage 8 airtime."""
import argparse
from datetime import datetime
import json
import math
from pathlib import Path
import re

BANDS = {"160m","80m","60m","40m","30m","20m","17m","15m","12m","10m","6m","unavailable"}
FLAGS = {"-O0","-O1","-O2","-O3","-Os","-DNDEBUG","-ffp-contract=off",
         "-fno-fast-math","-ffast-math","-march=native","-std=c++17","-std=c++20"}
NA = "unavailable"


def need(ok):
    if not ok:
        raise ValueError("invalid or inconsistent e17 metadata")


def number(value):
    return type(value) in (float, int) and math.isfinite(value)


def utc(value):
    need(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z", value))
    return datetime.fromisoformat(value[:-1]+"+00:00")


def sensor(data, name):
    value = data.get(name) or {}
    if value.get("status") != "observed":
        return {"status": NA}
    fields = ("db",) if name == "snr" else ("samples", "min", "median", "max")
    need(all(number(value[k]) for k in fields))
    if name != "snr":
        need(type(value["samples"]) is int and value["samples"] > 0)
        need(0 <= value["min"] <= value["median"] <= value["max"] <= 255)
    out = {k:value[k] for k in fields}
    if name == "snr" and value.get("source") in ("decoder", "capture estimate"):
        out["source"] = value["source"]
    return dict(out, status="observed")


def project(r):
    """Run locally on each private result. Copy only typed fields, never raw CAT or reasons."""
    role = r["direction"]
    need(r["choice"] == "e17" and role in ("tx","rx"))
    need(re.fullmatch("[a-f0-9]{16}", r["burst"]) and re.fullmatch("[CD]?[0-9]{1,5}[A-Z]{1,2}",r["mode"]))
    stage = r["stage8"]
    path = stage["path"]
    need(path["direction"] == role and {path["sender"],path["receiver"]} == {"har","gangleri"})
    need(stage["band"] in BANDS)
    need(type(r["payload_bytes"]) is int and r["payload_bytes"] == len("MODEM TEST  "+r["mode"]+r["burst"]))
    radio = (r.get("radio") or {}).get(role) or {}
    names = ("alc","pwr","po","swr","mod") if role=="tx" else ("sig","snr")
    out = {k:r[k] for k in ("choice","direction","burst","mode","payload_bytes")}
    out["radio"] = {role:{k:sensor(radio,k) for k in names}}
    out["stage8"] = dict(band=stage["band"],path={k:path[k] for k in ("sender","receiver","direction")})
    if role=="tx":
        need(r["exit"] == 0)
        start,end = stage["utc_start"],stage["utc_end"]
        need(utc(start) < utc(end))
        out["stage8"].update(utc_start=start,utc_end=end)
        out["exit"] = 0
        for k in ("drive_dbfs","requested_dbfs","source_peak_dbfs","rms_dbfs"):
            out[k] = r[k] if number(r.get(k)) and -300 <= r[k] <= 30 else NA
        swr = radio.get("hi_swr") or {}
        out["radio"][role]["hi_swr"] = ({"status":"observed","any":swr["any"]}
            if swr.get("status")=="observed" and type(swr.get("any")) is bool else {"status":NA})
    else:
        need(type(r["exact"]) is bool and r["tx_exit"] == 0)
        errors = r.get("bit_errors")
        need(errors is None or type(errors) is int and 0 <= errors <= r["payload_bytes"]*8)
        need(not r["exact"] or errors == 0)
        out.update(exact=r["exact"],tx_exit=0,bit_errors=errors)
    return out


def record(tx, rx, profile):
    tx,rx = project(tx),project(rx)
    need(tx["direction"]=="tx" and rx["direction"]=="rx")
    need(all(tx[k]==rx[k] for k in ("burst","mode","payload_bytes")))
    a,b = tx["stage8"],rx["stage8"]
    path = {k:a["path"][k] for k in ("sender","receiver")}
    need(a["band"] == b["band"] and all(path[k]==b["path"][k] for k in path))
    mode = tx["mode"]
    edition, row, table = profile["edition"],profile["row_id"],profile["table"]
    need(edition in ("110A","110B","110D") and row.startswith(edition+"-"))
    need(re.fullmatch(r"110[ABD]-(?:[CD]-)?(?:[0-9]{1,5}[A-Z]{1,2}|static-[0-9]+k-wid[0-9]+[A-Z]+|wid[0-9]+[A-Z]+)(?:-(?:1fixed|2f-[0-9]+ms-[0-9p]+hz|awgn|poor|doppler-(?:sweep|shift-[pm]75)))?",row))
    need(re.fullmatch(r"Table (?:[CD]-)?[IVXL]+|[CD]\.6\.[345] \(no table\)",table))
    need(mode == row.split("-",1)[1].replace("C-","C").split("-")[0] or
         (mode.startswith("D") and "-D-" in row and re.search(r"-wid"+mode[1:]+r"(?:-|$)",row)))
    rate = profile["rate_bps"]
    need(type(rate) is int and rate>0)
    if not mode.startswith("D"):
        need(rate==int(re.search("[0-9]+",mode)[0]))
    il = profile["interleaver"]
    suffix = re.search("[A-Z]+$",mode)[0]
    need(il in {"Z":("none",),"S":("short","none"),"M":("medium",),"L":("long",),
                "VL":("very-long",),"US":("ultra-short",)}.get(suffix,()))
    commit,flags = profile["commit"],profile["build_flags"]
    need(re.fullmatch("[0-9a-f]{40}",commit) and isinstance(flags,list) and flags and all(f in FLAGS for f in flags))
    conditions = profile.get("conditions",NA)
    need(conditions in (NA,"quiet","normal","noisy","disturbed","fading"))
    start,end = a["utc_start"],a["utc_end"]
    seconds = (utc(end)-utc(start)).total_seconds()
    need(0 < seconds <= 3600)
    radio = {**tx["radio"],**rx["radio"]}
    radio["tx"].update({k:tx[k] for k in ("drive_dbfs","requested_dbfs","source_peak_dbfs","rms_dbfs")})
    return dict(schema="mARScom-conformance-record/1",record_class="e17-on-air",conformance=False,
                edition=edition,row_id=row,table=table,mode=mode,rate_bps=rate,interleaver=il,
                modem=dict(repository="Alex-Pennington/mARScom-modem",commit=commit,build_flags=flags),
                seeds=dict(data=tx["burst"]),bits_sent=tx["payload_bytes"]*8,bit_errors=rx["bit_errors"],
                pass_line=dict(max_errors=0,basis="exact e17 payload"),result="pass" if rx["exact"] else "fail",
                run_time=dict(start=start,end=end,wall_s=seconds),band=a["band"],path=path,
                conditions=conditions,radio=radio)


def hours(records):
    seen, totals = set(), {}
    last = {}
    for r in sorted(records,key=lambda x:utc(x["run_time"]["start"])):
        need(r["record_class"]=="e17-on-air" and r["result"] in ("pass","fail"))
        seed,commit,mode = r["seeds"]["data"],r["modem"]["commit"],r["mode"]
        need(re.fullmatch("[0-9a-f]{16}",seed) and seed not in seen)
        need(re.fullmatch("[0-9a-f]{40}",commit) and re.fullmatch("[CD]?[0-9]{1,5}[A-Z]{1,2}",mode))
        seen.add(seed)
        start,end = (utc(r["run_time"][k]) for k in ("start","end"))
        length = (end-start).total_seconds()
        need(0 < length <= 3600 and length == r["run_time"]["wall_s"])
        need(start >= last.get(commit,start))
        last[commit] = end
        entry = totals.setdefault((commit,mode),dict(commit=commit,mode=mode,air_us=0,passed_us=0,runs=0))
        us = round(length*1_000_000)
        entry["air_us"] += us
        entry["passed_us"] += us if r["result"]=="pass" else 0
        entry["runs"] += 1
    return [dict(t,hours=t["air_us"]/3_600_000_000,required_hours=1,
                 airtime_met=t["air_us"]>=3_600_000_000) for _,t in sorted(totals.items())]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation",choices=("project","round","hours"))
    parser.add_argument("files",nargs="+",type=Path)
    args = parser.parse_args()
    try:
        parts = [json.loads(f.read_text()) for f in args.files]
        result = hours(parts) if args.operation=="hours" else {"round":record,"project":project}[args.operation](*parts)
        print(json.dumps(result,allow_nan=False,sort_keys=True))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        parser.error("invalid input or inconsistent station records")


if __name__=="__main__":
    main()
