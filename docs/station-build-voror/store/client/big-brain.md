# Big brain: client side of the greybeard store

The big brain is a compute box on the station LAN: munin, as extra compute only. It reaches
the station terminal's store over the LAN, firewalled (Alex's ruling, "Over the LAN,
firewalled"; docs/station-build-voror.md, Finding 11). It works jobs off the store and writes
results back to it. It holds no data of record.

## Network

- It is on the station LAN, at a fixed address. That address is in the station's
  `BIG_BRAIN_ADDRS` (`station-setup`'s variable block; munin is 192.168.5.238). The station
  exports the store to that address only, and its firewall lets NFS (TCP 2049) in from it
  alone.

*Superseded 2026-11-26 (Finding 11), kept as written:* The big brain is a compute box on the
station terminal's private link (eno1, 10.77.0.0/24).
- It takes a DHCP lease from the station terminal (10.77.0.10-14), or a fixed one through a
  `dhcp-host` line. The station terminal pushes no gateway and no DNS server, and routes
  nothing, so the box reaches the station terminal and nothing else.
- It has no other network interface up: no Wi-Fi and no second Ethernet.

## Mount the store

Mount the station terminal by name: `gangleri.lan`, which the station router's DNS
(192.168.5.1, domain `lan`) resolves. Today the name resolves to 192.168.5.197, a DHCP lease
with no router reservation, so the address can change. A DHCP reservation on the router for
`eno1`'s MAC, `e4:54:e8:68:05:86`, would fix it. That reservation is open, for Alex.

    sudo apt install nfs-common
    sudo mkdir -p /mnt/greybeard-store
    # /etc/fstab
    gangleri.lan:/srv/greybeard-store  /mnt/greybeard-store  nfs4  rw,hard,noatime,vers=4.2,_netdev,x-systemd.automount  0  0

*Superseded 2026-11-26 (Finding 11), kept as written:*

    10.77.0.1:/srv/greybeard-store  /mnt/greybeard-store  nfs4  rw,hard,noatime,vers=4.2,_netdev,x-systemd.automount  0  0

Every file it writes lands on the store owned by the station user (all_squash, with
`anonuid` and `anongid` set to that user's uid and gid in the export `station-setup` writes,
`/etc/exports.d/greybeard-store.exports`).

## Work loop

The store layout is `jobs/` and `results/` beside `greybeard-ale/<host>/<what>/`.

1. Claim a job by atomic rename: `jobs/pending/<id>` to `jobs/running/<id>`. A failed rename
   means another worker took it, so skip it.
2. Copy the job's inputs to local scratch, `/scratch/<id>/`.
3. Run it. Write output to `results/<id>.partial/`, then rename that to `results/<id>/` when
   complete. A reader never sees a half-written result.
4. Move the job to `jobs/done/<id>` or `jobs/failed/<id>`, with a log.
5. Clear `/scratch/<id>/` with `/bin/rm -rf -- /scratch/<id>`. The local disks hold tools and
   scratch only, and scratch is cleared after every job, whatever the outcome.

## Never keys the radio

- No radio, CAT, PTT, sound card or serial interface to a transmitter is attached or
  configured, and no job may need one.
- It may run decode work as overflow compute. On Alex's ruling, munin is *"only to be used as
  a extra compute when needed"*. It holds no data of record, and it never keys a radio.

  *Superseded 2026-11-26 (Alex's ruling above), kept as written:* It runs no ale-engine,
  ale-scan, gale-rx or other transmit-capable service. Jobs are offline compute on recordings
  and files only.

*Superseded 2026-11-26 (Finding 11): on the LAN the box has routes to other hosts, so this no
longer holds. Kept as written:* With no route off the link, it cannot reach munin, saga or any
transmitter host.

## Shell access from the station terminal only

*Superseded 2026-11-26 (Finding 11): this section is the private link's (10.77.0.x addresses).
On the LAN the big brain keeps its own ssh setup. Kept as written.*

    # /etc/ssh/sshd_config.d/10-station-only.conf
    AllowUsers *@10.77.0.1
    PasswordAuthentication no

Firewall it as well: `ufw default deny incoming` and
`ufw allow in from 10.77.0.1 to any port 22 proto tcp`. Reach it from the station terminal
(`ssh <user>@10.77.0.10`), or from saga through the station terminal
(`ssh -J <station> <user>@10.77.0.10`).
