# The data store on the station terminal: install notes

These files set up the greybeard data store on the station terminal: the WD Black on internal
SATA, mounted at `/srv/greybeard-store`, and exported over NFSv4 to the big brain over the
station LAN, firewalled (Alex's ruling, docs/station-build-voror.md Finding 11). `station-setup`
stage 3 does the sharing; see "Sharing over the LAN" below.

*Superseded 2026-11-26 (Finding 11), kept as written:* exported over NFSv4 to a big brain on a
private Ethernet link. Retargeted from the store staging prepared on Gangleri: the port is now `eno1`,
the drive is on internal SATA, not USB, and the station user is the user the member created at
install.

Run every step from this directory, on the station terminal, with sudo. `STATION_USER` below is
the station user's login name.

## The hardware

- **Drive.** WD Black WD2003FZEX, serial WD-WMC6N0J48614, about 2 TB, on internal SATA. It
  becomes ext4, label `greybeard-store`.
- **Network.** The station LAN, on the uplink (`eno1` on Gangleri). The big brain is reached
  at its LAN address (`BIG_BRAIN_ADDRS` in `station-setup`; munin, 192.168.5.238).

*Superseded 2026-11-26 (Finding 11), kept as written:*
- **Port.** `eno1`, the terminal's onboard Ethernet. It carries the private link and nothing
  else, so the terminal's own uplink must come through another interface (Wi-Fi or a second
  port).
- **The private link.** 10.77.0.0/24, the station terminal at 10.77.0.1. It overlaps no estate
  subnet. No gateway, no DNS, no forwarding, DHCP on `eno1` only.

## 1. The disk and the mount

    sudo ../../../scripts/store_first_run.sh --user STATION_USER

It finds the disk by serial and size, shows it, and asks for the serial typed back before it
erases anything. It mounts the store by UUID at `/srv/greybeard-store` through
`systemd/srv-greybeard-store.mount.in`, and lays out `jobs/{pending,running,done,failed}`,
`results/` and `greybeard-ale/`, owned by the station user. Run it with `--dry-run` first to see
what it found. `systemd/fstab.alternative` is the fstab line for anyone who mounts by hand
instead: one of the two, never both.

**SATA link power saving off, before the store is used.** With Mint's default
`med_power_with_dipm`, the store drive dropped off SATA twice (station-build-voror.md, Finding 9).
`station-setup` stage 2 installs `udev/60-greybeard-sata-alpm-off.rules` as
`/etc/udev/rules.d/60-greybeard-sata-alpm-off.rules` and sets `max_performance` on every
`/sys/class/scsi_host/host*` at once, before it formats or uses the store. By hand:

    sudo install -m 644 udev/60-greybeard-sata-alpm-off.rules /etc/udev/rules.d/
    sudo udevadm control --reload
    for f in /sys/class/scsi_host/host*/link_power_management_policy; do
      echo max_performance | sudo tee "$f" >/dev/null
    done
    cat /sys/class/scsi_host/host*/link_power_management_policy   # all max_performance

## Sharing over the LAN (station-setup stage 3)

Run `sudo station-setup`; stage 3 asks once, then:

- writes `/etc/exports.d/greybeard-store.exports`: `/srv/greybeard-store` to each address in
  `BIG_BRAIN_ADDRS`, one entry each (not a subnet), `rw,sync,no_subtree_check,all_squash`,
  `anonuid`/`anongid` the station user's, `sec=sys`;
- installs `nfs/nfs.conf.d-greybeard-store.conf` (NFSv4 over TCP only, no host bind) and
  `systemd/nfs-server-requires-store.conf` (`RequiresMountsFor` on the store), and starts
  nfs-server;
- lets TCP 2049 in through ufw only from each `BIG_BRAIN_ADDRS` address, on the LAN uplink;
- removes the retired link's two ufw rules (2049 from 10.77.0.0/24 on `eno1`, and DHCP 67 on
  `eno1`), and nothing else;
- disables `greybeard-store-dhcp` if it is enabled, and never enables it. `store-link` never
  autoconnects, and is deleted on a yes.

Sections 2 to 5 below are the retired private link, kept as written.

## 2. The private port: no other profile on eno1, static address, no forwarding

*Superseded 2026-11-26 (Finding 11): the private link is retired. Kept as written.*

Any NetworkManager Ethernet profile other than `store-link` that is bound to no interface, or
to `eno1`, would claim `eno1` when a cable is plugged in. Turn autoconnect off on each, found by
type rather than by name. A fresh install has one, usually `Wired connection 1`. Do this at the
console, or over a session that does not arrive on `eno1`, because it can take down the
terminal's current wired address:

    ENO1_MAC=$(cat /sys/class/net/eno1/address)
    nmcli -t -f NAME,TYPE con show | while IFS=: read -r name type; do
      [ "$type" = 802-3-ethernet ] || continue
      [ "$name" = store-link ] && continue
      ifname=$(nmcli -g connection.interface-name con show "$name")
      mac=$(nmcli -g 802-3-ethernet.mac-address con show "$name" | tr 'A-F' 'a-f' | tr -d '\\')
      if { [ -z "$ifname" ] || [ "$ifname" = eno1 ]; } && { [ -z "$mac" ] || [ "$mac" = "$ENO1_MAC" ]; }; then
        sudo nmcli con mod "$name" connection.autoconnect no && echo "autoconnect off: $name"
      fi
    done

