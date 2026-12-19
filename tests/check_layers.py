"""Reject new native dependencies outside a module. Run from any directory."""
import ast
import json
import re
import sys
from pathlib import Path

INCLUDE = re.compile(r'^\s*#\s*include\s*([<"])([^">]+)[">]', re.M)


def imports(path):
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom):
            yield "." * node.level + (node.module or "")


def violations(root, policy):
    for name, allowed_imports in policy.get("python_imports", {}).items():
        for dependency in sorted(set(imports(root.parent / name)) - set(allowed_imports)):
            yield f"{name} -> {dependency}"
    owners = policy["modules"]
    allowed = policy["allowed_external_includes"]
    paths = {p.relative_to(root).as_posix(): p for p in root.rglob("*")
             if p.suffix in {".h", ".hh", ".hpp", ".cpp", ".cc", ".c", ".cxx", ".inl"}}
    for name in sorted(set(paths) ^ set(owners)):
        yield f"source and module registry disagree: {name}"
    for name, path in paths.items():
        for delimiter, target in INCLUDE.findall(path.read_text()):
            if delimiter == "<" and target not in paths and (
                    "/" not in target or target.startswith(("arpa/", "netinet/", "openssl/", "sys/"))):
                continue
            if target in owners and owners[target] == owners.get(name):
                continue
            if target not in allowed.get(name, []):
                yield f"{name} ({owners.get(name)}) -> {target} ({owners.get(target, 'external')})"


if __name__ == "__main__":
    here = Path(__file__).resolve().parent
    errors = list(violations(here.parent / "src", json.loads((here / "layers.json").read_text())))
    if errors:
        sys.exit("Unapproved layer dependencies or files:\n" + "\n".join(errors))
