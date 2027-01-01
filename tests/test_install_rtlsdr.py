# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline checks for install.sh's receiver stage. No system directories or devices are changed."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "scripts/install.sh"
DEFINITIONS = INSTALL.read_text().split("\nexec 3>&1 4>&2")[0]
# Keep the parser, stage functions, unit generators, ownership checks and copying.
STUBS = r'''
mkdir -p "$STATE" "$HOME/usb"
LOG=$STATE/test.log
TREE=$STATION_SRC
TABLES=$HOME/etc
RTL_BLOCK=$HOME/blacklist RTL_USB=$HOME/usb.rules
pin() { echo pin; }
radio_stamp() { echo "${REV:-1}"; }
install_packages() { echo "packages $*"; [[ ! -f $HOME/fail-packages ]] || exit 81; }
if [[ -f $HOME/check-sdrplay ]]; then
    driver_there() { return 0; }
    ((RTL == 0)) && receiver_wanted && receiver_available
    exit $?
fi
put() { if ((DRY)); then cat >/dev/null; else cat >"$1"; fi; }
sudo() {
    case $1 in
        udevadm) echo "$*" ;;
        rm) [[ $3 == "$RTL_BLOCK" || $3 == "$RTL_USB" ]] && command rm -- "$3" ;;
        *) exit 80 ;;
    esac
}
systemctl() { echo "$*" >>"$HOME/systemctl"; }
ldd() { echo "librtlsdr.so.0 => /usr/lib/librtlsdr.so.0"; }
cmake() {
    echo "$*" >>"$HOME/cmake"
    [[ ! -e $HOME/fail-build ]] || return 1
    if [[ $1 == --build ]]; then
        if [[ -f $HOME/save-plan ]]; then echo mine >"$RECV/plans/my-plan"; fi
        if [[ -f $HOME/edit-plan ]]; then
            echo edited >"$RECV/plans/amateur/hfn"
            echo edited >"$RECV/tools/scan_set.py"
            echo edited >"$RECV/scripts/lib_store.sh"
        fi
        for name in ale-scan ale-engine; do
            printf '#!/bin/sh\necho "$@" >"$HOME/started"\n' >"$2/$name"
            chmod +x "$2/$name"
        done
    fi
}
receiver_preflight
receiver_possible
if ((REMOVE_RTL)); then
    ((RTL)) || exit 0
    rtl_remove
elif receiver_ok; then
    echo unchanged
else
    work_receiver
    ((DRY)) || receiver_ok || exit 90
fi
'''


