# SPDX-License-Identifier: GPL-3.0-or-later
"""Inventory installer-owned files in the user's receiver tree. Never follow links or visit local/."""
import hashlib
import json
from pathlib import Path
import sys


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


def main(action, state, root, tree, *units):
    manifest = state / "rtl-files.json"
    before = state / "rtl-before.json"
    owned = json.loads(manifest.read_text()) if manifest.exists() else {}
    current = {str(p): None if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest()
               for p in inventory(root, units)}
    if action == "before":
        for path, digest in current.items():
            if path in owned and owned[path] != digest:
                sys.exit(f"Receiver file changed locally: {path}")
            if path not in owned and digest is not None:
                p = Path(path)
                if p in units or (tree / p.relative_to(root)).is_file():
                    sys.exit(f"Receiver file already exists: {path}")
        before.write_text(json.dumps(list(current)))
    elif action == "after":
        existing = set(json.loads(before.read_text()))
        new = {p: h for p, h in current.items() if p in owned or p not in existing}
        temporary = manifest.with_suffix(".tmp")
        temporary.write_text(json.dumps(new))
        temporary.replace(manifest)
        before.unlink()
    elif action == "remove":
        # Only unlink paths discovered here. Never use the manifest as a source of paths.
        for path, digest in current.items():
            if digest is not None and owned.get(path) == digest:
                Path(path).unlink()
        for path in sorted(current.keys() & owned.keys(), reverse=True):
            if current[path] is None and owned[path] is None and not any(Path(path).iterdir()):
                Path(path).rmdir()
        manifest.unlink(missing_ok=True)
        before.unlink(missing_ok=True)


if __name__ == "__main__":
    main(sys.argv[1], *map(Path, sys.argv[2:]))
