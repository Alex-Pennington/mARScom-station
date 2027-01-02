# Audio setup and levels (issues #122 and #123)

Each station reads its sound cards from the live system, assigns a card to each radio, and reads, sets and holds the
card's capture and playback levels. The kiosk shows them on RADIO and sets them there. Nothing is typed in: a card is
never named by the operator (user input of data is an anti-pattern).

## What is read, and by whom

| Part | Where | What it does |
|---|---|---|
| `tools/alsa_inventory.py` | the station, and the 857Draws unit's Pi (`/usr/local/lib/greybeard-ale/`) | The PCM endpoints from `/proc/asound`, and one card's level controls from `amixer scontents`. It sets one control with `amixer sset` and reads it back. It opens no PCM device. Standard library only, so the Pi runs it as it is |
| `tools/audio_setup.py` | the station controller (gale-rx) | The assignment, the read, the set, and the held levels |
| `tools/radio_head.py` `DrawsUnit.audio_run` | the controller, for a radio head | Runs the same helper on the Pi over the unit's own ssh transport |
| `audio_status`, `audio_set` | the core (`docs/api.md`, "audio_status, audio_set") | Pass the controller's `audio` and `audio_set` requests on |
| RADIO | gale-web (`screens/radio/AudioRows.tsx`, `audio.ts`) | Draws the rows; `a` picks a level, `]` raises it by 5, `[` lowers it by 5 |

Only the station controller touches the sound card's mixer, as it is the one program that holds each radio. The core
and the kiosk ask it.

## The assignment

For each row of the radio table, `audio_status` gives one row:

- **A radio the controller drives by CAT** is on `audio-card` (gale-rx.conf) when that card is present with both a capture
  and a playback endpoint. When it is not, the one USB sound card with both is named instead, with `differs` true and the
  reason. The files are never rewritten. With no such single card the row says so and has no levels.
- **A radio head** (the 857Draws unit) is on the Pi's own card: the one with both endpoints that is not an HDMI output.
  The host sees the receive audio through the ALSA loopback named by `audio-card`, which has no levels of its own. The
  Pi's levels are read and set over the unit's ssh.
- **A radio with no sound card** (the RSP2, driven by ale-scan) is a row with `kind` `none` and the reason.

## The levels

`capture` is the receive level into the modems; `playback` is the transmit drive into the radio. Each is the card's
control for that direction (a name from `PREFER` first: `Mic`, `Capture` for capture; `Speaker`, `PCM`, `Master` for
playback; else the first the card has), its percent, whether it is muted, whether its channels agree, the card's other
controls for the direction, and `held`, the percent the controller keeps.

A set (`audio_set`) comes from the core's unit only (the steps' own peer check), is refused while the radio is keyed, and
answers what the card reads back, never what was asked. The controller writes it to `audio-levels.json` in its private
directory (mode 0600) and sets it again at start, when the card shows another value (a card that lost it at a reboot). A
level that cannot be set at start is logged (`AUDIO-RESTORE-*`) and left; nothing keys or tunes.

Training refuses `audio_set`: the card is the real station's.

## Tests

- `tests/test_audio_setup.py`: the parser, the assignment, the set, the held file and its restore, the refusals, a radio
  head's levels through a fake head.
- core `tests/test_audio_levels.cpp`: the core's two calls against a fake controller.
- gale-web `src/screens/radio/audio.test.tsx`: the rows, the keys, the refusal.
- T1 (`tests/rt_audio.py`, run by `tools/agent_walk.py t1` after the multi-service case): on the controller stand, the
  card read from a fake `/proc/asound` and a fake `amixer`, the refusals, a set, the held file, the card forgetting and the
  controller's restart setting it again, and RADIO's keys (`e2e-roundtrip/audio.spec.ts`).
- T2, and so choice 6 (`tools/agent_walk.py`, check `audio`): on Gangleri and Har, every radio is on a card read from the
  system with both levels read, or is a radio with no sound card and says why. It reads only.
