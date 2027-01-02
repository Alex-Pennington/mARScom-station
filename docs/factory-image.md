# The factory image (M5 prototype)

The terminal's disk image for the HP EliteDesk 800 G5 Mini (`docs/terminal-plan.md`
sections 2 and 4, milestone M5). Alex, R2: *"you turn it on and there is the terminal. no
setup or install just like a hardware terminal in the old days."*

This is a first prototype, tested in QEMU with OVMF (UEFI) on munin. It has not been on the
HP, which has not arrived. Labels as in the plan: **measured** (a command was run), **read**
(from a file), **Inference**.

> **Correction, 2026-11-25: the HP plan is stale (Alex).** The hardware changed. The terminal
> is Gangleri: a Dell OptiPlex 5070 running Linux Mint 22.3, station user `mint` (the machine
> that was voror's). It is not the HP EliteDesk 800 G5 Mini. Where this document says "the
> HP", that plan is stale; the text is kept as it was written. The Gangleri of the earlier
> sections and results is the old Zotac, now retired. On Gangleri the operator screen is the
> gale-web kiosk on tty1 (`docs/gale-kiosk.md`); gale-term is frozen and has no place in the
> field build (Alex, 2026-11-25).

## Build it

```
scripts/build_image.sh                 # this repo at HEAD
scripts/build_image.sh --ref <commit>  # at a given commit
scripts/build_image.sh --sdrplay <private>/SDRplay_RSP_API-Linux-3.15.2.run   # a PRIVATE image with the radio
scripts/build_image.sh --ssh-key <path outside the repo>.pub   # with munin's update key (Updates)
```

Added 2026-11-23 for M6 (*Updates*, below): `--ssh-key FILE.pub` (the one key that may log
in, root only, for pushed updates), `--image-version V` (default: the build's UTC time,
`YYYYMMDD.HHMMSS`), `--vm-dir DIR` (use the build VM under `DIR/buildvm` and `DIR/cloud`, for
example a warm one made by another checkout) and, for the rollback test only, `--fault
gale-term`.

One command on munin. It writes `.tmp/image/gale-terminal.raw` (the disk image),
`BUILD.txt` (commit, sizes, partitions), `gale-terminal.manifest` (mkosi's package list) and
`mkosi.log`. Everything it writes is under `.tmp/` in the checkout, and `TMPDIR` points
there too.

**munin itself changes nothing.** mkosi needs root, or unprivileged user namespaces, which
munin's AppArmor setting refuses (`kernel.apparmor_restrict_unprivileged_userns = 1`;
measured: `unshare -Urm` fails with `write failed /proc/self/uid_map: Operation not
permitted`). Installing mkosi through apt would also upgrade munin's systemd and restart its
units (measured with `apt-get install -s`). So the build runs as root inside a throwaway KVM
VM, and QEMU runs as the user:

1. The VM boots from Ubuntu's official 24.04 cloud image [1], downloaded once and checked
   against its `SHA256SUMS` and that file's signature (`gpgv` with
   `ubuntu-cloudimage-keyring`). The cloud image is only the backing file. The VM writes to
   its own qcow2 overlay (`.tmp/buildvm/disk.qcow2`), which is kept between builds as a
   package cache.
2. A cloud-init NoCloud seed [2] gives the VM a build user, an ssh key made for it, and the
   packages: mkosi 20.2, systemd-ukify, systemd-boot, cmake, build-essential, erofs-utils
   and the rest. The seed is a vfat volume labelled `cidata`, made with `mkfs.vfat` and
   `mcopy`.
3. ssh to the VM listens on a 127.0.0.1 port only.
4. The repo at the given commit (`git archive`, without `sources/` and `.ai-rules/`) is
   copied in. In the VM, `ale-scan` and `ale-engine` are built with cmake (Release), and the
   Python tools gale-term needs are staged under `/opt/greybeard-ale`. Then:
   - `mkosi -C image/initrd build` makes the initrd;
   - `mkosi -C image --extra-tree=STAGE:/ --initrd=... build` makes the disk image.
5. The image comes back zstd-compressed and is unpacked on munin. Then the VM powers off.

The VM is 4 CPUs and 5 GiB (`--vm-cpus`, `--vm-mem`). On munin, QEMU runs in the Claude
sessions' shared cgroup (`claude-daemon.service`, `memory.max` 9663676416, measured). An
8 GiB VM was killed there twice by the memory-cgroup OOM killer (munin's kernel log, 17:34
and 18:03 local time). At 3 GiB, systemd-repart's mkfs of the root failed twice with "No
space left on device", while the VM's disk had 43 GB free. The cause was not found. 5 GiB
builds.

Options: `--worktree` builds the working tree as it is, recorded as `<commit>-dirty`. Use it
for development only. `--radio-usb PORT` and `--op-usb PORT` are covered in *Build inputs*,
and `--sdrplay FILE` in *The SDRplay API (private images)*.
`--keep-vm` leaves the VM running.

What munin needs: `qemu-system-x86_64` with access to `/dev/kvm`, `qemu-img`, `ovmf`,
`curl`, `gpgv`, `zstd`, `sfdisk`, `mkfs.vfat` (dosfstools) and `mcopy` (mtools). For the test
it also needs `debugfs` and `e2fsck` (e2fsprogs), g++ and cmake, and python3 with numpy and
scipy, for `tests/make_iq.py`. Of these, only mtools was installed for this work.

## Downstream appliance profiles (issue #239)

Run the pinned submodule's builder from the downstream repository. Start with
the [example profile](../tests/fixtures/image-profile/profile.json) and its sibling
`root/` tree. This example assumes a clean pin at `vendor/greybeard-ale`.

```sh
pin=$PWD/vendor/greybeard-ale
cp -a "$pin/tests/fixtures/image-profile" ./appliance
"$pin/scripts/build_image.sh" --profile "$PWD/appliance" --work-dir "$PWD/build" --config-only
```

The last command prints a fresh directory under `build/tmp/`. Inspect `image/mkosi.conf`,
`image/mkosi.postinst`, `image/mkosi.extra/`, `targets`, `tools`, `install.list` and `vm-mem` (MiB) there.
This stops before downloads, VM startup, compilation and mkosi. It can also inspect
the default factory inputs by dropping `--profile DIR`. The staging list covers the
selected binaries, Python files and license. The VM still writes the commit marker,
USB rules and any optional build inputs separately.

A profile contains trusted build inputs. In `profile.json`, choose exactly one of
`status_url` and `status`. All other fields below are required.

| Field | What to supply |
| --- | --- |
| `targets` | One or more CMake executable target names with same-named outputs in the build directory. For example, `["ale-scan", "ale-engine"]`. They go in `/opt/greybeard-ale/bin/`. SDRplay requires `ale-scan`. |
| `tools` | Python filenames directly under `tools/`, including their local imports, or `[]`. They go in `/opt/greybeard-ale/tools/`. The scanner launcher needs `sdr_input.py`. |
| `packages` | Additional Noble package names for the image, or `[]`. The builder adds Cage, polkitd for seat activation, PAM integration, Mesa drivers and a font. |
| `boot_units` | Long-running service names including the host and `gale-kiosk.service`. |
| `status_url` | HTTP URL on 127.0.0.1 with explicit port and path. A GET must return 200. |
| `status` | WebSocket probe, for example `{"ws":"ws://127.0.0.1:4101/ws","send":{"cmd":"status"}}`. Use `ws://127.0.0.1` with explicit port and path. The host must answer the JSON object in `send` with one unfragmented text frame containing a JSON object with `"ok":true`. |
| `kiosk_url` | Screen root of the form `http://127.0.0.1:4101/`. The port may vary. |

Place the built amd64 payload in `root/` at its installed paths. Include service
files in `root/usr/lib/systemd/system/` and an explicit preset such as
`root/usr/lib/systemd/system-preset/20-screen.preset`. Enable the host and
`gale-kiosk.service` there, along with any radio services you supply. mkosi applies
presets after post-installation. The platform keeps networking, SSH and boot assessment.
The profile replaces the terminal, messaging, self-check and radio units. It cannot
use `--core` or `--fault gale-term`. Keep payload paths separate from factory files.

The example serves a static page and `/status` from loopback. **Before a real build**,
supply a compatible native Chromium distribution in the payload, including its resources,
sandbox and executable at `root/usr/lib/chromium/chromium`, and list its runtime dependencies
in `packages`. The fixture omits this browser. The launcher rejects wrappers and snaps.
Post-installation checks for an executable and creates the separate `gale-kiosk` account.
The builder calls `scripts/install_gale_kiosk.sh --image-root DIR --url URL` on the
staging tree. That mode installs the launcher, wait page, policy, PAM file and tty1
unit without contacting a station or installing a web application. Gettys stay masked.

On a VM-capable build host, remove `--config-only` to build. Keep `--work-dir`
outside the submodule and payload. It holds `tmp/`, `cloud/`, `buildvm/` and
`image/gale-terminal.raw` (private SDRplay outputs use `image-private/`). Explicit
`--vm-dir` and `--out` paths must also be outside the pin. Both profile root slots
are 3 GiB to accommodate the browser. Allow **12 GiB for the build VM plus
headroom for QEMU and the host**, including under any cgroup memory limit.
The profile default is 12288 MiB. Smaller VMs failed during filesystem creation
or verity setup despite free disk space. Use `--vm-mem MB` to override either
default. Without a profile the VM still defaults to 5120 MiB and the terminal
layout and boot assessment stay unchanged.

