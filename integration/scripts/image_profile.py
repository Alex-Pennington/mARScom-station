# SPDX-License-Identifier: GPL-3.0-or-later
"""Prepare a downstream mkosi tree in build_image.sh's private plan directory."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys


def replace(path, old, new):
    """Fail closed if the pinned factory template changes."""
    text = path.read_text()
    if text.count(old) != 1:
        raise ValueError(f"unexpected factory template: {path.name}")
    path.write_text(text.replace(old, new))


def names(config, field, pattern):
    items = config[field]
    if not isinstance(items, list) or not all(
            isinstance(item, str) and re.fullmatch(pattern, item) for item in items):
        raise ValueError(f"invalid {field}")
    return items


def status_probe(config):
    if ("status_url" in config) == ("status" in config):
        raise ValueError("specify exactly one of status_url or status")
    if "status" in config:
        probe = config["status"]
        if not isinstance(probe, dict) or set(probe) != {"ws", "send"}:
            raise ValueError("status must contain exactly ws and send")
        if not isinstance(probe["send"], dict):
            raise ValueError("status.send must be a JSON object")
        command = json.dumps(probe["send"], allow_nan=False, separators=(",", ":"))
        field, scheme, url = "status.ws", "ws", probe["ws"]
    else:
        field, scheme, url, command = "status_url", "http", config["status_url"], None
    pattern = scheme + r"://127\.0\.0\.1:([1-9][0-9]{0,4})/[a-zA-Z0-9_./-]*"
    match = isinstance(url, str) and re.fullmatch(pattern, url)
    if not match or int(match[1]) > 65535:
        raise ValueError(f"{field} must use {scheme}://127.0.0.1 with port 1-65535 and a path")
    return url, command


def verity_mib(root_mib):
    """Size repart's SHA-256 tree for a full root, including zero padding."""
    mib = 1024**2
    block = 512  # Both data and hash blocks.
    hashes_per_block = block // 32
    blocks = root_mib * mib // block
    total = 1  # Verity superblock.
    while blocks > 1:
        blocks = (blocks + hashes_per_block - 1) // hashes_per_block
        total += blocks
    # Round up to the layout's MiB alignment and reserve one extra MiB of slack.
    return (total * block + mib - 1) // mib + 1