`nmcli -t` escapes a `:` inside a name as `\:`. A profile named with a colon is skipped by
the loop, so check `nmcli -f NAME,TYPE,AUTOCONNECT con show` afterwards.

Then the link profile and the forwarding switch:

    sudo install -m 600 -o root -g root network/store-link.nmconnection \
      /etc/NetworkManager/system-connections/store-link.nmconnection
    sudo nmcli con reload
    sudo install -m 644 network/90-greybeard-store-noforward.conf /etc/sysctl.d/
    sudo sysctl --system

## 3. DHCP on eno1 only

*Superseded 2026-11-26 (Finding 11): no DHCP from the station; `greybeard-store-dhcp` is never
enabled. Kept as written.*

`dnsmasq-base` comes with NetworkManager. Check it is there (`dpkg -s dnsmasq-base`), then:

    sudo install -d /etc/greybeard-store
    sudo install -m 644 dhcp/greybeard-store-dhcp.conf /etc/greybeard-store/dnsmasq.conf
    sudo install -m 644 dhcp/greybeard-store-dhcp.service /etc/systemd/system/
    sudo dnsmasq --test --conf-file=/etc/greybeard-store/dnsmasq.conf
    sudo systemctl daemon-reload
    sudo systemctl enable --now greybeard-store-dhcp.service

## 4. NFS export, to the link's subnet only

*Superseded 2026-11-26 (Finding 11): the export is to `BIG_BRAIN_ADDRS` only, not a subnet
(see "Sharing over the LAN"). Kept as written.*

    sudo apt-get install -y --no-install-recommends nfs-kernel-server
    sudo install -d /etc/exports.d /etc/nfs.conf.d /etc/systemd/system/nfs-server.service.d
    sed -e "s/@STATION_UID@/$(id -u STATION_USER)/" -e "s/@STATION_GID@/$(id -g STATION_USER)/" \
      nfs/greybeard-store.exports | sudo tee /etc/exports.d/greybeard-store.exports >/dev/null
    sudo install -m 644 nfs/nfs.conf.d-greybeard-store.conf /etc/nfs.conf.d/greybeard-store.conf
    sudo install -m 644 systemd/nfs-server-requires-store.conf \
      /etc/systemd/system/nfs-server.service.d/greybeard-store.conf
    sudo systemctl daemon-reload
    sudo systemctl restart nfs-server
    sudo exportfs -v

## 5. Firewall: open the link and nothing else

*Superseded 2026-11-26 (Finding 11): ufw lets 2049 in only from `BIG_BRAIN_ADDRS` on the LAN
uplink, and these two rules are removed. Kept as written.*

On a fresh install ufw may be absent, or present and inactive. This works in all three cases.
When ufw is not yet active it sets the station's base policy first: deny incoming, deny routed,
and ssh only on `wg0`, as on Gangleri. Run it at the console, or over ssh that arrives on
`wg0`: an ssh session that arrives any other way is cut when ufw comes on.

    command -v ufw >/dev/null || sudo apt-get install -y --no-install-recommends ufw
    if ! sudo ufw status | grep -q '^Status: active'; then
      sudo ufw default deny incoming
      sudo ufw default allow outgoing
      sudo ufw default deny routed
      sudo ufw allow in on wg0 to any port 22 proto tcp comment 'ssh from the mesh only'
    fi
    sudo ufw allow in on eno1 proto udp from any port 68 to any port 67 comment 'store DHCP'
    sudo ufw allow in on eno1 proto tcp from 10.77.0.0/24 to 10.77.0.1 port 2049 comment 'store NFSv4'
    sudo ufw status | grep -q '^Status: active' || sudo ufw --force enable
    sudo ufw status verbose

`ufw allow` skips a rule that is already there, so a second run changes nothing. Routed
traffic stays denied.

## Why NFS rather than Samba

Both ends are Linux. NFSv4 keeps POSIX owners, modes and atomic renames, which the job queue
depends on. It is in the kernel, and it needs one TCP port. Samba would add a user database
and a second permission model for no gain.

## Checks after install

    findmnt /srv/greybeard-store      # ext4, LABEL greybeard-store
    systemctl is-active nfs-server    # active
    sudo exportfs -v                  # /srv/greybeard-store to each BIG_BRAIN_ADDRS address only
    sudo ufw status | grep 2049       # 2049/tcp ALLOW IN from each of them, on the uplink, nothing else
    ss -lun 'sport = :67'             # nothing: no DHCP server on the station
    systemctl is-enabled greybeard-store-dhcp   # disabled (or not installed)

*Superseded 2026-11-26 (Finding 11), the private link's checks kept as written:*

    findmnt /srv/greybeard-store      # ext4, LABEL greybeard-store
    ss -lntu | grep -E ':2049|:67 '   # 2049 and 67 listen; ufw lets them in on eno1 only
    systemctl is-active greybeard-store-dhcp nfs-server   # active, active, with or without a cable
    sudo exportfs -v                  # /srv/greybeard-store to 10.77.0.0/24
    sysctl net.ipv4.ip_forward        # 0
    ip -br addr show eno1             # 10.77.0.1/24 once a cable has carrier
    nmcli -f NAME,TYPE,AUTOCONNECT con show   # only store-link autoconnects on Ethernet

## Client

See `client/big-brain.md`.