The launcher allows 60 seconds (`GALE_KIOSK_START_S`) for Chromium to appear
on the kiosk profile, including through the walk relay. This gives a busy
station three times the previous startup allowance while leaving 30 seconds
of the default boot window for checks if both timers start together. On
timeout it logs the failure and exits nonzero so systemd can restart it.

For a counted update, `gale-boot-check` requires stable service PIDs and
restart counts, Chromium running as `gale-kiosk` and a successful
status probe at every sample for 10 seconds. The WebSocket probe opens a fresh
connection per sample and allows two seconds for the exchange. A working
screen root alone cannot satisfy the WebSocket probe.
Emergency or rescue mode resets the check. Failure within
the 90-second window triggers the existing counted-boot rollback policy. Verify the
factory boot separately on an authorized host with networking disconnected, including
the host status response, the tty1 screen and the absence of terminal and core units.

## Test it

```
scripts/test_image_qemu.sh [--image .tmp/image/gale-terminal.raw] [--cuts 3]
scripts/test_image_qemu.sh [--image ...] --data-fail missing|corrupt|all
```

`--data-fail` runs the data partition's failure cases instead of the run below. Each case
boots once on a fresh copy, damaged with `sfdisk --delete` (missing) or with a zeroed ext4
superblock (corrupt). It checks the report that the self-check prints without the
partition, the serial console and the tty1 screendump. The script's header lists the
checks. The results are under *The data partition*, below.

It boots a sparse copy of the image in QEMU with OVMF (`OVMF_CODE_4M.fd`), as the user,
with KVM. QEMU has no network device, because the terminal must run with the network
unplugged (M5's exit test). The original image is never written.

Before the first boot, the test writes a replay fixture into the copy's data partition
offline, with `debugfs`. `tests/make_ale_wav.cpp` makes one ALE call with seed 4: a made-up
station `G@6` calling `@8U`. Each address holds the fill character `@`, so neither can be a
callsign. `tests/make_iq.py` places that call twice on one made-up channel, at the
test-only frequencies of `tests/e2e_replay_test.py:52`. On the box, the scanner's launcher
plays it once through `ale-scan --replay` into the local `ale-engine`. No ale-core vector is
used, because their words carry callsign-shaped addresses.

The image's `gale-selfcheck` unit reports the box's state on the serial console after each
boot, as `KEY: VALUE` lines, with gale-term's screen from `--once`. The test reads that
report. It also takes a QEMU `screendump` of tty1 and saves it as a PNG. Then it cuts the
power (`kill -9` on QEMU) `--cuts` times, booting again after each cut. The last boot ends
with an ACPI power-off, and the data partition then gets `e2fsck -fn` on munin.

| Check | How |
|---|---|
| boots to multi-user, no failed unit | `systemctl is-active multi-user.target`, `is-system-running` = `running`, `--failed` empty |
| no login prompt on the console | no getty process, and no `login:` anywhere on the serial console |
| gale-term is the tty1 process | `ps -t tty1`: one process, user gale, `gale_term.py` |
| root is read-only | `/` is `/dev/mapper/root`, a `verity` target, mounted `ro`, and `touch /` is refused |
| data is writable | `/var/lib/gale` is ext4 `rw`, and a written file reads back after `sync` |
| words reach the word log on the box | `local/words.jsonl` holds the replay's words. gale-term's details view (`--once`) shows both calls, `G6 -> 8U` on 5050.000 (it drops the `@` fill) |
| no radio | after the replay, `ale-scan.service` stays active with the status `no radio: SDRplay API not in this image`, and the scanner log's last launcher line says so |
| power cut | after each cut: a clean boot (every check above again), the cut boot's line in `local/boots.log` kept, the word log unchanged (count and sha256), the LQA database passing `PRAGMA integrity_check`, and the data partition mounted (the kernel's ext4 lines are in the report) |
| fsck | `e2fsck -fn` exit 0 after the cuts and a clean power-off |
| screen | the tty1 screendump is not blank |

### Results, 2026-11-22 (measured)