class Receiver(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.recv = self.home / "greybeard-ale"
        self.unit = self.home / ".config/systemd/user/ale-scan.service"
        self.usb = self.home / "usb"
        self.env = dict(os.environ, HOME=str(self.home), MARSCOM_SYSFS_USB=str(self.usb))

    def install(self, *args, fail=False, rev="1"):
        result = subprocess.run(["bash", "-c", DEFINITIONS.replace("${BASH_SOURCE[0]}", "$0") + STUBS, str(INSTALL), *args],
                                env=dict(self.env, REV=rev), text=True, capture_output=True, timeout=40)
        self.assertEqual(bool(result.returncode), fail, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def test_plan_saved_during_build(self):
        (self.home / "save-plan").touch()
        self.install("--rtlsdr")
        self.install("--remove-rtlsdr")
        self.assertEqual((self.recv / "plans/my-plan").read_text().strip(), "mine")

    def test_supplied_plan_edited_during_build(self):
        (self.home / "edit-plan").touch()
        self.install("--rtlsdr")
        plan = self.recv / "plans/amateur/hfn"
        self.assertEqual(plan.read_bytes(), b"edited\n")
        self.install("--remove-rtlsdr")
        self.assertEqual(plan.read_bytes(), b"edited\n")
        for name in ("tools/scan_set.py", "scripts/lib_store.sh"):
            self.assertEqual((self.recv / name).read_bytes(), b"edited\n")
        self.assertFalse((self.recv / "plans/amateur/hfn-rtlsdr").exists())

    def test_partial_inventory_blocks_teardown(self):
        self.install("--rtlsdr")
        state = self.home / ".local/state/marscom-install"
        inventory = state / "rtl-files.json"
        saved = inventory.read_bytes()
        trace = self.home / "systemctl"
        trace.write_text("")
        for name in ("scripts/station_scan.sh", "tools/scan_set.py", "plans/amateur/hfn"):
            partial = json.loads(saved)
            del partial[str(self.recv / name)]
            inventory.write_text(json.dumps(partial))
            self.assertIn("inventory", self.install("--remove-rtlsdr", fail=True))
            self.assertEqual(trace.read_text(), "")
            for path in (state / "owns-receiver", state / "receiver.stamp", self.unit,
                         self.home / "usb.rules", self.recv / name, self.recv / "build/ale-scan"):
                self.assertTrue(path.exists(), path)
        inventory.write_bytes(saved)
        self.install("--remove-rtlsdr")
        self.assertFalse((self.recv / "scripts/station_scan.sh").exists())
        self.install("--rtlsdr")

    def test_legacy_inventory_requires_launcher(self):
        self.install("--rtlsdr")
        inventory = self.home / ".local/state/marscom-install/rtl-files.json"
        entries = json.loads(inventory.read_text())
        entries.pop("inventory_sha256")
        launcher = str(self.recv / "scripts/station_scan.sh")
        digest = entries.pop(launcher)
        inventory.write_text(json.dumps(entries))
        trace = self.home / "systemctl"
        trace.write_text("")
        self.assertIn("inventory", self.install("--remove-rtlsdr", fail=True))
        self.assertEqual(trace.read_text(), "")
        entries[launcher] = digest
        inventory.write_text(json.dumps(entries))
        self.install("--remove-rtlsdr")
        self.assertFalse(Path(launcher).exists())

    def test_inventory_required_before_teardown(self):
        self.install("--rtlsdr")
        state = self.home / ".local/state/marscom-install"
        inventory = state / "rtl-files.json"
        saved = inventory.read_bytes()
        inventory.unlink()
        trace = self.home / "systemctl"
        for bad in (None, "broken", "{}", "[]"):
            if bad is not None:
                inventory.write_text(bad)
            trace.write_text("")
            self.assertIn("inventory", self.install("--remove-rtlsdr", fail=True))
            self.assertEqual(trace.read_text(), "")
            for path in (state / "owns-receiver", self.unit, self.home / "usb.rules",
                         state / "receiver.stamp", self.recv / "build/ale-scan"):
                self.assertTrue(path.exists(), path)
        inventory.write_bytes(saved)
        self.install("--remove-rtlsdr")

    def test_early_failure_removable(self):
        (self.home / "fail-packages").touch()
        self.install("--rtlsdr", fail=True)
        self.install("--remove-rtlsdr")
        self.assertFalse((self.home / ".local/state/marscom-install/owns-receiver").exists())

    def test_sdrplay_after_python_use(self):
        self.install("--rtlsdr")
        tools = self.recv / "tools"
        subprocess.run(["python3", "-I", tools / "scan_set.py", "--help"],
                       env=self.env, capture_output=True, check=True)
        self.install("--remove-rtlsdr")
        self.assertTrue((tools / "__pycache__").is_dir())
        (self.home / "check-sdrplay").touch()
        self.install()
        (tools / "operator").touch()
        self.install(fail=True)

    def test_stop_running_catchup(self):
        self.install("--rtlsdr")
        trace = self.home / "systemctl"
        trace.write_text("")
        self.install("--remove-rtlsdr")
        commands = trace.read_text().splitlines()
        self.assertLess(commands.index("--user disable --now ale-catchup.timer"),
                        commands.index("--user stop ale-catchup.service"))

    def test_conflict(self):
        self.assertIn("either RTL-SDR or SDRplay", self.install("--rtlsdr", "--sdrplay-run", "file", fail=True))
        self.assertIn("either RTL-SDR or SDRplay", self.install("--accept-sdrplay-licence", "--rtlsdr", fail=True))
        self.assertFalse(self.recv.exists())

    def test_dry(self):
        output = self.install("--dry-run", "--rtlsdr")
        for item in ("librtlsdr-dev", "-DGALE_RTLSDR=ON", "hfn-rtlsdr", "--source rtlsdr"):
            self.assertIn(item, output)
        self.assertFalse(self.recv.exists())

    def test_repeat_update_remove(self):
        self.install("--rtlsdr")
        self.assertIn("GALE_RTLSDR=1", self.unit.read_text())
        self.assertNotIn("sdrplay.service", (self.home / "systemctl").read_text())
        self.assertIn("-DGALE_SDRPLAY=OFF", (self.home / "cmake").read_text())
        self.assertIn("-DGALE_REQUIRE_RTLSDR=ON", (self.home / "cmake").read_text())
        self.assertIn("blacklist dvb_usb_rtl28xxu", (self.home / "blacklist").read_text())
        self.assertIn("blacklist rtl2832_sdr", (self.home / "blacklist").read_text())
        self.assertIn(f'OWNER="{os.getuid()}"', (self.home / "usb.rules").read_text())
        self.assertIn("unchanged", self.install())
        self.assertIn("unchanged", self.install("--rtlsdr"))
        custom = self.recv / "plans/operator"
        custom.write_text("mine")
        self.install(rev="2")
        self.assertEqual((self.home / "cmake").read_text().count("--build"), 2)
        self.install("--remove-rtlsdr", "--dry-run")
        self.assertTrue(self.unit.exists())
        (self.home / "usb.rules").write_text("changed")
        self.install("--remove-rtlsdr")
        self.assertFalse(self.unit.exists())
        self.assertFalse((self.recv / "build/ale-scan").exists())
        self.assertFalse((self.home / "blacklist").exists())
        self.assertEqual((self.home / "usb.rules").read_text(), "changed")
        self.assertEqual(custom.read_text(), "mine")
        self.install("--remove-rtlsdr")

    def test_retry_failed_build(self):
        fail = self.home / "fail-build"
        fail.touch()
        self.assertIn("command failed", self.install("--rtlsdr", fail=True))
        fail.unlink()
        self.install()
        self.assertTrue(self.unit.exists())
        self.install("--remove-rtlsdr")
        self.install("--rtlsdr")
        self.assertTrue(self.unit.exists())

    def test_default_and_sdrplay(self):
        self.assertIn("unchanged", self.install())
        self.assertFalse(self.unit.exists())
        driver = self.home / "driver"
        driver.write_text("offline fixture")
        self.env["MARSCOM_SDRPLAY_SHA"] = hashlib.sha256(driver.read_bytes()).hexdigest()
        output = self.install("--dry-run", "--sdrplay-run", str(driver), "--accept-sdrplay-licence")
        self.assertIn("-DGALE_RTLSDR=OFF", output)
        self.assertIn("sdrplay.service", output)
        self.assertNotIn("librtlsdr", output)

    def test_operator_rule(self):
        rule = self.home / "blacklist"
        rule.write_text("different")
        self.assertIn("conflict", self.install("--rtlsdr", fail=True))
        self.assertEqual(rule.read_text(), "different")
        rule.write_text("blacklist dvb_usb_rtl28xxu\nblacklist rtl2832_sdr\n")
        self.install("--rtlsdr")
        self.install("--remove-rtlsdr")
        self.assertTrue(rule.exists())

    def test_wait_and_start(self):
        self.install("--rtlsdr")
        script = self.recv / "scripts/station_scan.sh"
        env = dict(self.env, GALE_RTLSDR="1")
        (self.usb / "device").mkdir()
        (self.usb / "device/idVendor").write_text("0bda")
        product = self.usb / "device/idProduct"
        product.write_text("0000")
        with self.assertRaises(subprocess.TimeoutExpired) as wait:
            subprocess.run([script], env=env, capture_output=True, timeout=0.5)
        self.assertIn(b"waiting for one", wait.exception.stdout)
        product.write_text("2838")
        subprocess.run([script, "--rtl-present"], env=env, check=True)
        launcher = self.recv / "scripts/ale_scan_alpha.sh"
        launcher.write_text('#!/bin/sh\necho "$@"\n')
        self.assertEqual(subprocess.check_output([script], env=env, text=True).strip(), "--source rtlsdr")
        (self.usb / "device/idVendor").write_text("1df7")
        self.assertEqual(subprocess.check_output([script, "--test"], env=self.env, text=True).strip(), "--test")

    def test_launcher(self):
        self.install("--rtlsdr")
        device = self.usb / "dongle"
        device.mkdir()
        (device / "idVendor").write_text("0bda")
        (device / "idProduct").write_text("2832")
        systemctl = self.home / "systemctl"
        systemctl.write_text('#!/bin/sh\necho "$*" >>"$HOME/commands"\necho active\n')
        systemctl.chmod(0o755)
        env = dict(self.env, GREYBEARD_SERVICES_OWNER_UID=str(os.getuid()),
                   GREYBEARD_SERVICES_DIR=str(ROOT / "plans/services"),
                   GREYBEARD_CHANNELS_DIR=str(ROOT / "plans/channels"),
                   GALE_STORE=str(self.home / "store"), XDG_RUNTIME_DIR=str(self.home),
                   PATH=str(self.home) + ":/usr/bin:/bin")
        for line in self.unit.read_text().splitlines():
            if line.startswith("Environment="):
                key, value = line.removeprefix("Environment=").split("=", 1)
                env[key] = value.replace("%t", str(self.home))
        result = subprocess.run([self.recv / "scripts/station_scan.sh"], env=env,
                                text=True, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        args = (self.home / "started").read_text().split()
        self.assertEqual(args[args.index("--source") + 1], "rtlsdr")
        self.assertNotIn("--no-wwv", args)
        self.assertNotIn("--wwv-live", args)
        self.assertNotIn("--antenna", args)
        self.assertNotIn("--rtl-direct", args)
        self.assertNotIn("sdrplay", (self.home / "commands").read_text())
        self.assertIn("rate 2000000", (self.recv / args[args.index("--plan") + 1]).read_text())

        # A fake executable lets the launcher discover WWV without using a receiver.
        env["WWV_LIVE"] = "/bin/true"
        for off in (False, True):
            if off:
                (self.recv / "local/scan/wwv-off").touch()
            subprocess.run([self.recv / "scripts/station_scan.sh"], env=env, check=True,
                           text=True, capture_output=True, timeout=20)
            args = (self.home / "started").read_text().split()
            self.assertEqual(args[args.index("--wwv-live") + 1], env["WWV_LIVE"])
            self.assertEqual(args.count("--no-wwv"), int(off))

    def test_scan_set(self):
        self.install("--rtlsdr")
        env = dict(self.env, GREYBEARD_SERVICES_OWNER_UID=str(os.getuid()),
                   GREYBEARD_CHANNELS_DIR=str(ROOT / "plans/channels"))
        for rate in ("2000000", "8000000"):
            if rate == "8000000":
                (self.recv / "scripts/rtlsdr.enabled").unlink()
            output = subprocess.check_output(["python3", "-I", self.recv / "tools/scan_set.py", "build",
                                              "--station-dir", self.recv, "--services-dir", ROOT / "plans/services"],
                                             env=env, text=True)
            plan = Path(output.split()[0].split("=")[1])
            self.assertIn("rate " + rate, plan.read_text())


if __name__ == "__main__":
    unittest.main()