def prepare(profile, plan):
    config = json.loads((profile / "profile.json").read_text())
    status, command = status_probe(config)
    targets = names(config, "targets", r"[a-zA-Z0-9][a-zA-Z0-9_-]*")
    tools = names(config, "tools", r"[a-zA-Z0-9_]+\.py")
    packages = names(config, "packages", r"[a-z0-9][a-z0-9.+-]+")
    units = names(config, "boot_units", r"[a-zA-Z0-9][a-zA-Z0-9_.@-]*\.service")
    if not targets or len(set(units)) < 2 or "gale-kiosk.service" not in units:
        raise ValueError("specify radio targets and boot_units including the host and gale-kiosk.service")
    if "gale_term.py" in tools or "appliance-core" in targets:
        raise ValueError("terminal and core are excluded from a profile")
    for field in ("targets", "tools"):
        (plan / field).write_text("".join(name + "\n" for name in config[field]))

    image = plan / "image"
    extra = image / "mkosi.extra"
    gale = extra / "opt/greybeard-ale"
    systemd = extra / "usr/lib/systemd"
    services = systemd / "system"
    # The downstream supplies its own radio services and ordering. Keep only
    # the platform services (boot assessment and optional SSH).
    for unit in services.glob("*.service"):
        if unit.name not in {"gale-boot-check.service", "gale-ssh-hostkey.service"}:
            unit.unlink()
    for name in ("appliance-core-launch", "gale-term-launch", "gale-selfcheck"):
        (gale / "libexec" / name).unlink()
    (gale / "share/appliance.conf").unlink()
    (extra / "etc/gpm.conf").unlink()
    tmpfiles = extra / "usr/lib/tmpfiles.d/gale.conf"
    tmpfiles.write_text("".join(line for line in tmpfiles.read_text().splitlines(True)
                                if "/local/core " not in line))
    (systemd / "system-preset/10-gale.preset").write_text(
        "enable systemd-networkd.service\nenable gale-boot-check.service\n"
        "enable ssh.service\ndisable ssh.socket\n")

    # Retain the read-only factory's account, masks, SSH and update setup.
    post = image / "mkosi.postinst"
    replace(post, """mkosi-chroot systemctl enable gale-repair-captures.service ale-engine.service ale-scan.service \\
  ale-lqa.service gale-term.service gale-selfcheck.service appliance-core.service""",
            """mkosi-chroot useradd --system --user-group --home-dir /var/lib/gale-kiosk \\
  --no-create-home --shell /usr/sbin/nologin gale-kiosk
mkosi-chroot test -x /usr/lib/chromium/chromium""")
    replace(post, """# The console mouse on tty1 (gpm, /etc/gpm.conf from the extra tree): gale-term reads it
# through curses, which loads libgpm on TERM=linux.
mkosi-chroot systemctl enable gpm.service
""", "")
    packages = ["cage", "polkitd", "libpam-systemd", "libgl1-mesa-dri", "fonts-dejavu-core", *packages]
    replace(image / "mkosi.conf", "        codec2\n        gpm\n",
            "".join(f"        {package}\n" for package in packages))
    # Make room for the offline browser and graphics stack on both A/B slots.
    root_mib = 3072
    for slots, old, size in [
            (("10-root.conf", "12-root-b.conf"), 1536, root_mib),
            (("11-root-verity.conf", "13-root-b-verity.conf"), 128, verity_mib(root_mib))]:
        for slot in slots:
            replace(image / "mkosi.repart" / slot, f"SizeMinBytes={old}M\nSizeMaxBytes={old}M",
                    f"SizeMinBytes={size}M\nSizeMaxBytes={size}M")

    subprocess.run(["bash", plan / "scripts/install_gale_kiosk.sh", "--image-root", extra,
                    "--url", config["kiosk_url"]], check=True)
    if command is not None:
        # Keep arbitrary JSON out of systemd's ExecStart argument expansion.
        (gale / "share/boot-status.json").write_text(command)
    check = gale / "libexec/gale-boot-check"
    shutil.copyfile(Path(__file__).with_name("profile_boot_check.py"), check)
    unit = services / "gale-boot-check.service"
    # Keep the factory ordering before boot-complete and its RequiredBy.
    _, rest = unit.read_text().split("Before=boot-complete.target", 1)
    unit.write_text("[Unit]\nDescription=Appliance boot assessment\nAfter=" + " ".join(units)
                    + "\nBefore=boot-complete.target" + rest)
    replace(unit, "ExecStart=/opt/greybeard-ale/libexec/gale-boot-check",
            "ExecStart=/opt/greybeard-ale/libexec/gale-boot-check " + status + " " + " ".join(units))

    # Payload is trusted image content. Preserve modes and symlinks without
    # following links back into the caller's filesystem.
    payload = profile / "root"
    if plan.is_relative_to(payload.resolve()):
        raise ValueError("keep --work-dir outside the payload")
    if not any((payload / "usr/lib/systemd/system-preset").glob("*.preset")):
        raise ValueError("supply a systemd preset for the host and kiosk")
    for path in payload.rglob("*"):
        dest = extra / path.relative_to(payload)
        if dest.exists() and (path.is_symlink() or not path.is_dir() or not dest.is_dir()):
            raise ValueError(f"payload conflicts with factory file: {dest}")
    shutil.copytree(payload, extra, dirs_exist_ok=True, symlinks=True)
    for name in units:
        if not (services / name).is_file():
            raise ValueError(f"missing boot unit: {name}")
    # Apply the same preset rules mkosi will use and catch disabled boot
    # prerequisites at build time, before they could strand a counted boot.
    with post.open("a") as stream:
        for name in units:
            stream.write(f"mkosi-chroot systemctl preset {name}\n")
            stream.write(f"mkosi-chroot systemctl is-enabled {name}\n")


if __name__ == "__main__":
    try:
        prepare(*map(Path, sys.argv[1:]))
    except (ValueError, KeyError, TypeError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(f"image profile: {error}")