The image was built by `scripts/build_image.sh` from commit `3934587e4e5b`, then tested with
`scripts/test_image_qemu.sh --cuts 5` (5 cuts, M5's count):
`test_image_qemu: PASS (71 checks)`.

| What | Figure |
|---|---|
| build | 185 s for one build in the warm build VM, start to image out (`BUILD.txt`, `build_secs`). The first run adds the cloud image download and cloud-init's package install |
| image | 2,680,762,368 bytes (2.50 GiB): ESP 512 MiB, root 955.8 MiB (erofs), root-verity 63.7 MiB, gale-data 1024 MiB |
| UKI | 72 MB (kernel 15 MB, initrd 57 MB) |
| boot, first | `systemd-analyze`: 0.668 s kernel + 1.363 s initrd + 3.340 s userspace = 5.371 s. The first report came 8.0 s after QEMU started, OVMF included |
| boot, after each cut | 3.04 to 3.27 s by `systemd-analyze`. The report came 5 to 6 s after QEMU started |
| replay | 8 words in `local/words.jsonl`. gale-term showed both calls, `G6 -> 8U` on 5050.000, SINAD 29.4 to 29.5 dB |
| after each of 5 cuts | the boot record, the word log (8 words, the same sha256) and the LQA database intact. The kernel replayed the data partition's journal ("recovery complete") |
| after the cuts and an ACPI power-off | `e2fsck -fn` on the data partition: exit 0 |

QEMU's screendump of tty1 shows gale-term in its green palette, with the header `IDLE`, the
Signal strip `CH 5050.000 | SINAD 29.5 dB | SYNC none`, and the status line `clock not set |
GPS no data | scanner stopped, link up`.
Superseded 2026-11-22 for later images: that was measured before gale-term read
`local/radio.json`. With it, the same state shows the header `NO RADIO` and the status line
ends `no radio` (scanner's states, below). Not yet measured in QEMU.

### Power cut: the boot-time fsck was dropped

In one 3-cut run, the boot after the first cut reached multi-user with no greybeard-ale unit
running, and tty1 was blank. The data partition's `systemd-fsck@` unit started, then showed
`Stopped`, not `Finished`, and `/var/lib/gale` was never mounted. Every unit with
`RequiresMountsFor=/var/lib/gale` then dropped out of that boot (the serial log of that run).
The same image had passed 3 cuts four times before, so the fault comes and goes.

**Inference, not established:** e2fsck replayed the journal, which writes to the partition.
The udev change event that follows briefly took the partition's device unit down, and the
fsck unit is bound to it. The journal is volatile, so that boot's own record is gone.

So the data partition is now mounted with fstab pass 0, with no systemd-fsck. The kernel
replays the ext4 journal at mount, which is the plan's power-cut model ("the ext4 journal
keeps the filesystem consistent", `docs/terminal-plan.md` section 2). Since then: 5 of 5
cuts passed, and `e2fsck -fn` found the filesystem clean afterwards.

The cost: nothing on the unit runs a full e2fsck. A fault the journal does not cover would
stay until a check is run from outside, on munin or from a factory stick.

## What is in the image

The config is `image/` (mkosi 20.2 [3]). The image is Ubuntu 24.04 (noble), main and
universe, without recommends or docs.

**Partitions** (GPT, `image/mkosi.repart/`). Superseded 2026-11-23 for M6: two root slots;
the table under *Updates*, below, is the layout now. The table here is the M5 prototype's:

| Partition | Size | What |
|---|---|---|
| ESP | 512 MiB | systemd-boot, and one unified kernel image (UKI) with the kernel, the initrd and the command line |
| root | exact (erofs, `Minimize=best`) | the OS. Read-only, protected by dm-verity. mkosi puts `roothash=` on the UKI's command line, and the initrd's `systemd-veritysetup` opens it |
| root-verity | exact | the verity hash tree |
| gale-data | 1 GiB | ext4, label `gale-data`, mounted at `/var/lib/gale`. It holds `local/` |

**Boot.** UEFI loads systemd-boot, which boots the UKI. The command line is
`console=ttyS0,115200 systemd.volatile=state loglevel=4` plus mkosi's `roothash=`:
- Kernel and boot messages go to the serial port only, never to tty1, where gale-term draws.
- `systemd.volatile=state` makes `/var` a tmpfs over the read-only root. `/tmp` is a tmpfs
  too (`image/mkosi.extra/etc/fstab`).
- The journal is volatile (`Storage=volatile`, 64 MB).

**The initrd** is `image/initrd/`. It is mkosi 20.2's own default initrd config, with two
package names changed. mkosi 20.2's built-in initrd asks for `libtss2-mu0` and
`libtss2-rc0`, which Ubuntu 24.04 renamed in its 64-bit time_t transition. So the built-in
initrd does not build on noble (measured: `E: Package 'libtss2-mu0' has no installation
candidate`). The kernel modules come from the image. They are cut to what finds and opens the
root (`KernelModulesInitrdInclude=` in `image/mkosi.conf`): virtio, NVMe, VMD, AHCI, USB
storage, dm-verity, erofs, ext4 and vfat. Without that cut the UKI was 441 MB in a 512 MB ESP
(measured).

**Packages** (`image/mkosi.conf`): `linux-image-generic`, systemd, udev, dbus, kmod,
iproute2, procps, util-linux, e2fsprogs, dmsetup, python3, libstdc++6, alsa-utils,
systemd-boot-efi. There is no desktop, no PipeWire, no ModemManager, no getty and no sshd.
`linux-image-generic` brings `linux-firmware`, which is most of the root's size.
Superseded 2026-11-23 for M6: also `systemd-boot` (for `systemd-bless-boot`),
`openssh-server` and `fdisk` (for `sfdisk`). sshd runs only in an image built with
`--ssh-key` (*Updates*, below). There is still no getty.
Also `codec2`, with `libcodec2-1.2` (noble/universe, LGPL-2.1), in the public and the private
image alike: `c2enc` and `c2dec` in `/usr/bin` for gale-term's Voice view
(`docs/gale-voice.md`).
Also `gpm`, with `libgpm2` (noble/main, GPL-2+): the console mouse on tty1 for gale-term
(`docs/gale-term.md`, Mouse). `image/mkosi.extra/etc/gpm.conf` pins `/dev/input/mice`,
type `exps2`, no repeater, and `mkosi.postinst` enables `gpm.service`.

**Programs** (`/opt/greybeard-ale`, from the commit in `/opt/greybeard-ale/COMMIT`):
- `bin/ale-scan` and `bin/ale-engine`, built in the VM without the SDRplay API, so
  `ale-scan` is replay-only (`CMakeLists.txt:37-48`);
- `tools/`: `gale_term.py`, `gale_ctl.py`, `gale_msg.py`, `lqa_db.py`, `repair_captures.py`,
  `daylog.py`, `ale_health.py`, `gps_pps.py`, `gale_key.py` (Send's `k`, stage 6a, shown only
  with `tx/DUMMY_LOAD_CONFIRMED`; gale-term imports it at start), `gale_cat.py` (gale-key's
  Hamlib backend) and `gale_voice.py` (the Voice view);
- `libexec/ale-scan-launch` and `libexec/gale-selfcheck`;
- `LICENSE`;
- with `--core` (*The message core*, below): `bin/appliance-core`, `CORE_COMMIT`,
  `libexec/appliance-core-launch` and `share/appliance.conf`.

**User.** `gale`, uid and gid 1000, in the audio, dialout, plugdev and video groups, with no
shell. It is made at build time, because the root is read-only on the unit.

**Units** (`image/mkosi.extra/usr/lib/systemd/system/`), adapted from `scripts/`. The engine
runs on this box, so there is no munin link:

| Unit | Runs | As |
|---|---|---|
| `gale-term` | `gale_term.py --dir /var/lib/gale/local --control /run/gale/ale-scan.sock` on tty1 (`TTYPath=/dev/tty1`), restarted always. Superseded 2026-11-22: `libexec/gale-term-launch`, which runs that command when `/var/lib/gale` is mounted, else `gale_term.py --data-error` (*The data partition*, below). It is the one unit without `RequiresMountsFor=`. Superseded 2026-11-23: `gale-selfcheck` is now without it too | gale |
| `ale-engine` | `ale-engine --listen 127.0.0.1:7373 --status local/engine_status.json --captures local/captures` (from `scripts/deploy_engine.sh`). There is no `--on-capture`, because the modem receivers are not in the image | gale |
| `ale-scan` | `libexec/ale-scan-launch` (from `scripts/ale_scan_gangleri.sh`). `ale-scan` itself runs as gale through `setpriv` | root, then gale |
| `ale-lqa` | `lqa_db.py --follow` on `local/words.jsonl` into `local/lqa.sqlite` (from `scripts/deploy_engine.sh`) | gale |
| `gale-repair-captures` | `repair_captures.py local/captures --idle-mins 0`, before the engine and the scanner (`docs/terminal-plan.md` section 2, Power cut) | gale |
| `gale-selfcheck` | the report above, once per boot. Superseded 2026-11-23: it runs without the data partition too, and then reports on the console only (*The data partition*, below) | root |
| `appliance-core` | `libexec/appliance-core-launch`, the MARS message core on 127.0.0.1:4100 (*The message core*, below). Skipped (`ConditionPathExists=`), not failed, in an image built without `--core` | gale |

Masked, in `image/mkosi.postinst`:
- `getty@`, `serial-getty@`, `autovt@`, `console-getty` and `container-getty@`;
- `systemd-firstboot`, so no first-boot questions;
- `systemd-networkd-wait-online`, so nothing waits for the network;
- apt's timers.

`systemd-networkd` takes DHCP on Ethernet when a cable is in.

**The word log.** `ale-scan` writes every word to its stdout: the engine's words and any it
decodes itself while the link is down. That stdout is the word log, `local/words.jsonl`.
gale-term and `ale-lqa` both read it. The engine's own stdout is discarded, so no word is
logged twice.

**The scanner's states** (`ale-scan-launch`). Its log lines keep
`scripts/ale_scan_gangleri.sh`'s `[ale_scan_gangleri] UTC message` form, because gale-term
reads the scanner's start and stop from it (`tools/gale_term.py:445`).
1. **A replay**, once, when `local/replay/run` exists: `ale-scan --replay` of
   `local/replay/iq.cs16` through `local/replay/replay.plan`, at the radio's pace. Then `run`
   becomes `done.UNIX`. Replay words carry ale-scan's replay clock, and `lqa_db.py` skips
   them by design (`MIN_UNIX`, `tools/lqa_db.py:34`). So a replay fills the word log and
   gale-term, never the LQA database.
2. **No radio**, without the SDRplay API: the unit stays active and does not restart. It
   says `stopped; no radio: SDRplay API not in this image` in `local/ale-scan.log`, in
   `local/radio.json` and in its status text (`systemctl status ale-scan`). gale-term shows
   `Idle - the scanner is not running` and `scanner stopped`. It has no wording of its own
   for "no radio". Superseded 2026-11-22: gale-term reads `local/radio.json` (`--radio`).
   With `"radio": "no radio"` there and no scanner up, its header state is `NO RADIO`, the
   Incoming panel says `No radio - SDRplay API not in this image` (the file's `why`), and the
   status line says `no radio` instead of `scanner stopped` (`docs/gale-term.md`, State).
3. **No plan**, the same, when the API is there but `local/plans/scan.plan` is not. Plans
   carry frequencies, so they live on the data partition, never in the image.
4. **The radio**: it starts `sdrplay.service`, then runs `ale-scan` on the RSP2 with that
   plan.

**The data partition.** tty1 shows something whether or not it mounts:
- `etc/fstab` mounts it with `nofail,x-systemd.before=local-fs.target`. Without `nofail`, a
  failed mount fails `local-fs.target`, whose `OnFailure=` isolates `emergency.target`. That
  stops gale-term, and the emergency shell is on the serial console with root locked, so
  tty1 would stay blank. `nofail` alone would also drop the mount's order before
  `local-fs.target`. `x-systemd.before=local-fs.target` keeps it, so the boot still waits for
  the mount, up to the 30 s device timeout. Inference from systemd's documented behaviour
  (`systemd.mount(5)`, `fstab` options): the failure path is not yet measured in QEMU.
  Superseded 2026-11-23: measured in QEMU (*The data partition failure cases, measured*,
  below). Missing, the boot waits the 30 s device timeout and reaches multi-user. Not
  mountable, it does not wait and reaches multi-user. Neither boot enters emergency mode.
- `gale-term.service` waits for `var-lib-gale.mount` (`Wants=`, `After=`) and starts whether
  it mounted or not. Every other greybeard-ale unit still needs it (`RequiresMountsFor=`).
  Superseded 2026-11-23: `gale-selfcheck.service` waits for the mount in the same way and runs
  without it. Unmounted, it writes nothing under `/var/lib/gale` and prints a shorter report
  on the console only (`data_mounted: no`). Every other greybeard-ale unit still needs the
  mount.
- **Nothing re-creates the partition at boot.** The image's systemd (255.4) ships
  `systemd-repart.service`, in both the initrd and the root, but it runs only when a
  `repart.d` directory holds definitions (its `ConditionDirectoryNotEmpty=` lines). The
  image has none: `image/mkosi.repart/` is read by mkosi at build time and is not copied in.
  Measured on both failure boots: the unit's condition is `no`, and its two journal lines
  (initrd and root) both say `was skipped because no trigger condition checks were met`.
- `libexec/gale-term-launch` tests the mount with `mountpoint`, because `/var` is a tmpfs and
  `systemd-tmpfiles` makes `/var/lib/gale/local` there even without the partition. Mounted,
  it runs gale-term as before. Not mounted, it runs `gale_term.py --data-error "data partition
  not mounted: <why>"`, a full-screen error. The why is systemd's state of the mount unit and
  of the partition's device unit, for example `var-lib-gale.mount inactive (dead), result
  success; /dev/disk/by-partlabel/gale-data not seen (dead)`.
- Mounted but read-only (or `local/` missing), gale-term itself shows `NO DATA` and
  `No data partition - --dir read-only` and keeps running (`docs/gale-term.md`, State).

**The data partition failure cases, measured 2026-11-23.** The image was built from
`775dc274dcab` (`--core`, core `d34e2b4b271e`), then tested with
`scripts/test_image_qemu.sh --data-fail all`: `test_image_qemu: PASS (26 checks)`, in run
`.tmp/test/20261123T021455Z`. The default run on the same image (KVM, 3 cuts, with the
core) still passes the same checks as before the self-check change, `PASS (63 checks)`, in
run `.tmp/test/20261123T021608Z`. Each case boots once, on its own copy of the image:

| | missing: gale-data's GPT entry deleted | corrupt: ext4 primary superblock zeroed |
|---|---|---|
| boot | multi-user 36.2 s after QEMU start. `systemd-analyze`: 30.783 s userspace, of 33.108 s. The console shows `Timed out waiting for device ... gale-data` at 30 s | multi-user 7.0 s after QEMU start. `systemd-analyze`: 1.273 s userspace, of 3.577 s. No device wait |
| emergency, rescue | both inactive. `system_state` is `running` | both inactive. `system_state` is `degraded` |
| the mount | `var-lib-gale.mount` inactive, result success. The device unit is never seen (inactive, dead). No unit failed | `var-lib-gale.mount` failed (exit-code), and it is the one failed unit. The device is plugged. Kernel: `EXT4-fs (vda4): VFS: Can't find ext4 filesystem` |
| tty1 (`/dev/vcsa1`, and the screendump) | `GALE-TERM`, `* NO DATA`, `data partition not mounted: var-lib-gale.mount inactive (dead), result success; /dev/disk/by-partlabel/gale-data not seen (dead)`, `The terminal cannot scan, decode or log without it.` | the same screen, with the why `var-lib-gale.mount failed (failed), result exit-code; /dev/disk/by-partlabel/gale-data present` |
| tty1's process | one: `gale_term.py --data-error ...`, as user gale. No getty, and no `login:` on the console | the same |
| the other units | ale-engine, ale-scan, ale-lqa, gale-repair-captures and appliance-core: `DEPEND` on the console, inactive, never started, 0 restarts. gale-term active on the active VT (tty1), 0 restarts | the same |
| self-check | ran (`data_mounted: no`), console report only | the same |
| systemd-repart | skipped (condition `no`, no definitions) | the same |

**Not measured.** Whether a unit goes into a restart loop later than the report (taken
about 5 s after boot ends). Units dropped by a failed dependency are never started, so
`Restart=` does not apply to them. That is systemd's documented behaviour, not
measured over time. Also not measured: an operator pressing `q` on the error screen. Its
expected effect is that gale-term exits and `Restart=always` brings it back after 2 s.
Superseded 2026-11-23: both measured, below.

**After the report, and `q` on the error screen, measured 2026-11-23.** Without the
partition the self-check now prints a second console report 90 s after the first. The test
presses `q` on tty1 (QEMU monitor `sendkey q`) a few seconds after the first report, then
reads the second. Image built from `1cfd1d4ffc29` (`--core`, core `d34e2b4b271e`),
`scripts/test_image_qemu.sh --data-fail all`: `test_image_qemu: PASS (40 checks)`, in run
`.tmp/test/20261123T104035Z`. Both cases gave the same result:

| | missing and corrupt |
|---|---|
| `q` on tty1 | gale-term exits with success. Its journal: `Scheduled restart job, restart counter is at 1.`, then `Started gale-term.service`. In the second report the unit is `active success restarts=1` and the active VT is still tty1 |
| tty1 after `q` | one process again, `gale_term.py --data-error ...` as gale. Its text (`/dev/vcsa1`) is the same error screen as before `q`, clock line aside, and the screendump is not blank |
| 90 s on | ale-engine, ale-scan, ale-lqa, gale-repair-captures and appliance-core still inactive, 0 restarts. System state and failed units as at the first report (`running`, none; `degraded`, `var-lib-gale.mount`), emergency and rescue inactive. No getty, no `login:` on the console |
| restart policy, as systemd has it (`Restart`/`RestartUSec`/`StartLimitIntervalUSec`/`StartLimitBurst`) | gale-term `always/2s/10s/5`, ale-engine `on-failure/10s/10s/5`, ale-scan `on-failure/30s/10s/5`, ale-lqa `on-failure/30s/10s/5`, appliance-core `on-failure/10s/10s/5` |

So nothing loops after a failure boot's report: the units that need the partition are
never started, and gale-term restarts only when it exits. **Not measured:** `q` pressed
again and again. Inference from the policy above: at 2 s between restarts, five starts
inside 10 s are possible, and systemd would then stop restarting gale-term (start limit
hit) and leave tty1 without it.
Superseded 2026-11-23: measured, and the start limit was not reached.

**`q` again and again, measured 2026-11-23.** Without the partition the self-check now
prints two more reports, 60 s apart, after the second. Between them the test presses `q`
5 times 2 s apart (gale-term's restart delay), then 24 times 0.5 s apart, over 11.5 s, on
one QEMU monitor connection. Image built from `4dce2a0993f0` (`--core`, core
`d34e2b4b271e`), `scripts/test_image_qemu.sh --data-fail all`: `test_image_qemu: PASS (52
checks)`, in run `.tmp/test/20261123T110046Z`. The gale-term unit was not changed.

| | missing | corrupt |
|---|---|---|
| `q` x5, 2 s apart | 1 restart (counter 1 to 2) | 3 restarts (1 to 4) |
| `q` x24, 0.5 s apart | 1 restart (2 to 3) | 5 restarts (4 to 9) |
| after each burst | gale-term `active success`. tty1 is one `gale_term.py --data-error` process with the same error screen, and the screendump is not blank. The journal's last lines are `Scheduled restart job` and `Started gale-term.service`, with no start-limit line | the same |

So the start limit was not reached and tty1 came back every time. Most presses land while
gale-term is down, between its exit and its restart, and do nothing. At the highest rate
measured, 5 restarts in about 12 s, that is one start per 2 s or more. **Inference from the
policy:** with `RestartSec=2`, six starts never fit inside 10 s, so `q` cannot reach
the start limit, and `StartLimitIntervalSec=0` is not needed for it. **Not measured:** what
tty1 shows in the 2 s or so between gale-term's exit and its restart. `TTYVTDisallocate=yes`
clears the VT, so it is probably blank for that time.

**udev** (`image/mkosi.extra/usr/lib/udev/rules.d/70-gale.rules`), with the stable names from
`docs/terminal-plan.md` section 2:
- RSP2, USB `1df7:3010`: group gale, `/dev/gale-rsp2`;
- GPS Arduino (UNO R4 Minima), USB `2341:0069`: group dialout, `/dev/gale-gps`, with ModemManager kept off it;
- USB audio: ALSA card ids `gale-radio` and `gale-op`, set by USB port path in
  `71-gale-audio.rules`, which `build_image.sh` writes from `--radio-usb` and `--op-usb`.

None of the udev rules was exercised in QEMU. No such device was attached.

## Build inputs

| Input | How it enters | In the prototype |
|---|---|---|
| the commit | `--ref` (default HEAD). Recorded in `/opt/greybeard-ale/COMMIT` and `BUILD.txt` | yes |
| USB port paths of the radio's audio interface and the operator's headset | `--radio-usb`, `--op-usb` (udev `KERNELS`, e.g. `1-4`) | no: the HP's ports are read on arrival (M4) |
| **SDRplay API** | Only from a private local copy of SDRplay's own installer, never from this repo. The image is then never published or committed (`docs/terminal-plan.md` section 6). Wiring it in means: run the installer into the image (its library, `sdrplay_apiService`, `sdrplay.service` and `66-sdrplay.rules`), and build `ale-scan` against the library, so `CMakeLists.txt:37-48` turns on the RSP2 source | **absent.** `ale-scan` is replay-only, and the scanner unit sits in its "no radio" state. Superseded 2026-11-23: `--sdrplay FILE` builds a PRIVATE image with it (*The SDRplay API (private images)*, below). Without `--sdrplay`, as before |
| **Wi-Fi and WireGuard credentials** | From a path outside the repo at build time (`docs/terminal-plan.md` section 2, Factory steps, step 2). Never committed | **absent.** The prototype uses none |
| **munin's update key** (added 2026-11-23, M6) | `--ssh-key FILE.pub`: one OpenSSH public key line, from a path outside the repo. `build_image.sh` refuses a tracked file, a private key, or more than one line. It becomes `/etc/ssh/gale_authorized_keys` on the read-only root, root's only key. `BUILD.txt` records its fingerprint | only with `--ssh-key`. Without it sshd does not run |
| the image's version (added 2026-11-23, M6) | `--image-version` (default: the build's UTC time). os-release `IMAGE_VERSION`, the UKI, the root slot's label, `BUILD.txt` | yes |
| own address, favourites, plans | Files on the data partition: `local/own_address.txt`, `local/favourites.txt` (`docs/gale-term.md`), `local/plans/scan.plan`. Plans carry frequencies, so they never go in the image or the repo | absent |
| modem receivers (`m110a_rx`, `m110d_rx`) and the verdict hook | the modem repo, as `scripts/deploy_engine.sh` builds them | absent: no `--on-capture` |
| `wwv_live` (phoenix-wwv) | the WWV clock sync | absent: `ale-scan` runs without `--wwv-live`, and gale-term shows `SYNC none` |
| `gale-tx` | the Send screen | absent: gale-term shows `gale-tx not found` |
| the MARS message core (`appliance-core`) | `--core DIR` (a checkout of Alex-Pennington/phoenix_nest_mars) and `--core-ref` (default HEAD): its `src/appliance-core`, committed files only, built in the VM. Recorded in `/opt/greybeard-ale/CORE_COMMIT` and `BUILD.txt` | only with `--core` |

The MELPe reference coder is never in the image, and neither is `sources/`.

## The SDRplay API (private images)

`scripts/build_image.sh --sdrplay FILE` puts the SDRplay API in the image, so `ale-scan`
drives the RSP2. Alex chose this, and that choice accepts SDRplay's licence for our own
use. **An image built with it is PRIVATE.** It carries SDRplay's closed library and
service, and the SDRplay EULA grants no redistribution (`docs/terminal-plan.md` section
6). Never publish it, never commit it, and never put it on GitHub, in a release or on any
host but our own units and munin.

**The installer.** FILE is SDRplay's own `SDRplay_RSP_API-Linux-3.15.2.run`, kept in a
private store outside every git repo. On munin that is
`~/.local/share/greybeard-ale/private/` (mode 700), with its `SHA256SUMS` beside it.
It was copied from Gangleri, where it had been downloaded for the Gangleri install.
sha256 `3a97ca764263bbe76fb0f2220e6408942357e8864c19e1408a6d6987af382fe3` (511,429 bytes,
makeself label `SDRplay RSP API Install Package V3.15 (installer v2)`, API 3.15).

**What the build does.** The installer is never run. Its `install_lib.sh` is interactive
and installs into the running host: it writes `/etc/systemd/system`, the udev rules and
hwdb, and starts the service. Instead:
1. On munin, the build reads the makeself header without running it (label, header
   lines, payload size) and computes the sha256.
2. The gzip tar payload goes to the build VM as bytes and is unpacked into the build's own
   directory there. Nothing of it is unpacked on munin.
3. In the VM, the files `install_lib.sh` would install for amd64 go into the image at its
   paths: `/usr/local/lib/libsdrplay_api.so.3.15` with the `.so.3` link, and
   `/opt/sdrplay_api/sdrplay_apiService`. The library and headers also go into a prefix
   of that build only (`-DCMAKE_PREFIX_PATH`, no RPATH), and `ale-scan` is built against
   it: `CMakeLists.txt:37-48` turns on `GALE_HAVE_SDRPLAY`. The build stops if
   `ale-scan` does not need `libsdrplay_api.so.3`. The headers stay out of the image.
4. mkosi adds `libusb-1.0-0`, which the service needs (`readelf -d`), and
   `image/mkosi.postinst` runs `ldconfig`, so the loader finds `/usr/local/lib`.
5. After the build, the build's directory in the VM is removed, whatever the outcome, so
   the shared build VM's disk keeps no copy of SDRplay's files.

**`sdrplay.service`** is written by the build, not taken from the installer. It is
`Type=simple`, root, `ExecStart=/opt/sdrplay_api/sdrplay_apiService`, with no
`[Install]` (never enabled; `systemctl` reports it `static`) and no `Restart=`. The
installer's own unit restarts the service every second with no start limit
(`Restart=on-failure`, `RestartSec=1`, `StartLimitIntervalSec=0`). That is a loop when
the service keeps dying. Here the launcher owns the service, as on Gangleri
(`scripts/install_scan_unit.sh:12`): it starts the service for the radio and stops it
when `ale-scan` ends. A dead service fails `ale-scan`, and the launcher's own restart
policy takes over.

**Not installed:** the installer's `66-sdrplay.rules` and `20-sdrplay.hwdb`. The rules
give every SDRplay device `MODE:="0666"`, and `:=` would also override
`70-gale.rules`' `0660`, group gale, for the RSP2. The service that opens the USB device
runs as root, and `70-gale.rules` already gives the RSP2 its group and
`/dev/gale-rsp2`. The hwdb only names the devices. **Inference, not measured:** neither
is needed for the API to see the RSP2. The real hardware will show it (*What the HP still
needs*).

**The guards.**
- FILE must be outside any git work tree, or the build refuses it.
- The output goes to `.tmp/image-private/` (mode 700), not `.tmp/image/`, unless
  `--out` says otherwise. An `--out` inside a git work tree must be ignored there, or the
  build refuses it.
- `PRIVATE-SDRPLAY.txt` is written beside the image before the image is copied out.
  `BUILD.txt` says `private: yes` and names the installer and its sha256. The image
  carries `/opt/greybeard-ale/SDRPLAY`, whose first line begins `PRIVATE image:`. The
  self-check reports both lines on every boot (`sdrplay`, `sdrplay_private`). A build
  without `--sdrplay` takes away a stale `PRIVATE-SDRPLAY.txt` from its output
  directory.
- `.gitignore` ignores the installer, the library, the service binary, the headers, the
  licence file, `PRIVATE-SDRPLAY.txt`, `.tmp/image-private/` and every
  `gale-terminal*.raw*`, in any folder. That stops an accidental `git add`. It does not
  stop `git add -f`.
- This repo has no release workflow and no step that uploads an image. Nothing here
  publishes one.

**The scanner with the API** (`ale-scan-launch`). Step 2 now checks that the library
resolves (`libsdrplay_api.so.3 => /...`, not `=> not found`). With no plan, the scanner
waits in "no plan". With a plan, it starts `sdrplay.service` and runs `ale-scan` on the
RSP2. If `ale-scan` ends with `no RSP2 found`, the launcher stops the service (and clears
its failed state: it dumps core on SIGTERM, `scripts/ale_scan_gangleri.sh:13`). It then
waits, without exiting, in `no radio: no RSP2 found (plug in the RSP2)`, in its log,
`local/radio.json` and its status text, which gale-term shows as `NO RADIO`. Every 5 s
it looks for `/dev/gale-rsp2`. It tries again once the link is there and at least 30 s
have passed since the last try. Before this, `ale-scan` exited 1 there, and
`Restart=on-failure` restarted the launcher every 30 s for as long as no RSP2 was
plugged in. Any other `ale-scan` failure still exits and is restarted every 30 s, as
before.

**The self-check** adds `sdrplay`, `sdrplay_private`, `scan_ldd`, `unit_sdrplay`
(state, result, restarts, unit file and its enable state), `sdrplay_starts` (this boot),
`journal_sdrplay`, `scan_radio_tries` (this boot), `scan_err_last` and
`journal_ale-scan`. With `local/plans/scan.plan` there, it prints two more reports, 45 s
and 105 s after the first.

**The test.** `scripts/test_image_qemu.sh` treats an image with `PRIVATE-SDRPLAY.txt`
beside it as private. Every boot checks that the image's API matches the marker. After the
replay, a private image's scanner must be in "no plan", not "no radio". The library must
resolve from `/usr/local/lib`, and `sdrplay.service` must be `static` and never started.
Then one more boot follows, with the replay's test-only window as `local/plans/scan.plan`.
Its reports 45 s and 105 s after the first must show the scanner active in `no radio: no
RSP2 found (plug in the RSP2)`, with `ale-scan: no RSP2 found` as `ale-scan`'s own last
line. They must also show one try at the radio, one start of `sdrplay.service`, no
restart, the service stopped and not failed, no failed unit, and gale-term showing `NO
RADIO` and the why. A public image must have no API: no `sdrplay` line, `ale-scan`
linked against no SDRplay library, and no `sdrplay.service`.

**QEMU cannot test the RSP2.** It has no RSP2, so `ale-scan` never streams from the radio
here. Measured: the API and its service work up to the device search, and the launcher's
states around it. Not measured: the radio itself.

**Results, measured 2026-11-23 on munin.** Both images were built from `538ee29e5914`
with `--core` (core `d34e2b4b271e`), in the warm build VM.

| | private (`--sdrplay`) | public (no `--sdrplay`) |
|---|---|---|
| build | 639 s. cmake: `SDRplay API: .../sdrplay-dev/lib/libsdrplay_api.so (ale-scan drives the RSP2)`. mkosi installed `libusb-1.0-0`. BUILD.txt `private: yes`, `PRIVATE-SDRPLAY.txt` beside the image. The VM's build directory was removed | 330 s. cmake: `SDRplay API not found`. No libusb. BUILD.txt `private: no` |
| image | 2,683,080,704 bytes, root 957.9 MiB | as before |
| `test_image_qemu.sh` (KVM, 3 cuts) | `PASS (102 checks)`, exit 0, run `.tmp/test/20261123T113815Z` | `PASS (79 checks)`, exit 0, run `.tmp/test/20261123T120914Z`: the 75 checks of the last default run, and one "no SDRplay API" check on each of boots 1 to 4 |
| `--data-fail all` | `PASS (52 checks)`, exit 0, run `.tmp/test/20261123T114427Z` | not run |

On the private image, after the replay:
- the scanner sat in `no plan: no local/plans/scan.plan`, with 0 restarts;
- `ale-scan` resolved `libsdrplay_api.so.3 => /usr/local/lib/libsdrplay_api.so.3`;
- `sdrplay.service` was `static` and had not been started.

On the radio boot (boot 8, with the plan):
- `sdrplay.service` started once;
- `ale-scan` printed `ale-scan: no RSP2 found`;
- the launcher stopped the service (`inactive success`, not failed; its journal ends `heartBeatThread: Exit`, `sdrplay_apiServiceWorkerThread: Exit`, `Deactivated successfully`);
- the scanner then waited in `no radio: no RSP2 found (plug in the RSP2)`.

At 45 s and at 105 s the state was the same: one try at the radio, one start of the
service, `ale-scan` `active success restarts=0`, no failed unit, system `running`.
gale-term showed `NO RADIO` and `No radio - no RSP2 found (plug in the RSP2)`. So nothing
looped. The service did not dump core on this stop. Whether it does on the HP is not
established.

## The message core

With `--core`, the image carries the MARS message core, `appliance-core` (Alex-Pennington/
phoenix_nest_mars, `src/appliance-core`): the message store, the precedence queue, acks,
the station book, nets and the operator log. It is one more service, and gale-term talks to
it on loopback.

- **Built** in the build VM with cmake (Release, target `appliance-core`), from the core
  checkout's commit (`--core-ref`). The VM needs `libsqlite3-dev`; the image has
  `libsqlite3-0` (listed in `image/mkosi.conf`; `python3` already pulled it in). The binary
  is also left beside the image, in the `--out` directory (`$OUT/appliance-core` in
  `scripts/build_image.sh`, default `.tmp/image/appliance-core`), for the test's fixture.
- **Runs** as `appliance-core.service`, user gale, after the data partition is mounted
  (`RequiresMountsFor=`). `libexec/appliance-core-launch` starts it with the places the image
  fixes on the command line: `--db-dir local/core`, `--captures local/captures`,
  `--api-port 4100` (127.0.0.1 only) and `--link-socket /run/gale/ale-scan.sock`, and the
  program that makes a burst, `--tx-cmd /opt/greybeard-ale/bin/gale-tx`, from the read-only
  image. The command line wins over the file (the core reads the file's settings first).
- **One settings file**, `local/appliance.conf` on the data partition, in the core's own
  `key = value` format. At the first start it is copied from `share/appliance.conf`: blank
  `station`, `tx-mode = 600S`, `link-gate = no`, `no-acks = no` (automatic ACKs on, sent
  through the same gale-tx-to-file route as any message) and `max-attempts = 3`.
  The station's call is `station`, else the first address in `local/own_address.txt`.
  The file may not name a program the core starts: with `tx-cmd`, `tx-arg` or `advisor`
  in it, the launcher does not start the core and reports "bad settings" naming the key,
  so no program on the writable data partition is ever run by the core.
  The core's transmit stays on gale-tx's burst WAV, the core's default `link`, so the
  file may not change the route or point the core at another one either. These keys get
  the same "bad settings": `link` (burst, s5066 or appa); `s5066-peers`, `s5066-port`,
  `s5066-sap`, `s5066-ttl`, `s5066-confirm` and `s5066-broadcast` (a STANAG 5066 node on
  127.0.0.1); and `appa-port` (a 110D Appendix A modem on 127.0.0.1). The launcher passes
  no `--link`, so with these refused the core can only send by gale-tx.
- **Clear states for settings**, as the scanner's launcher does. With no station, a key the
  image fixes, or a setting the core's `--check` refuses, the core is not started: the unit
  stays active (the launcher ends in `sleep infinity`), says why in its status text
  (`systemctl status appliance-core`) and in `local/core.json`, and does nothing more. It
  does not watch the files: a fix takes effect at the next start, `systemctl restart
  appliance-core` or a reboot. A start that passes `--check` and then fails exits, and
  `Restart=on-failure` starts it again every 10 s for as long as it keeps failing. gale-tx is
  not in the image yet, and that alone does not stop the start: the core runs, keeps the
  queue, and its log says why each send failed (`send failed (...), retry in N s`).
- **gale-term** gets `--core-port 4100` from `libexec/gale-term-launch` when the image carries
  the core. Messages then shows the core's messages, queue counts, newest log line and net,
  and the Send screen opens on the core route (`c` switches to the file route), with guided
  compose (`n`). So queue, acks, nets and the log all run in the core on the box.
- **The self-check** adds `unit_appliance-core`, its journal, `core_commit`,
  `core_unit_status`, `core_json`, and, from the API as gale-term asks it, `core_api`
  (status, a few fields), `core_net` (the open net, or the next scheduled one),
  `core_list` (newest 5), `core_log` (newest 6 lines), `core_log_net` (the newest schedule
  line), and `core_db` (each database's `PRAGMA integrity_check` and message count, read as user
  gale, so that the database's `-wal` and `-shm` files are never made by root). Its screens are drawn with
  `--core-port` and include the Send screen.
  Superseded 2026-11-23: a read-only open of a WAL database makes its `-wal` and `-shm`
  when they are not there, and `immutable=1` reads the main file only, missing what is
  still in a `-wal` (both measured on the host, SQLite 3.45.1, noble's). So `core_db` opens
  each database read-only when its `-wal` is there (the core running or killed), and
  read-only and `immutable=1` when it is not (the core stopped cleanly). The value ends in
  the mode, `(ro)` or `(ro,immutable)`. `core_files_before` and `core_files_after` list
  `local/core` around the read: name, size, mtime and sha256 of each file. Results below.
- **The test**, when `appliance-core` lies beside the image, adds a fixture: the settings file
  with made-up station `STA-B`, and a core database made on the host with the same binary,
  holding one ROUTINE message to made-up `STA-C` (kept queued there with `--link-gate` and no
  link) and a daily net, `FAKE IMAGE NET`, that opens itself two minutes later. It then
  checks, on every boot, that the core is active and answers as STA-B and that its database
  passes `integrity_check` with the message still in it; on boot 1, that gale-term's Messages
  header shows the core's counts, that Send opens on the core route, that tty1's own
  gale-term runs with `--core-port 4100` (the screens are the self-check's, drawn with its
  own `--core-port`), and that the box tried the message (the log has its attempts); on the
  last boot, that the box's own schedule opened the net; and after the clean power-off, that
  the core's outbox (`local/core/*-outbox/`) holds no WAV. The fixture's settings file
  sets no `tx-cmd`, since the launcher refuses one. `--tcg` runs QEMU without KVM, with
  four times the waits.

**Results, 2026-11-23 (measured, not on munin).** Commit `935f9c10a100` with the core at
phoenix_nest_mars `d34e2b4b271e`. The build VM's steps (the `VMEOF` block of
`scripts/build_image.sh`, run as it stands) ran directly in a cloud container, Ubuntu 24.04
as root with no `/dev/kvm`, with mkosi 20.2 and `cpio` installed there. The KVM build VM
itself and its ssh path were not run. Then `scripts/test_image_qemu.sh --tcg` (3 cuts):
`test_image_qemu: PASS (61 checks)`.

- Image 2,682,191,872 bytes, UKI 72 MB, as before.
- Under TCG the self-check report came 47 to 57 s after QEMU started (`systemd-analyze`
  37 to 42 s).
- On the box the fixture message was tried three times and then marked failed, each time
  with `cannot start /opt/greybeard-ale/bin/gale-tx`, because gale-tx is not in the image.
- The core database passed `integrity_check` after every cut, with the message in it.
- The box's schedule opened `FAKE IMAGE NET` as `NET-1`.
- Not shown in one VM: an ACK, which needs a second station (the core's own tests and
  `tests/test_gale_msg.py` RealCore cover it), and a received message, which needs the
  modem receivers (absent, *Build inputs*).

**The self-check's read with the core down, measured 2026-11-23 on munin.** Image built from
`1cfd1d4ffc29` (`--core`, core `d34e2b4b271e`), default run of
`scripts/test_image_qemu.sh` (KVM, 3 cuts): `test_image_qemu: PASS (75 checks)`, in run
`.tmp/test/20261123T104440Z`. After the usual boots the test adds three. In each boot with the
core down, `local/appliance.conf` carries `tx-cmd`, so the launcher reports "bad settings" and
never starts the core, and the self-check is the only thing that opens the database. The
test writes that file offline with debugfs, after replaying the data partition's journal
(`e2fsck -E journal_only`). Without the replay, the kernel's replay at mount put the old file
back, and the core started (measured in an earlier run).

| | killed core: power cut under the running core, then a boot with it down | core stopped cleanly: a boot with the core, ACPI power-off, then a boot with it down |
|---|---|---|
| `local/core` before the read | `STA-B.db`, `STA-B.db-wal` (135,992 bytes), `STA-B.db-shm` (4,096 bytes) | `STA-B.db` only: on the power-off the core closed it and SQLite removed the `-wal` and `-shm` |
| `core_db` | `STA-B.db ok messages=1 (ro)` | `STA-B.db ok messages=1 (ro,immutable)` |
| after the read | no file made. `STA-B.db` and `STA-B.db-wal`: same size, mtime and sha256. `STA-B.db-shm` rebuilt: 32,768 bytes, new mtime and sha256 | everything the same: names, sizes, mtimes, sha256 |

So with a `-wal` left, the read rebuilds the `-shm` (the WAL index), as any SQLite reader
does, and touches nothing else. The self-check's header says so. **Not measured:** a
SIGKILL of the core with the box still up. The image has no shell to send one, so the power
cut stands in for it. With the box up, the `-shm` would be current in memory, and whether the
read then rewrites it is NOT DETERMINABLE from this run.

## Updates (M6)

M6 in `docs/terminal-plan.md` section 7: A/B updates pushed from munin; exit test "an update
applies; a broken update rolls back by itself through boot counting". The plan's design
(section 2, Updates): munin pushes a new root over ssh into the idle slot, systemd-boot boot
counting [4] falls back by itself, and systemd-sysupdate is not used.

**Layout** (GPT, `image/mkosi.repart/`, supersedes the table under *What is in the image*):

| # | Partition | Size | What |
|---|---|---|---|
| 1 | ESP | 512 MiB | systemd-boot and one UKI per slot. Label `gale-esp`, mounted at `/boot` on the box (`etc/fstab`, automount) |
| 2 | root, slot A | 1536 MiB, fixed | erofs (about 1 GiB used), dm-verity. Label `gale-root_VERSION` |
| 3 | verity, slot A | 128 MiB, fixed | its hash tree (repart hashes 512-byte blocks: about 103 MiB for 1536 MiB) |
| 4 | root, slot B | 1536 MiB | empty in the factory image: label `_empty`, the no-auto flag (GPT bit 63) |
| 5 | verity, slot B | 128 MiB | the same |
| 6 | gale-data | 1 GiB | ext4, `/var/lib/gale`, as before. No update writes it |

The slots are fixed in size so that any later root fits either one. Image: 4.75 GiB apparent
(5,101,342,720 bytes, `BUILD.txt`). `build_image.sh` writes it fully allocated; `fallocate -d`
on munin makes it sparse (1.1 GiB allocated, same sha256, measured).

**Which slot boots.** Each UKI carries `roothash=` and, since M6, `root=/dev/mapper/root`.
systemd-veritysetup-generator opens the verity device from the partitions whose partition
UUIDs are the root hash's two halves (repart sets them so, measured in the build VM: the root
partition's UUID is the hash's first 128 bits, the verity partition's the last 128). So the
UKI alone picks the slot, and no partition is found by searching. The ESP is mounted at
`/boot` by `etc/fstab` (automount). systemd-gpt-auto-generator did not mount it: measured, no
`boot.automount` and `bootctl --print-esp-path` finding nothing, with `/boot` empty and
systemd-boot's `LoaderDevicePartUUID` set. Inference, not established: it stands down when
`root=` is on the command line. `/boot` and `/efi` stay empty in the root (`ExcludeFiles=` in
`10-root.conf`), so nothing is hidden under the mount. `panic=10` makes a kernel panic
reboot, so a try that panics moves the counter on.

**Versions.** `build_image.sh --image-version` (default: the build's UTC time,
`YYYYMMDD.HHMMSS`) goes into os-release as `IMAGE_VERSION`, so into each UKI's `.osrel`.
systemd-boot orders UKIs by `IMAGE_ID`, then by version, newest first, and puts an entry
with no tries left last [4]. No `loader.conf` default is set, so it boots the first.

**Boot counting.** `scripts/push_update.sh` names the new UKI `gale-terminal_VERSION+3.efi`.
systemd-boot renames it at each try (`+2-1`, `+1-2`, `+0-3`). `gale-boot-check.service` is
required by `boot-complete.target` (`image/mkosi.extra/usr/lib/systemd/system/`), which
`systemd-bless-boot.service` waits for. Only a counted entry's boot pulls these in
(systemd-bless-boot-generator), so on a factory or settled entry the check does not run.
`libexec/gale-boot-check` passes when gale-term.service runs `gale_term.py` as the same
process, with no restart, for 10 s, and neither emergency.target nor rescue.target is
active, within 90 s. It does not ask for the data partition: without it gale-term runs its
error screen, and that box needs repair, not a rollback. Passed: `systemd-bless-boot` renames
the UKI without its counter. Failed on a counted try (`systemd-bless-boot status` is
`indeterminate`): it reboots. With no tries left, systemd-boot boots the other slot's UKI.
Each step prints `GALE-BOOT-CHECK ...` on the serial console.

**A try that never reaches the check.** A counted try can stop short of userspace's check:
in the initrd (a root that never appears or does not mount) or in the root's emergency or
rescue mode. Left alone it would sit there and its counter would never move. So
`emergency.service` and `rescue.service` carry a drop-in, in the initrd and in the root
alike: `image/boot-try/`, which `scripts/build_image.sh` passes to both mkosi builds as an
extra tree (one source for both). Its `usr/lib/gale-boot-try/reboot-if-counted` reads the
loader's EFI variables: on a counted try (`LoaderBootCountPath` is set, or the selected
entry's name carries `+LEFT[-DONE]`) it prints `GALE-BOOT-TRY ... rebooting in 15 s` on the
console, waits 15 s and reboots. On a settled entry it does nothing, and emergency and
rescue behave as before.

**ssh.** `openssh-server` is in the image. `etc/ssh/sshd_config.d/10-gale.conf`: public key
only, root only (`PermitRootLogin prohibit-password`), no forwarding, the one key file
`/etc/ssh/gale_authorized_keys` on the read-only root. That file is the build input
`--ssh-key` (*Build inputs*). Without it `ssh.service` and `gale-ssh-hostkey.service` are
skipped by condition. The host key is made at the first boot with sshd, in
`/var/lib/gale/ssh/` (root only), so it is the same in either slot and munin's
`known_hosts` holds across updates. Without the data partition a key for that boot only is
made in `/run`. The package's own host keys are removed from the image (`RemoveFiles=`).
sshd starts at boot: `ssh.socket` is disabled. It is not masked, because noble's
`ssh.socket` installs itself as `RequiredBy=ssh.service`, and with it masked sshd never ran
(measured on the first build).

**The push**, `scripts/push_update.sh [--image RAW] --key KEY [--tries N] [--reboot] HOST`,
from munin. Its header has the steps. In short: it reads the new image here (root and
verity partitions, the UKI, whose root hash must match the two partitions' UUIDs, and a
version higher than the box's); asks the box which slot it runs (`dmsetup table root`); refuses
when the running entry is still a counted try, because the other slot is then its way back;
removes the UKIs that do not boot the running slot; marks the other slot `_empty`, writes root
and verity over ssh with `dd` and reads both back (sha256); gives the slot the new partition
UUIDs, labels and the read-only flag (`sfdisk --part-uuid`, `--part-label`, `--part-attrs`);
and copies the UKI in with its counter. `--status` prints the box's slots and UKIs and changes
nothing. The data partition is never opened, and its GPT entry is left as it is.

**The test**, `scripts/test_update_qemu.sh --base RAW --update RAW --broken RAW --key KEY`,
is M6's exit test in QEMU (the script's header lists the boots and checks). It gives the box
a network, unlike `test_image_qemu.sh`: QEMU user-mode networking with the guest's port 22
forwarded to a 127.0.0.1 port, and `-no-reboot`, so each boot is one QEMU run. The three
images are built in that order with the same `--ssh-key`, `--broken` with `--fault gale-term`.
Added 2026-11-23: a fourth image, `--broken-root`, built with `--fault root`: its UKI's command
line adds `systemd.verity_root_data=` naming a partition UUID no disk has, so the initrd
never finds the root. The test pushes it after the fallback, and checks its three tries and a
second fallback (*Results, the initrd*, below).

**Results, 2026-11-23 (measured on munin, KVM).** Three images built from `fccfcfb5d156`
(`--core`, core `d34e2b4b271e`), versions `20261123.125945` (base), `20261123.130604`
(update) and `20261123.131248` (broken), 372 to 394 s each in the warm build VM.
`scripts/test_update_qemu.sh`: `test_update_qemu: PASS (34 checks)`, exit 0, run
`.tmp/test-update/20261123T131916Z`.

| Boot | What happened |
|---|---|
| 1, base | slot A (`/dev/vda2`), the factory UKI, assessment `clean`, sshd up with the key; `sshd -T`: no password or keyboard-interactive login. `push_update.sh --status` read slot B as `_empty` |
| push | the update into slot B: 102 s on munin's loopback, of which the root (1536 MiB) 73 s and the verity tree 5 s; both read back with the same sha256. Entry `gale-terminal_20261123.130604+3.efi`. The box rebooted on `--reboot` |
| 2 | entry `...+3.efi` (systemd-boot counted the try), slot B, the update's version. `GALE-BOOT-CHECK OK gale-term running 10s`, then `systemd-bless-boot status` `good`, and the UKI renamed `gale-terminal_20261123.130604.efi` |
| 3 | a plain reboot: the update again, entry without a counter, assessment `clean` |
| push | the broken update into slot A, over the base: the push removed the base's UKI first (it booted slot A) |
| 4, 5, 6 | entries `+3`, `+2-1`, `+1-2`: each time `GALE-BOOT-CHECK FAIL after 90s: gale-term activating/auto-restart`, then the box rebooted by itself, 104 to 105 s after QEMU started |
| 7 | systemd-boot booted the update on slot B by itself: entry `gale-terminal_20261123.130604.efi`, assessment `clean`, no boot check run. The broken UKI is `gale-terminal_20261123.131248+0-3.efi` |
| after | ACPI power-off. The data partition: `e2fsck -fn` exit 0; a 1 MiB marker file written before boot 1 reads back the same (offline, and over ssh on boots 2, 3 and 7); the ext4 UUID and the partition's GPT entry (start, size, UUID, label) are as before boot 1 |

On every boot after the first, the box's ssh host key matched the one munin saw on boot 1
(strict `known_hosts`), so the host key on the data partition holds across slots.
`local/boots.log` kept the previous boot's record each time. It logged 4 boots of the 7
when the fallback boot read it, so the three failed tries wrote none. Inference, not
established: the self-check waits for the end of boot, which a failing try never reaches
before it reboots. The test allows 4 to 7.

The default test and `--data-fail all` on the base image of the same build: see *The
existing tests on the M6 image*, below.

**Results, the initrd (measured 2026-11-23 on munin, KVM).** Four images built from
`21d00db7a3f2` (`--core`, core `d34e2b4b271e`): base `20261123.143557`, update
`20261123.144240`, broken (`--fault gale-term`) `20261123.144940`, broken root (`--fault
root`) `20261123.145622`. `scripts/test_update_qemu.sh`: `test_update_qemu: PASS (46
checks)`, exit 0, run `.tmp/test-update/20261123T150249Z`. Boots 1 to 7 as in the table above. Then:

| Boot | What happened |
|---|---|
| push | the broken-root update into slot A, over the broken one: the push removed `gale-terminal_20261123.144940+0-3.efi` first |
| 8, 9, 10 | entries `+3`, `+2-1`, `+1-2`. Each time the initrd waited out the root device and entered emergency mode, and the console showed `GALE-BOOT-TRY emergency in the initrd on counted entry gale-terminal_20261123.145622+N...: rebooting in 15 s`. No self-check, no boot check, no multi-user. The box rebooted by itself 110 to 112 s after QEMU started |
| 11 | systemd-boot booted the update on slot B by itself: assessment `clean`, no `GALE-BOOT-CHECK` or `GALE-BOOT-TRY` line. The broken-root UKI is `gale-terminal_20261123.145622+0-3.efi`. The data partition kept as before (marker, ext4 UUID, GPT entry, `e2fsck -fn` exit 0 after power-off) |

Found on the way (measured): in the initrd, `tail -c +5` on the efivarfs file fails with
`cannot seek to relative offset 4: Illegal seek`, so the first run printed the entry as
`unknown`. It still rebooted (it had read `LoaderBootCountPath`). The script now reads
through `cat`. A `Failed to connect to bus` line follows the message on the console. Its
source is NOT DETERMINABLE from the log, and the box rebooted all the same. The script now
falls back to `systemctl --force reboot` when the plain call fails. That fallback was not
exercised.

Not exercised: the drop-in in the root (emergency or rescue there on a counted try), and
emergency or rescue on a settled entry. Measured only that a settled entry's normal boots
are unchanged: the default test on the same base image passes, below.

**The existing tests on the M6 image**, the base image above (with `--ssh-key` and the
core): `scripts/test_image_qemu.sh` (3 cuts, no network) `PASS (79 checks)`, run
`.tmp/test/20261123T133139Z`, and `--data-fail all` `PASS (52 checks)`, run
`.tmp/test/20261123T133507Z`, both exit 0. On the `21d00db7a3f2` base image (with the boot-try drop-ins):
the default test `PASS (79 checks)`, exit 0, run `.tmp/test/20261123T152226Z`. `--data-fail
all` was not run again on it. Without a network sshd still runs (`ssh: active`
in the self-check), and no unit failed.

**Not measured, or not built:**
- On the HP. Everything above is QEMU with OVMF.
- A try that never reaches userspace: a root that does not mount, or a hung initrd. The
  initrd's emergency mode does not reboot, so such a try would sit there and its counter
  would not move until the power is cycled (Inference). `panic=10` covers a kernel panic
  only, and was not exercised.
  Superseded 2026-11-23: built (*A try that never reaches the check*, above), and the
  initrd case measured (*Results, the initrd*, below). A hang that never enters emergency
  mode is still not covered: nothing reboots it.
- emergency.target in the root on a counted try: it stops gale-boot-check.service rather
  than failing it, so nothing reboots (Inference, not exercised).
  Superseded 2026-11-23: the same drop-in reboots it. Not exercised in the root: the test
  makes the initrd fail, not the root.
- A push interrupted part way. By the design the slot stays `_empty` with no UKI, and the
  running slot is untouched; not exercised.
- A push over a real network, its time, and the WireGuard path.
- A box whose running entry is a counted try is refused by the push (`indeterminate`); the
  refusal path was not exercised.
- An older image cannot be pushed (the version check). A rollback to an older build needs a
  new build with a higher version.

## TODO (not in the prototype)

- **A/B and boot counting** (M6): a second root slot, and systemd-boot boot counting [4], so
  a failed boot falls back. Today there is one root and one UKI.
  Superseded 2026-11-23: built (*Updates*, below).
- **Grow the data partition** to fill the HP's SSD at first boot (systemd-repart with
  `GrowFileSystem=`). Today it is a fixed 1 GiB.
- **sshd** for munin's pushed updates and maintenance (`docs/terminal-plan.md` section 2). It
  needs host keys and an authorized key from the credentials input, and a writable place for
  them.
  Superseded 2026-11-23: built (*Updates*, below). The authorized key is a build input
  (`--ssh-key`), on the read-only root; the host key is made on the data partition.
- **The GPS** as the boot clock: a `gps_pps.py` unit and the step that sets the clock from
  GPS (`docs/terminal-plan.md` section 2, Clock). `gps_pps.py` is in the image, and no unit
  runs it.
- **gale-term's "no radio" wording**: it shows `scanner stopped`. Saying "no radio" needs a
  change to `tools/gale_term.py`, which this work did not make. Superseded 2026-11-22: built
  (scanner's states, item 2). Not yet measured in QEMU.
- **Firmware trim**: `linux-firmware` is most of the root. The HP needs i915, so cutting the
  rest is safe only once its hardware is known.
- **Secure Boot**: the UKI is unsigned. On the HP, Secure Boot is turned off in the UEFI
  setup, or the image is signed (mkosi `SecureBoot=`).
- **Emergency output** goes to the serial console only, which the HP lacks. A boot that
  fails before gale-term shows nothing on the screen.

## What the HP still needs on arrival

> **Correction, 2026-11-25: the HP plan is stale (Alex).** The hardware changed. The terminal
> is Gangleri: a Dell OptiPlex 5070 running Linux Mint 22.3, station user `mint` (the machine
> that was voror's). It is not the HP EliteDesk 800 G5 Mini. Where this document says "the
> HP", that plan is stale; the text is kept as it was written. The Gangleri of the earlier
> sections and results is the old Zotac, now retired. On Gangleri the operator screen is the
> gale-web kiosk on tty1 (`docs/gale-kiosk.md`); gale-term is frozen and has no place in the
> field build (Alex, 2026-11-25).

- **The driver check:** `lspci -k` and `lsmod` on the image booted on the HP, to show
  `i915` (UHD 630), `e1000e` (I219-LM), `snd_hda_intel` (CX20632), `snd_usb_audio` and
  `cdc_acm` are bound (`docs/terminal-plan.md` section 2). The NVMe or SATA disk must come up
  in the initrd. `vmd` is included for the case where Intel VMD is enabled in the UEFI
  setup (Inference: whether the 800 G5 Mini ships with VMD on is not established).
- **Its USB port paths**, for `--radio-usb` and `--op-usb`.
- **The SDRplay input** and the **credentials input**, as above. Superseded 2026-11-23:
  the SDRplay input is built (`--sdrplay`). What only the HP and the RSP2 can show:
  `sdrplay_apiService` finding the RSP2 over USB with `70-gale.rules` and without the
  installer's `66-sdrplay.rules`, `ale-scan` streaming and decoding on the air through
  the API, the launcher's retry when the RSP2 is plugged in after boot
  (`/dev/gale-rsp2`), the service's write to its hidden file under `/etc` (named in the
  binary's strings) on a read-only root, and its CPU load on the HP.
- **The factory flash** (`docs/terminal-plan.md` section 2, step 3): write
  `gale-terminal.raw` to the internal SSD, and set the UEFI to boot it. That needs hands
  once per unit.
- **The power-pull test on the real box**: M5's exit asks for 5 pulls. This prototype did 3
  in QEMU.

## Not established

- Anything on the HP's own hardware: drivers, firmware, its UEFI's handling of the image,
  its boot time.
- The udev rules, with real devices.
- The radio path. No SDRplay API is in the image, so `ale-scan` never drove an RSP2 here.
  Superseded 2026-11-23: a private image (`--sdrplay`) has the API. Its service starts in
  QEMU and `ale-scan` reaches the device search. The RSP2 itself is not established, and
  QEMU cannot establish it.
- M5's full exit sequence: "clock not set", then GPS time, then the WWV sync, then words. The
  image has no GPS unit and no `wwv_live`.
- Whether a cut during a write to `lqa.sqlite` loses anything. The test's replay writes
  nothing there (replay words are skipped), so the database checked after each cut is empty.
- Why the boot-time fsck was stopped in that one boot (see *Power cut*). Its journal was
  volatile.
- Why the build VM's repart ran out of space at 3 GiB of memory.
- Every greybeard-ale unit needs the data partition (`RequiresMountsFor=`). If it ever fails
  to mount, tty1 stays blank. A terminal that shows "no data partition" instead is not
  built. Superseded 2026-11-22: built (*The data partition*, above). gale-term no longer
  needs the partition, and the fstab line has `nofail`. Not established: the boot without
  the partition, and the full-screen error on tty1, are not yet measured in QEMU.
  Superseded 2026-11-23: measured in QEMU, for a missing partition and for one that will
  not mount (*The data partition failure cases, measured*, above). Still not established:
  either case on the HP's own hardware.

## References

[1] Canonical, "Ubuntu 24.04 LTS (Noble Numbat) cloud images." [Online]. Available:
https://cloud-images.ubuntu.com/noble/current/

[2] Canonical, "cloud-init: NoCloud." [Online]. Available:
https://cloudinit.readthedocs.io/en/latest/reference/datasources/nocloud.html

[3] systemd project, *mkosi*, version 20.2 (Ubuntu 24.04's package), LGPL-2.1-or-later,
https://github.com/systemd/mkosi. Its manual is `mkosi/resources/mkosi.md` in the package.

[4] systemd, "Automatic Boot Assessment." [Online]. Available:
https://systemd.io/AUTOMATIC_BOOT_ASSESSMENT/
