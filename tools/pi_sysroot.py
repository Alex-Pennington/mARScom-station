#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""pi_sysroot: an arm64 sysroot of Debian 13 (trixie) packages for tools/build_pi_scan.sh, from the Debian
archive, every file checked.

  python3 -I tools/pi_sysroot.py --out DIR --cache DIR [--mirror URL] [--suite trixie]
                                 [--keyring FILE] [--root PKG ...]

The archive's InRelease is verified with gpgv against the Debian archive keyring (a good signature from one of its
keys, and no bad one); main/binary-arm64/Packages.xz is checked against the SHA256 the signed InRelease gives; each
.deb against the SHA256 and size the Packages index gives. The packages are the roots (glibc and its development
files, the C++ runtime, librtlsdr and its development files) and everything they depend on, the first alternative the
index has. They unpack into --out with the merged-usr symlinks (/lib, /bin, /sbin to usr/), and every absolute
symlink is made relative so it resolves inside the sysroot. --out is replaced; downloads stay in --cache.
manifest.json in --out names each package, its version and its .deb's SHA256.

Raspberry Pi OS trixie takes these packages from Debian (its own archive carries no rtl-sdr and a rebuilt libc6 of
the same glibc); its archive key is not on this host, so its index is not read here.

Exit: 0 done; 1 a check failed or a download did not finish; 2 bad use.
"""
import argparse
import hashlib
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import urllib.request

MIRROR = "https://deb.debian.org/debian"
SUITE = "trixie"
KEYRING = "/usr/share/keyrings/debian-archive-keyring.gpg"
ROOTS = ("libc6-dev", "libgcc-s1", "libstdc++6", "librtlsdr-dev")
MERGED_USR = ("lib", "bin", "sbin")
AGENT = "greybeard-ale-pi-sysroot"


class Failed(Exception):
    pass


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def fetch(url, dest):
    tmp = dest + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": AGENT})
    try:
        with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f)
    except OSError as e:
        raise Failed(f"{url}: {e}")
    os.replace(tmp, dest)


def verify_inrelease(path, keyring, out):
    """The signed text of InRelease at out, when gpgv finds a good signature by a key of keyring and no bad one."""
    if not os.path.isfile(keyring):
        raise Failed(f"no keyring {keyring} (apt install debian-archive-keyring)")
    p = subprocess.run(["gpgv", "--status-fd", "1", "--keyring", keyring, "--output", out, path],
                       capture_output=True, text=True)
    status = p.stdout
    if "[GNUPG:] VALIDSIG" not in status or "[GNUPG:] BADSIG" in status:
        raise Failed(f"{os.path.basename(path)}: no good signature from the Debian archive keyring")
    return open(out, encoding="utf-8").read()


def release_hash(text, name):
    """(sha256, size) of name in a Release file's SHA256 section."""
    sect = False
    for line in text.splitlines():
        if not line.startswith(" "):
            sect = line.startswith("SHA256:")
            continue
        if sect:
            h, size, n = line.split()
            if n == name:
                return h, int(size)
    raise Failed(f"the Release file lists no {name}")


def parse_packages(text):
    """{name: fields} from a Packages index (deb822); the highest version is not sorted out: the index has one."""
    pkgs = {}
    for para in text.split("\n\n"):
        f, key = {}, None
        for line in para.splitlines():
            if line.startswith((" ", "\t")) and key:
                f[key] += "\n" + line.strip()
            elif ":" in line:
                key, _, v = line.partition(":")
                f[key] = v.strip()
        if "Package" in f:
            pkgs[f["Package"]] = f
    return pkgs


def providers(pkgs):
    prov = {}
    for name, f in sorted(pkgs.items()):
        for p in (f.get("Provides") or "").split(","):
            p = re.sub(r"\(.*?\)", "", p).strip()
            if p:
                prov.setdefault(p, []).append(name)
    return prov


def dep_names(field):
    """[[alternative name, ...], ...] from a Depends field."""
    groups = []
    for grp in (field or "").split(","):
        alts = []
        for alt in grp.split("|"):
            n = re.sub(r"\(.*?\)|\[.*?\]|<.*?>", "", alt).strip()
            n = n.split(":")[0]
            if n:
                alts.append(n)
        if alts:
            groups.append(alts)
    return groups


def resolve(pkgs, roots):
    """The packages roots need, by name, in the order found: each Depends and Pre-Depends group by its first
    alternative the index has, itself or by a package that provides it."""
    prov = providers(pkgs)
    want, todo = [], list(roots)
    while todo:
        name = todo.pop(0)
        if name in want:
            continue
        if name not in pkgs:
            raise Failed(f"the index has no package {name}")
        want.append(name)
        f = pkgs[name]
        for grp in dep_names(f.get("Pre-Depends")) + dep_names(f.get("Depends")):
            pick = next((a for a in grp if a in pkgs), None) or next((prov[a][0] for a in grp if a in prov), None)
            if pick is None:
                raise Failed(f"{name} depends on {' | '.join(grp)}, which the index does not have")
            todo.append(pick)
    return want


