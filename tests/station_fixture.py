# SPDX-License-Identifier: GPL-3.0-or-later
"""Synthetic settings for the shipped deployment templates, including isolated test runs."""

CONFIG = {
    "repo_dir": "/example/repos",
    "suite_url": "https://example.invalid/suite.git",
    "core_archive": "example.invalid:/example/core",
    "worker_host": "worker.example.invalid",
    "bin_from": "decoder.example.invalid",
    "store": "fixture:radio",
    "wwv": "~/example/build/wwv_live",
    "gangleri_user": "stationa",
    "har_user": "stationb",
    "gangleri_bin": "stationa-bin",
    "har_bin": "stationb-bin",
}

for station in ("gangleri", "har"):
    path = "~/.local/share/greybeard-ale/private/rx-sched/gale-rx.conf"
    CONFIG[station + "_recording"] = (f"key {path} recorded-decode-worker no\n"
                                     f"key {path} recorded-decode-services example")


def example_tree():
    """Give offline tests the legacy names they exercise, using only examples."""
    import json
    from pathlib import Path
    import tempfile

    if hasattr(example_tree, "temp"):
        return example_tree.temp.name
    example_tree.temp = tempfile.TemporaryDirectory(prefix="station-example-")
    root = Path(example_tree.temp.name)
    repo = Path(__file__).resolve().parents[1]

    def legacy(text):
        for example, name in (("alpha", "gangleri"), ("bravo", "har"), ("compute", "munin"),
                              ("operatora", "stationa"), ("operatorb", "stationb")):
            for src, dst in ((example, name), (example.title(), name.title()), (example.upper(), name.upper())):
                text = text.replace(src, dst)
        return text

    examples = repo / "examples"
    for folder in ("deploy", "plans", "scripts", "station_private/fixtures"):
        for file in (examples / folder).rglob("*"):
            if file.is_file():
                dest = root / legacy(str(file.relative_to(examples)))
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(legacy(file.read_text()))
                dest.chmod(file.stat().st_mode)
    for folder in ("deploy/units", "scripts", "plans"):
        for file in (repo / folder).iterdir():
            dest = root / folder / file.name
            if not dest.exists():
                dest.symlink_to(file)
    (root / "CMakeLists.txt").symlink_to(repo / "CMakeLists.txt")  # plain-tree installer check
    (root / "tools").symlink_to(repo / "tools")
    (root / "docs").symlink_to(repo / "docs")
    (root / "station_private").mkdir(exist_ok=True)
    (root / "station_private/config.json").write_text(json.dumps(CONFIG))
    return str(root)


def isolate_station_files(case, root=None):
    """Keep resolver calls and child processes inside the test's station tree."""
    import os
    from unittest import mock

    case.enterContext(mock.patch.dict(os.environ, GALE_STATION_FILES=str(root or example_tree())))
