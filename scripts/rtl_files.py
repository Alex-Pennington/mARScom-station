# SPDX-License-Identifier: GPL-3.0-or-later
"""Inventory installer-owned files in the user's receiver tree. Never follow links or visit local/."""
import hashlib
import json
from pathlib import Path
import re
import sys


SCRIPTS = ("ale_scan_alpha.sh", "station_scan.sh", "ale_engine_station.sh",
           "lib_store.sh", "ale_records_station.sh", "ale_catchup_station.sh",
           "station_values.py", "rtlsdr.enabled")


def inventory_digest(entries):
    # Bind the inventory to its installed file set, independent of later
    # controller checkout changes and JSON formatting.
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def inventory(root, units):
    if root.is_symlink():
        sys.exit(f"Refusing a linked receiver tree: {root}")
    for name in ("build", "plans", "scripts", "tools"):
        folder = root / name
        if folder.is_symlink():
            sys.exit(f"Refusing a linked receiver directory: {folder}")
        if folder.is_dir():
            yield folder
        for path in folder.rglob("*"):
            if path.is_symlink():
                sys.exit(f"Refusing a link in the receiver tree: {path}")
            if (path.is_file() or path.is_dir()) and "__pycache__" not in path.parts:
                yield path
    for path in units:
        if path.is_symlink():
            sys.exit(f"Refusing a linked unit: {path}")
        if path.is_file():
            yield path


def supplied_files(root, tree):
    """Map copy destinations to installer inputs, never to post-build bytes."""
    station = Path(__file__).resolve().parents[1]
    for folder in ("plans", "tools"):
        yield root / folder, None
        for source in (tree / folder).rglob("*"):
            if "__pycache__" in source.parts:
                continue
            if source.is_symlink():
                sys.exit(f"Refusing a linked receiver input: {source}")
            yield root / source.relative_to(tree), source if source.is_file() else None
    yield root / "scripts", None
    yield root / "build", None
    for name in SCRIPTS:
        if name == "rtlsdr.enabled":
            continue
        base = station / "examples" if name == "ale_scan_alpha.sh" else station
        yield root / "scripts" / name, base / "scripts" / name
    yield root / "tools/scan_set.py", station / "tools/scan_set.py"


def generated_files(root, units, build):
    for name in ("ale-scan", "ale-engine"):
        yield root / "build" / name, build / name
    yield root / "scripts/rtlsdr.enabled", build / "rtlsdr.enabled"
    for unit in units:
        yield unit, build / unit.name


def load_inventory(manifest, root, units):
    try:
        owned = json.loads(manifest.read_text())
        if not isinstance(owned, dict) or not owned:
            raise ValueError
        if "inventory_sha256" in owned:
            expected = owned.pop("inventory_sha256")
            if not owned or inventory_digest(owned) != expected:
                raise ValueError
        for name, digest in owned.items():
            path = Path(name)
            if path not in units and not any(path.is_relative_to(root / d)
                                             for d in ("build", "plans", "scripts", "tools")):
                raise ValueError
            if ".." in path.parts or (digest is not None and
                                     (not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest))):
                raise ValueError
        if (manifest.parent / "receiver.stamp").exists():
            # Older inventories lack a checksum. Check the fixed outputs shared
            # by both installers, even if the source checkout is unavailable.
            required = [*units, root / "build/ale-scan", root / "build/ale-engine",
                        root / "tools/scan_set.py", root / "plans/amateur/hfn-rtlsdr"]
            required.extend(root / "scripts" / name for name in SCRIPTS)
            for path in required:
                if owned.get(str(path)) is None:
                    raise ValueError
        return owned
    except (OSError, ValueError):
        sys.exit(f"Missing or invalid RTL-SDR inventory: {manifest}. Restore it before continuing.")


def main(action, state, root, tree, build, *units):
    manifest = state / "rtl-files.json"
    before = state / "rtl-before.json"
    # A package failure can precede the first copy. Only this explicit marker
    # permits removal without an inventory, never a completed installation.
    pending = state / "rtl-no-files"
    early = (pending.is_file() and not manifest.exists()
             and not (state / "receiver.stamp").exists())
    if early and action in ("validate", "remove"):
        if any(p.exists() for p in (*units, root / "build", root / "scripts")):
            sys.exit("Incomplete RTL-SDR installation: missing inventory.")
        return
    fresh = action == "before" and not (state / "owns-receiver").exists()
    owned = {} if fresh or early else load_inventory(manifest, root, units)
    current = {str(p): None if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest()
               for p in inventory(root, units)}
    if action == "before":
        expected = {str(path): hashlib.sha256(source.read_bytes()).hexdigest() if source else None
                    for path, source in supplied_files(root, tree)}
        targets = expected.keys() | {str(p) for p, _ in generated_files(root, units, build)}
        for path, digest in current.items():
            if path in owned and owned[path] != digest:
                sys.exit(f"Receiver file changed locally: {path}")
            if path not in owned and digest is not None and path in targets:
                sys.exit(f"Receiver file already exists: {path}")
        # Keep pre-existing directories out of the installer's inventory.
        before.write_text(json.dumps({p: h for p, h in expected.items()
                                      if p not in current or p in owned}))
        if fresh:
            if manifest.exists():
                sys.exit("Unexpected RTL-SDR inventory. Check the previous installation.")
            pending.touch()
    elif action == "after":
        expected = owned | json.loads(before.read_text())
        for path, source in generated_files(root, units, build):
            if source.is_file():
                expected[str(path)] = hashlib.sha256(source.read_bytes()).hexdigest()
        # On a failed update an old output may still be in place.
        new = {p: owned[p] if p in owned and current[p] == owned[p] else expected[p]
               for p in current.keys() & expected.keys()}
        if not new:
            return
        temporary = manifest.with_suffix(".tmp")
        new["inventory_sha256"] = inventory_digest(new)
        temporary.write_text(json.dumps(new))
        temporary.replace(manifest)
        pending.unlink(missing_ok=True)
        before.unlink()
    elif action == "validate":
        if any(str(p) not in owned for p in units if p.exists()):
            sys.exit("Incomplete RTL-SDR inventory: refusing to stop unowned units.")
    elif action == "remove":
        # Only unlink paths discovered here. Never use the manifest as a source of paths.
        for path, digest in current.items():
            if digest is not None and owned.get(path) == digest:
                Path(path).unlink()
        for path in sorted(current.keys() & owned.keys(), reverse=True):
            if current[path] is None and owned[path] is None and not any(Path(path).iterdir()):
                Path(path).rmdir()


if __name__ == "__main__":
    main(sys.argv[1], *map(Path, sys.argv[2:]))
