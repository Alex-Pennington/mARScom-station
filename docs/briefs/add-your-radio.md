# Brief: add a radio to Greybeard ALE

You are working for a member who wants Greybeard ALE to drive their radio. You will write the code
for it, the way the project's own agents wrote it for the radios already supported. Then you will
open a pull request.

## 1. Ask the member

- The radio's make and model.
- The radio's CAT manual, as a file or a link.

## 2. Gather the context

Read these before you write anything:

- `docs/station-controller.md`, the section "Radio drivers". It explains how the station drives a
  radio.
- `tools/radio_drivers.py`. It holds the protocol families: yaesu-5byte, icom-civ, kenwood-ascii,
  yaesu-ascii and icom-pcr.
- Every file in `plans/radios/`. Each one drives one radio. Copy their shape.
- `tests/test_radio_drivers.py` and `tests/radio_sims.py`.

## 3. Write the radio code

- Write `plans/radios/<radio>.json` from the member's CAT manual.
- Pick the family that speaks the radio's CAT language.
- Set `"tested": false` and `"tested_on": null`.
- Under `"sources"`, name the manual and its page for every value. Mark anything you could not
  check as untested.
- If no family fits, add one to `tools/radio_drivers.py`, with tests and a simulator in
  `tests/radio_sims.py`.

## 4. Check it

Run `tests/test_radio_drivers.py`, plus any test file you changed. Fix every failure before you go
on.

## 5. Send it

Open a pull request on `Alex-Pennington/greybeard-ale-public`. Say which radio it is, which family
it uses, and what you could not check.

## What happens next

Intake marks the radio tested once it passes a walk.