def relink(root):
    """Every absolute symlink under root made relative, so it resolves inside root. Returns how many."""
    n = 0
    for d, dirs, files in os.walk(root):
        for e in dirs + files:
            p = os.path.join(d, e)
            if os.path.islink(p):
                t = os.readlink(p)
                if t.startswith("/"):
                    os.unlink(p)
                    os.symlink(os.path.relpath(os.path.join(root, t.lstrip("/")), d), p)
                    n += 1
    return n


def unpack(deb, root):
    """deb's files into root, the merged-usr symlinks kept (tar --keep-directory-symlink)."""
    a = subprocess.Popen(["dpkg-deb", "--fsys-tarfile", deb], stdout=subprocess.PIPE)
    b = subprocess.run(["tar", "-x", "--keep-directory-symlink", "--no-same-owner", "-C", root], stdin=a.stdout,
                       capture_output=True)
    a.stdout.close()
    if a.wait() != 0 or b.returncode != 0:
        raise Failed(f"{os.path.basename(deb)} did not unpack: {b.stderr.decode(errors='replace')[-300:]}")


def build(out, cache, mirror=MIRROR, suite=SUITE, keyring=KEYRING, roots=ROOTS, log=print):
    os.makedirs(cache, exist_ok=True)
    inrel = os.path.join(cache, f"{suite}-InRelease")
    fetch(f"{mirror}/dists/{suite}/InRelease", inrel)
    release = verify_inrelease(inrel, keyring, inrel + ".verified")
    want_h, want_n = release_hash(release, "main/binary-arm64/Packages.xz")
    idx = os.path.join(cache, f"{suite}-main-arm64-Packages.xz")
    fetch(f"{mirror}/dists/{suite}/main/binary-arm64/Packages.xz", idx)
    if os.path.getsize(idx) != want_n or sha256_file(idx) != want_h:
        raise Failed("Packages.xz does not match the signed Release file")
    pkgs = parse_packages(lzma.open(idx).read().decode("utf-8"))
    names = resolve(pkgs, roots)
    log(f"pi_sysroot: {suite} arm64, {len(names)} packages for {', '.join(roots)}")
    if os.path.lexists(out):
        shutil.rmtree(out)
    os.makedirs(os.path.join(out, "usr"))
    for d in MERGED_USR:
        os.makedirs(os.path.join(out, "usr", d), exist_ok=True)
        os.symlink(os.path.join("usr", d), os.path.join(out, d))
    manifest = []
    for name in names:
        f = pkgs[name]
        deb = os.path.join(cache, os.path.basename(f["Filename"]))
        if not (os.path.isfile(deb) and sha256_file(deb) == f["SHA256"]):
            fetch(f"{mirror}/{f['Filename']}", deb)
        if os.path.getsize(deb) != int(f["Size"]) or sha256_file(deb) != f["SHA256"]:
            raise Failed(f"{os.path.basename(deb)} does not match the Packages index")
        unpack(deb, out)
        manifest.append({"package": name, "version": f["Version"], "sha256": f["SHA256"]})
    for d in MERGED_USR:
        if not os.path.islink(os.path.join(out, d)):
            raise Failed(f"a package replaced the /{d} symlink")
    n = relink(out)
    with open(os.path.join(out, "manifest.json"), "w") as fh:
        json.dump({"suite": suite, "mirror": mirror, "roots": list(roots), "packages": manifest}, fh, indent=1)
    log(f"pi_sysroot: unpacked into {out}; {n} absolute symlinks made relative")
    return manifest


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pi_sysroot.py", description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--cache", required=True)
    ap.add_argument("--mirror", default=MIRROR)
    ap.add_argument("--suite", default=SUITE)
    ap.add_argument("--keyring", default=KEYRING)
    ap.add_argument("--root", action="append", help="a root package (repeatable; default: " + " ".join(ROOTS) + ")")
    try:
        a = ap.parse_args(argv)
    except SystemExit as x:
        return 0 if x.code == 0 else 2
    for p in (a.out, a.cache):
        if re.match(r"^/(tmp|var/tmp|dev/shm)(/|$)", os.path.abspath(p)):
            print(f"pi_sysroot: {p}: never under /tmp, /var/tmp or /dev/shm", file=sys.stderr)
            return 2
    try:
        build(os.path.abspath(a.out), os.path.abspath(a.cache), a.mirror, a.suite, a.keyring,
              tuple(a.root) if a.root else ROOTS)
    except Failed as e:
        print(f"pi_sysroot: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
