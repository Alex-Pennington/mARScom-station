# Big brain: a parked compute server for the modem work (option)

An option, not a commitment. **big brain** would be a named `do-compute` server for heavy
modem jobs, such as mutation sweeps, timing searches and long calibration runs, that are too
big for saga or munin. It exists only as a snapshot while idle, so it costs storage, not
hourly time, between uses.

Nothing has been created yet: there is no `bigbrain` server or snapshot, and its size has not
been chosen.

Source: `greybeard-digital-ocean-compute`, README section "Named servers: park and wake". Run
`do-compute` from saga or munin. That README is the authority. Where it and this page differ,
it wins.

## Stage it once

    do-compute server create bigbrain --size c-16 --profile mars --job "modem big brain: staging"
    do-compute ssh bigbrain        # install and build what the modem work needs
    do-compute park bigbrain       # shut down, snapshot, delete the droplet

`c-16` here is only an example.

## Each use

    do-compute wake bigbrain --ttl 3h --job "<kind of job>"
    do-compute ssh|run|push|pull bigbrain ...
    do-compute park bigbrain
    do-compute servers             # up or parked, and storage cost

## Constraints

- **Size and cost:** `c-8` is $0.25/h, `c-16` $0.50/h and `c-32` $1.00/h. Each start
  counts at least one hour against the trial cap.
- **The first size fixes the disk.** A snapshot taken from `c-16` (200 GB) cannot wake on
  `c-8` (100 GB). Stage it on the smallest size you will use, and wake it bigger with
  `--size`.
- **It is not on the VPN tunnel.** It has a public address and takes an SSH key only. Its
  address and host key change at every wake. The `ondemand-N` job hosts stay tunnel-only.
- **Expiry parks it.** When the TTL runs out, the timer parks it rather than destroying it.
  `do-compute down` refuses it.
- **Leave no recordings on it when you park it.** A snapshot keeps the whole disk, and uror
  is the only permanent home for recordings. Pull the results, then delete the inputs before
  you `park`.
- **Snapshots pile up.** The present token cannot delete snapshots, so each park adds one at
  $0.06 per GB a month. Old snapshots stay until someone deletes them in the DigitalOcean
  console.
- **Labels are stored at DigitalOcean.** A `--job` label names the kind of job only: no
  frequencies, calls, schedules or plan contents.
