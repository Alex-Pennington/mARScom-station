# Proposal: the power primitive, a UPS service and controlled shutdown (#129)

Layer: Network management (station status) and Physical (the UPS). A proposal for Alex's review.
Nothing here is built.

## Summary

No station program knows about power today. If the mains fails, the core, gale-rx, gale-key, the
kiosk and the store writer all stop mid-write, and so does the 857Draws unit's Pi on Har.

The proposal has the same shape as the tuner primitive (#111): one small interface, with one
provider per kind of UPS. A new service, `gale-power`, reads the UPS through its provider and does
two things:

1. **It reports power.** The station's status and the kiosk get one power line: on mains, or on
   battery with the charge and the minutes left, or shutting down.
2. **It shuts the station down in order** when the mains has been off longer than a set time, or
   when the battery runs low. No new key starts. A key already on the air ends.
   Then the services stop in order, the stores close
   their files, and the host powers off. When the mains comes back, the station starts by itself.

The first real provider is Network UPS Tools (NUT), the standard Linux UPS layer, which already
drives most USB UPS families. A simulated provider lets T1 prove the whole sequence with no UPS
attached.

MIL-STD-188-141B asks the same thing of an ALE station's memories: channel memory is nonvolatile
(A.4.3.1), and LQA memory and message memory are kept "for not less than one hour during power down
or loss of primary power" (A.4.3.3.2, A.4.3.5). An ordered shutdown is how a PC-based station meets
that: the files on disk are closed and whole.

The choices that are Alex's are at the end: which UPS, the two thresholds, what the UPS powers,
and how the station test proves the power-off.

## The design

### The interface

`tools/power_primitive.py` holds `PowerProvider`. A provider answers one question, `read()`:

| Field | Meaning |
|---|---|
| `source` | `mains`, `battery` or `unknown` |
| `charge_pct` | 0-100, or null |
| `runtime_s` | the UPS's estimate of time left on battery, or null |
| `low_battery` | the UPS's own low-battery flag (NUT `LB`) |
| `faults` | a list in words (overload, battery replace, communication lost) |
| `at` | the time read |

and two actions: `arm_restart(delay_s)` (tell the UPS to cut its output after a delay and restore
it when the mains returns, so the host sees power come back) and `describe()` (model and family
in words; never a serial).

| Provider | Built | What it reads |
|---|---|---|
| `nut` | now | a NUT server on the station host (`upsd`, the family's NUT driver), read over NUT's local TCP protocol. NUT's own `upsmon` is not run, so the station has one shutdown owner |
| `sim` | now | a file the test writes (source, charge, runtime, faults); used by T0 and T1 |
| `none` | now | no UPS fitted: `source: unknown`, no shutdown ever starts, the power line says "no UPS" |

A UPS family that NUT does not drive gets its own provider. Inference: NUT's `usbhid-ups` driver
covers the common USB desktop UPS units; this is from NUT's published hardware list, not checked
on a unit here.

### The service

`gale-power` runs on each terminal (Gangleri, Har) as a systemd unit, as user `gale`, with a
`polkit` rule that lets it run `systemctl poweroff` and nothing else. It reads the provider every
2 s and keeps a state:

| State | Entered when | What happens |
|---|---|---|
| `mains` | `source: mains` | nothing |
| `on-battery` | `source: battery` | the power line shows charge and minutes left; a timer starts |
| `shutting-down` | the timer passes the **on-battery delay**, or `runtime_s` falls below the **low runtime**, or `low_battery` is set | the sequence below; it does not stop if the mains returns, so a half-stopped station never runs |
| `unknown` | three failed reads | the power line says so; no shutdown is started on an unknown |

### The shutdown sequence

Each step has a time limit, and a step that passes its limit is logged and the next step runs.

1. **No new key.** `gale-power` writes `/run/gale-power/shutdown`. gale-key reads that file in its
   checks before a key and in its rechecks during one (`tools/gale_key.py:1476-1492` is the loop
   that already cuts a key on a failed recheck). A new key is refused with "the station is
   shutting down". This is a change to gale-key: one more check beside EMCON.
2. **The key on the air ends.** `gale-power` waits for gale-key's status `"keyed": false`,
   for up to the UPS shutdown grace period. If the
   UPS's `runtime_s` is shorter than that wait plus step 3's time, it sends gale-key's unkey
   (`/run/gale-key/unkey.sock`, `tools/gale_key.py:244`) at once instead of waiting.
3. **The services stop in order,** by `systemctl poweroff`. systemd stops units in the reverse of
   their `After=` order, so the order is set in the units, once: the kiosk, then the core (it
   closes the message store and the station log), then gale-rx and the scanner, then gale-key
   (radio unkeyed, PTT line low), then the LQA database and the store mover, then the store
   mount. Each unit gets a `TimeoutStopSec` long enough for its own close.
4. **The radio head.** On Har, gale-rx's stop tells the 857Draws unit to shut down over its
   existing ssh link before Har stops. The Pi has no UPS of its own (see decision 3).
5. **The UPS restarts the host.** Before `poweroff`, `gale-power` calls `arm_restart`, which for
   NUT sets the UPS to cut its output after a delay and restore it when mains returns. Without
   this, a mains failure shorter than the battery leaves the host off with power present.

**Coming back.** The host must power on when its power returns. That is a firmware setting on each
host (inference: Dell OptiPlex "AC Recovery", HP EliteDesk "After Power Loss"; not read on
Gangleri or Har). The engineering bring-up sets it; it is not a software change. After boot, the
services start as they do now.

### What the core needs (a finding for the core's owner)

The core must close the message store and the station log on SIGTERM within its
`TimeoutStopSec`. Whether it does today is not determinable from this repo; the core's owner
confirms it in phoenix_nest_mars. The unit file is `image/mkosi.extra/usr/lib/systemd/system/appliance-core.service`,
which sets no `TimeoutStopSec` (systemd's default, 90 s).

### The power line

The station status gets a `power` block (state, source, charge, minutes left, the reason for a
shutdown). The kiosk shows one line, from the language sheets in both `en` and `ste`:
"POWER: MAINS", "POWER: BATTERY 84 %, 23 MIN", "POWER: SHUTDOWN IN 1:40, NO NEW KEY". No line
when the provider is `none`, except on the HEALTH screen.

### Tests

- **T0:** the state machine against `sim`: each entry rule, the "no new key" refusal in gale-key,
  the early unkey when the runtime is short, and `unknown` never starting a shutdown.
- **T1 harness step `power`:** the stub station with the `sim` provider goes mains, battery,
  shutting down. The step checks that a send prepared during `shutting-down` is refused, that a
  key in progress ends unkeyed, that the units stop in the set order, and that `poweroff` is
  called (replaced by a recorder in T1).
- **Station:** see decision 4.

## Alex's decisions

1. **Which UPS units.** *Recommended: one USB UPS per terminal that NUT's `usbhid-ups` driver
   supports, sized for the terminal, its network switch and its radio head for at least 10
   minutes. A unit is added to `~/msc-handoff/rf-gear-inventory.md` when bought.*
2. **The two thresholds.** *Recommended: shut down after 2 minutes on battery (rides out a
   generator start or a short outage), or at once when the UPS reports under 5 minutes left or
   sets its own low-battery flag.*
3. **What the UPS powers.** The radios run from the station's 13.8 V supply, the only power gear
   recorded today. *Recommended: the terminal host, its network switch and the 857Draws unit's Pi
   on the UPS; the 13.8 V supply and the radios off it. A radio without power cannot key, so a
   mains failure stops a transmission at once.*
4. **How the station test proves it.** A real power-off needs the host's power-on setting and the
   UPS's restart to bring the station back with no one there. *Recommended: the station step runs
   the whole sequence with the `sim` provider and ends in `systemctl reboot` instead of
   `poweroff`, so the station comes back by itself. The true mains pull is run once, per terminal,
   when its UPS is fitted.*
