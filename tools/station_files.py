#!/usr/bin/env python3
"""Station files mirror checkout paths under GALE_STATION_FILES."""
import argparse
import filecmp
import os
from pathlib import Path
import shutil
import sys

REPO = Path(__file__).absolute().parent.parent
CONFIG = "station_private/config.json"
FILES = (
    CONFIG,
    "station_private/fixtures/gale-rx-gangleri.service",
    "station_private/fixtures/gale-rx-har.service",
    "deploy/munin/gale-recorded-decode@.service",
    "deploy/munin/gale-recorded-decode@.timer",
    "deploy/munin/run.sh",
    "deploy/stations/gangleri.map",
    "deploy/stations/har.map",
    "deploy/units/gale-roundtrip-preflight.service",
    "deploy/units/gale-roundtrip-start.path",
    "deploy/units/gale-roundtrip.service",
    "deploy/units/gale-roundtrip.tmpfiles",
    "deploy/units/gale-rx-gangleri.service",
    "deploy/units/gale-rx-har.service",
    "deploy/units/gale-rx-payload-tx-gangleri.conf",
    "deploy/units/gale-rx-payload-tx-har.conf",
    "plans/radios-har.json",
    "plans/radios.json",
    "results/station-characterization/gangleri/gangleri-20261205T0546Z.json",
    "results/station-characterization/gangleri/gangleri-20261206T0640Z.json",
    "results/station-characterization/gangleri/gangleri-20261215T1717Z.json",
    "results/station-characterization/har/har-20261205T0546Z.json",
    "results/station-characterization/har/har-20261206T0640Z.json",
    "results/station-characterization/har/har-20261215T1717Z.json",
    "scripts/ale_scan_gangleri.sh",
    "scripts/become_gangleri.sh",
    "scripts/deploy_gangleri.sh",
    "scripts/install_rx_root_gangleri.sh",
    "scripts/migrate_munin_records.sh",
    "scripts/station_build_voror.sh",
    "scripts/station_setup.sh",
    "scripts/units/gale-appa-tx-ft897d.service",
    "scripts/units/gale-appa-tx.service",
    "scripts/units/gale-live-110a-ft897d.service",
    "scripts/units/gale-live-110a.service",
    "scripts/units/gale-live-110d-ft897d.service",
    "scripts/units/gale-live-110d.service",
    "scripts/units/gale-rtp-send-ft897d.service",
)


def directory():
    return Path(os.environ.get("GALE_STATION_FILES") or
                "~/.local/share/greybeard-ale/station-files").expanduser().absolute()


def resolve(rel, repo=REPO):
    """Read the operator's mirror first, including on an old checkout."""
    rel = Path(rel)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"expected a checkout-relative station file: {rel}")
    for root in (directory(), Path(repo)):
        path = root / rel
        if path.is_file():
            return path
    raise FileNotFoundError(f"missing {rel} in {directory()} (GALE_STATION_FILES) or {repo}")


def seed(source):
    pending = []
    for rel in FILES:
        src, dst = source / rel, directory() / rel
        if not src.is_file():
            continue
        if src.is_symlink() or dst.is_symlink():
            raise ValueError(f"refusing symlink for {rel}")
        if dst.exists():
            if not filecmp.cmp(src, dst, shallow=False):
                raise ValueError(f"refusing to overwrite different file {dst}")
        else:
            pending.append((src, dst))
    for src, dst in pending:
        dst.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with dst.open("xb") as out, src.open("rb") as inp:
            os.fchmod(out.fileno(), 0o700 if src.stat().st_mode & 0o111 else 0o600)
            shutil.copyfileobj(inp, out)
        print(f"seeded {dst}")


def bundled_resolver():
    """Isolated Python on a station receives the resolver on stdin too."""
    return (b"import sys, types\nsf=types.ModuleType('station_files')\n"
            b"sf.__file__='station_files.py'\nsys.modules['station_files']=sf\nexec(" +
            repr(Path(__file__).read_bytes()).encode() + b",sf.__dict__)\n")


def bundled_helper():
    return bundled_resolver() + (REPO / "tools/deploy_station.py").read_bytes()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("seed").add_argument("--from", type=Path, dest="source", required=True)
    sub.add_parser("check")
    sub.add_parser("resolve").add_argument("path")
    sub.add_parser("helper")
    args = parser.parse_args(argv)
    try:
        if args.command == "seed":
            if not args.source.is_dir():
                parser.error(f"no source checkout at {args.source}")
            seed(args.source)
        elif args.command == "resolve":
            print(resolve(args.path))
        elif args.command == "helper":
            sys.stdout.buffer.write(bundled_helper())
        else:
            print(directory())
            missing = False
            for rel in FILES:
                present = (directory() / rel).is_file()
                print("present" if present else "missing", rel)
                missing |= not present
            return int(missing)
    except (OSError, ValueError) as ex:
        parser.error(str(ex))
    return 0


if __name__ == "__main__":
    sys.exit(main())
