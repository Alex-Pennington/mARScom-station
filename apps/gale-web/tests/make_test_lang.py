#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""The test language zz: a made-up language that proves the language mechanism of #166 and is never shipped.

  python3 -I tests/make_test_lang.py            writes tests/test-lang/zz/
  python3 -I tests/make_test_lang.py --check    exit 1 when a written file differs from what it makes

It is made from the English words (lang/en), so it follows them as they change, and it differs from them in
the three ways a real language will:

  words      each vowel carries an accent, so no word is English and a test that reads a word from a literal fails;
  order      the entries of REORDER give their two slots in the other order ("{a} of {b}" is "{b} of {a}"), which the
             sheet allows because slots are named; only these, because the walks build some lines from several
             entries and a reordered one would be a line the walk did not expect;
  gaps       the formats in SWITCHES are left to the profile, and one entry in every GAP is left out, so the screens draw it in English and say so (data-text-lang), and
             the whole classic profile is left out, so a profile a language does not word is English throughout.

The files are tests/test-lang/zz/<profile>/<group>.json, canonical JSON like the sheets. The bundle never
holds them (src/test-lang.ts is imported by a dev build only), and no core row offers zz as a choice: the stub's URL
(?lang=zz) sets the stub's own row, which the real core would refuse.
"""
import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
WEB = REPO
CODE = "zz"
PROFILES = ("new",)  # the profiles zz words; any other is English throughout
GAP = 23
ACCENT = str.maketrans("aeiouyAEIOUY", "áéíóúýÁÉÍÓÚÝ")
SLOT = re.compile(r"\{\w+\}")
# Entries on BBS screens, which the task walk does not read, kept in the walks' own words by being left alone elsewhere.
REORDER = ("bbs-acts.alias-stands", "bbs-acts.lost")
# Formats that switch how the screen draws a value (the profile's choice), not words: a language leaves them to the profile.
SWITCHES = ("radio-heard-form",)


def zz(words, reorder=False):
    """English words in the test language: the vowels accented outside the {slots}, two slots in the other order."""
    parts = re.split(r"(\{\w+\})", words)
    slots = [p for p in parts if SLOT.fullmatch(p)]
    if reorder and len(set(slots)) == 2 and len(slots) == 2:
        slots.reverse()
        it = iter(slots)
        parts = [next(it) if SLOT.fullmatch(p) else p for p in parts]
    return "".join(p if SLOT.fullmatch(p) else p.translate(ACCENT) for p in parts)


def make():
    """{ relative path under the test language's directory: file text }."""
    out = {}
    for p in PROFILES:
        src = os.path.join(WEB, "lang", "en", p)
        for fn in sorted(os.listdir(src)):
            with open(os.path.join(src, fn), encoding="utf-8") as f:
                en = json.load(f)
            text = {}
            for i, tag in enumerate(sorted(en.get("text", {}))):
                if i % GAP != GAP - 1:
                    text[tag] = zz(en["text"][tag], tag in REORDER)
            formats = {k: zz(v) for k, v in en.get("formats", {}).items() if k not in SWITCHES}
            doc = {"formats": formats, "text": text}
            out[f"{p}/{fn}"] = json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    base = os.path.join(WEB, "tests", "test-lang", CODE)
    want = make()
    have = set()
    bad = []
    if os.path.isdir(base):
        for p in sorted(os.listdir(base)):
            for fn in sorted(os.listdir(os.path.join(base, p))):
                have.add(f"{p}/{fn}")
    for rel in sorted(have - set(want)):
        bad.append(f"{rel}: not made any more")
    for rel, text in sorted(want.items()):
        path = os.path.join(base, rel)
        if a.check:
            try:
                with open(path, encoding="utf-8") as f:
                    if f.read() != text:
                        bad.append(f"{rel}: differs from what it makes")
            except OSError:
                bad.append(f"{rel}: missing")
        else:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
    if a.check:
        for b in bad:
            print(b, file=sys.stderr)
        return 1 if bad else 0
    for rel in sorted(have - set(want)):
        os.remove(os.path.join(base, rel))
    print(f"wrote {len(want)} files under {os.path.relpath(base, REPO)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
