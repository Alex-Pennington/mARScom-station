# Plan: fold #93 (a member's radio-side install) into the appliance

Moved from private greybeard-ale branch plan/93-member-radio-install, 2026-12-17; citations are to this repository at a57d42a unless marked.

This is a plan for Alex's review. It builds nothing.

Alex asked for it on 2026-12-17, in the coordinator session `tyr-ale-install-1217-1123`: "dispatch
a fable worker to make a plan on a branch to fold this into the appliance issue 93. we will be
supporting many radios, sdr, etc". In the same session, the same day: "note users will be only able
to access public repos to build the appliance and other modules."

**How to read it.**
- A line in quotes with a date is Alex's ruling, in his words, with spelling corrected.
- A line marked **RECOMMENDATION** is the author's. It is for his review. It is not a decision.
- A line marked *Inference* is the author's reading of the files.
- **NOT DETERMINABLE** means the repo cannot answer.
- Every fact cites `file:line`. The files were read at greybeard-ale-public `a57d42a` and
  mars-suite `424930c1` (origin main). The full list is under Sources.
- `push_to_phase_8.md` is a private work order, not in this repository (`tools/public_export.allow` does not list it). It is cited by
  deed number. Each citation says what the deed says, so no sentence needs the file open.
- The stage 8 audit is held private. This plan cites none of its rows.

## 1. What #93 is

A user with only the public repos can build everything. They can start the message core and the
operator screen. They cannot reach a first transmission (greybeard-ale-public #93; mars-suite
`docs/install-report.md:19-25`).

The radio side has no install a member can follow. That is the keying service (gale-key), the
station controller (gale-rx), the service tables and the receiver. The installers are written
for our two stations, for one radio interface (the SCU-17), or for files on our own hosts
(mars-suite `docs/install-report.md:129-147`).

mars-suite `install/build.sh` stops at a running core and screen. It installs nothing that keys a
radio (mars-suite `install/build.sh:39-40`, `:199`).

## 2. Where it folds into the appliance

*Inference, with the lines it rests on.* #93 is stage 8 work.

- **ROADMAP item 10 (stage 8)** lists what the release carries: the current radios, Alex-Pennington/greybeard-ale#169, the
  spool, Alex-Pennington/greybeard-ale#150, and "the image, first boot, install, and a rollback rehearsal"
  (`ROADMAP.md:46-52`).
- **Deed 9 of `push_to_phase_8.md`** (private work order, not in this repository), "Stage 8 itself (after 'ready')", lists the same work. It names the current radios (Alex-Pennington/greybeard-ale#160), the IC-746PRO (Alex-Pennington/greybeard-ale#169) and
  "only walked radio families offered". Those two are what #93 needs before it can offer a radio.
- **The install in both lists is the image's.** Deed 9 says "install with no internet" and "the
  image, first boot, install and a rollback rehearsal" (deed 9, private work order, not in this repository). The
  roadmap says the same of the factory image (`ROADMAP.md:810-812`). *Inference:* neither list
  names a command-line install from the public repos. #93 would be a new line in stage 8. Decision
  1 in section 6 asks.
- **The tester route** is deed 7.4, "One recorded alpha install on a real tester box"
  (deed 7.4 of `push_to_phase_8.md`, private work order, not in this repository). It is not a self-install. It sets up a tunnel, an account and the
  SDR tools so that we test the station from our side (`README.md:25-32`;
  `deploy/tester-pc/README.md:1-6`, `:69-80`; `deploy/tester-card/README.md:147-150`).
  *Inference:* #93 is a different route and adds nothing to deed 7.4.
- **Receivers** stay for later, with alpha testing (`push_to_phase_8.md`, section "Filed, and not on this
  path", private work order, not in this repository). *Inference:* Alex's words of 2026-12-17, "we will be supporting many radios,
  sdr, etc", give the direction. They do not move receivers into stage 8.
- **The tuner.** Alex, 2026-12-16, on Alex-Pennington/greybeard-ale#111: "Off the phase-8 path" (`push_to_phase_8.md`, deed 4, private work order, not in this repository).

Rulings that set this place:

- Stage 8 is on hold. Alex, 2026-12-11: "stage 8 is on hold until I say the appliance is ready."
  (`ROADMAP.md:117`, private development tree only). *Inference:* #93 is stage 8 work, so its build waits for that word. This plan
  builds nothing, so it does not wait.
- Stage 8 offers "only the current radios (the FT-897D and FT-857 families), with more as testers
  provide them (#160)" (`ROADMAP.md:47`; #160 is Alex-Pennington/greybeard-ale#160). That wording is the roadmap's. So the first radios #93
  must reach are those two. Others follow as testers provide them.
- On Alex-Pennington/greybeard-ale#169, the IC-746PRO, Alex, 2026-12-07: "It will land after the radio is available and the
  preliminary testing and characterization are complete" (`ROADMAP.md:48-49`).
- The stage 8 done-when says the box "offers only the radio families walked on a real radio"
  (`ROADMAP.md:823`). Each family a member box offers "is walked on a real radio", and a family is
  walked on one radio: "the Icom CI-V family first, on an IC-7300" (`ROADMAP.md:886-888`). So the
  unit is the family, not each radio.

**One thing does not fit, and it is Alex's to settle.** The stage 8 done-when is a box built from
the image and a mailed settings USB, "with no terminal step" (`ROADMAP.md:818`). The roadmap says
boxes reach members because Alex ships them or installs over the MARS VPN (`ROADMAP.md:814`). His
words of 2026-12-17 say users build "the appliance and other modules" from the public repos. A
command-line install is not in the done-when. Decision 1 in section 6 asks.

## 3. What exists now for many radios and SDRs

### Have

**The radio table.** Radios are rows of data.
- The row's columns, and their checks: `tools/gale_rx.py:1977-1993`.
- A row may name its own CAT port and PTT port, "of a radio without the SCU-17":
  `tools/gale_rx.py:1990-1992`.
- The design rule: `ROADMAP.md:413` ("Never one radio"); `docs/station-controller.md:77-86`.

**CAT families in code.** Five, in `tools/radio_drivers.py`:
- Yaesu 5-byte: `tools/radio_drivers.py:506`.
- Icom CI-V: `tools/radio_drivers.py:715`.
- Kenwood ASCII: `tools/radio_drivers.py:916`.
- Yaesu ASCII: `tools/radio_drivers.py:921`.
- Icom PCR, set-only and receive-only: `tools/radio_drivers.py:983`.
- The list of families: `tools/radio_drivers.py:1174`.
- Every frame goes through one guarded write. Keying commands are refused in every family:
  `tools/radio_drivers.py:34-40`.

**One data file per radio.** Eight files in the private development tree's `plans/radios/`; this tree has seven, without `pcr2500.json`. Each has a `tested` flag on line 5.

| File | Family | Tested on a real radio |
|---|---|---|
| `plans/radios/ft897d.json:4-6` | Yaesu 5-byte | Yes, on the dummy load |
| `plans/radios/pcr2500.json:4-6` (private development tree only) | Icom PCR | Yes, receive only, on a tester's receiver |
| `plans/radios/ft857d.json:4-5` | Yaesu 5-byte | No |
| `plans/radios/ft817.json:4-5` | Yaesu 5-byte | No |
| `plans/radios/ft991a.json:4-5` | Yaesu ASCII | No |
| `plans/radios/ic7300.json:4-5` | Icom CI-V | No |
| `plans/radios/ic746pro.json:4-5` | Icom CI-V | No |
| `plans/radios/ts590sg.json:4-5` | Kenwood ASCII | No |

**PTT paths.** Two.
- A hardware line, RTS or DTR, on a serial port: `tools/gale_key.py:208-209`. The port is the
  SCU-17's by its fixed name, or a link the radio's row names: `tools/gale_key.py:36-37`, `:622`,
  `:649`.
- The DRAWS hat's hardware line on a Raspberry Pi radio head: `tools/radio_head.py:6-20`;
  `tools/gale_rx.py:1950-1952`.

**Audio.** The controller finds the sound card from the live system. It uses the configured card,
or else the one USB sound card with capture and playback: `tools/audio_setup.py:7-19`.

**Receivers.** ale-scan has two sources in this tree, `rsp2` and `rtlsdr`: `src/ale_scan.cpp:74`, `:2163`. A third source, `cat-audio`, is private development tree only.
- SDRplay RSP2, RSPdx and RSPdx-R2: `src/sdr_model.h:22-28`; built when the SDRplay API is found,
  `CMakeLists.txt:52-60`.
- RTL-SDR, with direct sampling for HF: `src/ale_scan.cpp:83-88`; built when librtlsdr is found,
  `CMakeLists.txt:74-82`. There is a cross-build for a Raspberry Pi: `tools/build_pi_scan.sh:4`.
- A receiver's audio tuned by CAT. It is "a test path": `src/ale_scan.cpp:91-92`;
  `docs/cat-hamlib.md:15-16`. Both citations are private development tree only: this tree has no `cat-audio` source.
- A second receiver driven by CAT is a row: `docs/station-controller.md:2127-2131`.

**An RTL-SDR scanner for a tester's station, without the controller.** `tools/tester_scan.py`
installs and runs ale-scan on a receive-only tester station, from our side, over ssh
(`tools/tester_scan.py:3`, `:10-15`). For an RTL-SDR it runs `ale-scan --source rtlsdr`
(`deploy/tester-scan/run.sh:134`, the runner `tools/tester_scan.py` copies to the station; `tools/tester_scan.py:44` is private development tree only). The tester setup installs the `rtl-sdr` software
(`deploy/tester-card/README.md:147-150`; `deploy/tester-pc/README.md:79-80`). It does not use
gale-rx or the radio table.

**The tuner primitive.** One interface, with a provider behind it: `tools/tuner_primitive.py:3-27`.
Two providers: a simulator (`tools/tuner_primitive.py:161`) and the LDG AT-200PC
(`tools/tuner_primitive.py:282`). A station with no tuner daemon tunes as before:
`docs/station-controller.md:2052-2054`.

**The radio check.** `tools/radio_identify.py` reads the radio the station's files name. It checks
that the radio answers CAT and that its frequency and mode read back (`tools/radio_identify.py:3-4`).
It cannot read the model on every family. A 5-byte Yaesu "has no identity command in its opcode
chart", so "its model is the data file's" (`tools/radio_identify.py:19-21`).

**A walk for a new radio, on the station's own ports.** `tools/radio_walk.py` runs on a tester
station. Its tools are copied into a scratch folder and removed afterwards
(`tools/radio_walk.py:3-5`). The station's CAT port, PTT port and audio device come from its
profile (`tools/radio_walk.py:9-15`). It identifies, sets DIG, keys a tone into the dummy load and
restores (`tools/radio_walk.py:16-25`). The key is the engineering kiosk's, on
the station's own PTT port (`tools/radio_walk.py:19-23`; `tools/eng_gates.py:153`, `:246`, `:275`).

**The build.** mars-suite `install/build.sh` builds the radio programs, gale-tx, the core and the
screen from the public repos (mars-suite `install/build.sh:18-29`).

### Don't have

- **A walked transmit radio outside one family.** Only the FT-897D file is tested for transmit
  (table above). Alex-Pennington/greybeard-ale#160 is open: families other than the FT-897D are untested on a real radio.
- **More than one transmitter per station.** At most one CAT-driven row transmits, because gale-key
  keys one radio: `tools/gale_rx.py:2047-2052`.
- **CAT PTT.** It is retired, and the service refuses to start with it on: `tools/gale_key.py:50-52`.
  VOX is never used: `ROADMAP.md:160`.
- **An installer for keying without an SCU-17.** `scripts/install_gale_key.sh:110`, `:126`.
- **An installer for the controller on any host but one.** `scripts/install_rx_sched.sh:135`.
- **An installer that writes a member's radio table.** The only one copies our own table:
  `scripts/install_rx_root_gangleri.sh:321`. That table is one station's: `plans/radios.json:5-6`,
  `:21`.
- **Install steps for another audio interface.** The root steps handle one sound device by its
  fixed USB identity: `scripts/install_rx_root_gangleri.sh:15`, `:25`, `:111`.
  **NOT DETERMINABLE**: whether any other USB audio interface has carried a burst on a CAT-driven
  station. A run log from such a station would answer it.
- **A scanner launcher for a member.** The launcher and its unit are for one station:
  `scripts/ale_scan_gangleri.sh:4-9`; `scripts/install_scan_unit.sh:4-8`. The tester scanner above
  is run from our side, not by the member.
- **An RTL-SDR row in any shipped radio table.** Both tables name an SDRplay receiver:
  `plans/radios.json:21`, `plans/radios-har.json:21`. The RTL-SDR scanner that exists is the
  tester's, outside the controller (`deploy/tester-scan/run.sh:134`). **NOT DETERMINABLE**: whether an
  RTL-SDR has run as a radio-table row under the controller. A run log from such a station would
  answer it.
- **The SDRplay API in a public install.** It is not shipped. Alex installs it by hand
  (`ROADMAP.md:816`).
- **Any other SDR type.** ale-scan accepts no other source: `src/ale_scan.cpp:2163-2164`;
  `CMakeLists.txt:41-44`.
- **A tuner provider for a radio's own internal tuner.** Alex-Pennington/greybeard-ale#111 is open, and off the phase 8 path
  (deed 4 of `push_to_phase_8.md`, private work order, not in this repository).

## 4. The gaps between a member's station and a first transmission

Each gap names the line that holds it.

1. **Keying needs an SCU-17.** The installer refuses without `--scu17-serial`
   (`scripts/install_gale_key.sh:126`). It refuses without a PTT line that matches a switch inside
   the SCU-17 (`scripts/install_gale_key.sh:110`). Its udev rules name the SCU-17's ports
   (`scripts/install_gale_key.sh:344-345`). gale-key itself can already take the PTT port from the
   radio's row (`tools/gale_key.py:1692-1695`). *Inference:* the gap is in the installer, not in
   the service. Alex-Pennington/mars-suite#36.
2. **The installer still offers CAT PTT.** `scripts/install_gale_key.sh:14` offers `--cat-ptt on`.
   The service refuses to start with it (`tools/gale_key.py:50`; `docs/gale-tx.md:868-869`). The
   service does take a hardware line on any USB serial port the row names by its by-id link
   (`tools/gale_key.py:36-37`, `:622-631`). *Inference:* a member whose interface has an RTS or DTR
   line has a route in the service and none in the installer. A member with no hardware PTT line
   at all has no route, because CAT PTT is retired and VOX is never used (`ROADMAP.md:160`).
3. **The station controller installs for one host.** "the one profile is gangleri"
   (`scripts/install_rx_sched.sh:135`). Its header names "the host that holds the FT-897D"
   (`scripts/install_rx_sched.sh:4`). Its root steps are a script for that host
   (`scripts/install_rx_root_gangleri.sh:3-5`). Alex-Pennington/mars-suite#36.
4. **The radio table installed is ours.** `scripts/install_rx_root_gangleri.sh:321` copies
   `plans/radios.json`. No step writes a row for a member's radio, ports and receiver.
5. **The service tables have one installer, and it is that same script.**
   `scripts/install_rx_root_gangleri.sh:33`. `docs/services.md:263-265` says the installer writes
   them. mars-suite `install/build.sh:131-133` copies the amateur table by hand as a stand-in.
   Alex-Pennington/mars-suite#34. This gap is not about the radio table.
6. **gale-tx has no member install step.** The public script says it is for our dev host
   (`scripts/install_dev_modem.sh:4`). It says a station gets gale-tx from its own installers
   (`scripts/install_dev_modem.sh:14-15`). The controller's installer is one of those: it installs
   gale-tx beside gale-rx (`scripts/install_rx_sched.sh:29`). mars-suite `install/build.sh:147`
   uses the dev script as a stand-in. Alex-Pennington/mars-suite#33. *Inference:* this gap closes with gap 3. It
   is not about the radio table.
7. **The audio steps name one device.** `scripts/install_rx_root_gangleri.sh:111`. A radio's
   built-in USB audio, or another interface, has no install step.
8. **The receiver.** ale-scan builds with no receiver unless librtlsdr or the SDRplay API is
   installed (`CMakeLists.txt:67`, `:74-82`). The SDRplay API cannot come from us
   (`ROADMAP.md:816`). The scanner's launcher is for one station (`scripts/ale_scan_gangleri.sh:4`).
9. **The station scripts are for our machines.** `scripts/station_setup.sh:74-78` holds one
   machine's disk, model and hostname. `scripts/become_gangleri.sh:18-22` refuses any other.
   `scripts/install_core.sh:4` runs from one of our hosts over ssh. `scripts/deploy_station.sh:20`
   takes one of two station names.
10. **The first key needs an agent.** The first on-air step is "attested by an agent"
    (`docs/gale-tx.md:902-903`). Alex ruled that on 2026-11-29 (`docs/gale-tx.md:644-648`). The
    answer `DUMMY LOAD` is given on Alex's word that the radio is on the dummy load
    (`docs/gale-tx.md:679-683`). *Inference:* a member installing alone has neither.
11. **The bench and PTT steps are in the engineering kiosk.** Alex, 2026-12-04: the onboarding and
    characterization steps "stay out of the operator appliance. They become a separate tool called
    the engineering kiosk" (`docs/gale-tx.md:651-656`). No member install step delivers that tool.
12. **Untested data files.** Six of eight radio files are untested (section 3; all six are in this tree). The release may
    offer only walked families (`ROADMAP.md:823`). Alex-Pennington/greybeard-ale#160 and Alex-Pennington/greybeard-ale#169 are open.

## 5. Recommendations for Alex's review

Rulings these are built on. They are quoted, not extended.

- D16, 2026-11-27. Radio drivers are protocol families in the station controller's own code, and
  one data file per radio. radio.dll is not the core (`ROADMAP.md:382-387`, `:562`). Alex: "that
  seems like a good plan" (`ROADMAP.md:158`).
- Alex, on more than one radio: "one station controller over a table of radios" is the roadmap's
  summary of his ruling (`ROADMAP.md:154`). "A radio is a row in the radio table"
  (`ROADMAP.md:413`).
- Alex, on designs: "no, I make the final design decision; present it to me for review". This was
  relayed by the coordinator from the 2026-11-27 session's memory. It is not in the repo's files.
  It is why each new design below goes to him as one decision.
- Alex, 2026-12-03, on tuners: "The tuner should be a primitive", because other tuners will come
  (`docs/ldg-tuner.md:67`).
- Alex, 2026-12-17, session `tyr-ale-install-1217-1123`: "note users will be only able to access
  public repos to build the appliance and other modules." The same session: "we will be supporting
  many radios, sdr, etc".
- Alex, 2026-12-07: develop on private greybeard-ale only, and snapshot to public
  (`ROADMAP.md:21-22`).
- PTT is a hardware line. Never VOX (`ROADMAP.md:160`).

**RECOMMENDATION 1. One public installer for the station controller and the keying service.**
Write one installer that sets up gale-rx and gale-key on a member's station. It takes the member's
radio as a data file name from `plans/radios/`. It writes one radio-table row with that file and
the row's own CAT and PTT ports. The schema already has those columns
(`tools/gale_rx.py:1990-1992`), and the walk already uses a station's own ports
(`tools/radio_walk.py:9-15`). This closes gaps 1, 3 and 4. *Inference:* it closes gap 6 too,
because the controller's installer carries gale-tx (`scripts/install_rx_sched.sh:29`). It is D16
carried into the installer: adding a radio stays "a file and a row".
- Decision 2 in section 6.

**RECOMMENDATION 2. Our two stations and the SCU-17 move onto that installer.**
The SCU-17 and our two hosts become ordinary rows of the installer of recommendation 1. The
scripts written for one host or one interface (gaps 1, 3 and 9) are retired after it is proven on
both stations. This is separate from recommendation 1: the public installer can exist beside the
old scripts.
- Decision 3 in section 6.

**RECOMMENDATION 3. The installer writes the public amateur service table.**
This closes gap 5. It asks nothing new. The docs already say the installer writes the tables and
copies a public table such as amateur from the repo (`docs/services.md:263-265`). The roadmap says
a box with no settings USB starts "on the public amateur table" (`ROADMAP.md:811`).
- No decision.

**RECOMMENDATION 4. The installer reads the station; the member picks only the radio model.**
The installer finds the serial ports, the sound card and the SDR from the live system, as
`tools/audio_setup.py:7-19` already does for sound cards. It then checks that the radio answers at
its data file's settings, as `tools/radio_identify.py:3-4` does. The model cannot be read on every
family: a 5-byte Yaesu has no identity command (`tools/radio_identify.py:19-21`). So the member
picks the model from the list of data files. It closes gap 7.
- Decision 4 in section 6.

**RECOMMENDATION 5. Offer a radio for transmit only when its family is walked.**
The rule is the roadmap's, and it is by family (`ROADMAP.md:823`, `:886-888`). The installer
follows it: it writes a transmitting row only for a radio whose family has been walked on a real
radio. A receive-only row may use an unwalked file. This keeps gap 12 from reaching a member.
- *Inference:* the data files carry a flag per radio, not per family (section 3). A family counts
  as walked when one of its files is tested for transmit. Today that is the Yaesu 5-byte family
  only (`plans/radios/ft897d.json:4-6`).
- No decision. The roadmap answers family or radio.

**RECOMMENDATION 6. A new SDR type is one new ale-scan source.**
A receiver is already a row. That is the roadmap's rule and the controller's design
(`ROADMAP.md:413`; `docs/station-controller.md:2127-2131`; `tools/gale_rx.py:1984`, `:1988-1989`).
The new part is this: each SDR type is one source behind ale-scan's `--source`
(`src/ale_scan.cpp:74`), and nothing else changes. It is the D16 pattern applied to receivers, so
it is a design for Alex to review.
- *Inference:* for #93 in stage 8, the installer writes a receiver row only for the receiver type
  the shipped tables use, the SDRplay (`plans/radios.json:21`, `plans/radios-har.json:21`). Its
  API stays a hand install (`ROADMAP.md:816`). That closes gap 8 for that receiver only.
- An RTL-SDR row, and every other receiver type, stays for later (`push_to_phase_8.md`, section "Filed, and not on this path", private work order, not in this repository).
  The parts for an RTL-SDR exist: the ale-scan source, the apt package (mars-suite
  `install/packages.txt:19`) and the tester scanner (`deploy/tester-scan/run.sh:134`). This plan does
  not ask to move them.
- Not checked for this plan: whether the controller runs a station whose table has no receiver
  row. A test with such a table would answer it.
- Decision 5 in section 6.

**RECOMMENDATION 7. No tuner work in #93.**
A member's tuner is a provider behind the tuner primitive. #93 adds none. The installer writes no
tuner setting unless a provider exists for that tuner. A station with no tuner daemon installs and
tunes as before (`docs/station-controller.md:2052-2054`). A radio's own internal tuner is Alex-Pennington/greybeard-ale#111.
Alex, 2026-12-16, on Alex-Pennington/greybeard-ale#111: "Off the phase-8 path" (deed 4 of `push_to_phase_8.md`, private work order, not in this repository).
- No decision. *Inference:* that ruling covers it.

**RECOMMENDATION 8. The first transmission stays on the screens, attested by an agent.**
The install ends at "ready for the steps". It never keys and writes no marker, as the keying
installer already promises (`docs/gale-tx.md:881-882`, `:904-905`). The member's route to a first
key is the same steps as ours: dummy load, bench, PTT line, first on air
(`docs/gale-tx.md:886-905`).
- Who attests is ruled. Alex, 2026-11-29, chose "An agent, by walk" over "You, at the kiosk"
  (`docs/gale-tx.md:644-648`). Those are option labels. This plan applies the ruling as written.
- The engineering kiosk is ruled. Its steps "stay out of the operator appliance"
  (`docs/gale-tx.md:651-656`). *Inference:* a member's install does not include it. The agent's
  walk brings its own tools and removes them, as it does on a tester station
  (`tools/radio_walk.py:3-5`).
- What is not ruled is how the agent reaches a station a member installed alone. The route that
  exists is the tester route (`README.md:25-32`; `deploy/tester-pc/README.md:1-6`).
- Decision 6 in section 6.

**RECOMMENDATION 9. mars-suite `install/build.sh` carries it as one more step.**
- The installer of recommendation 1 is developed in private greybeard-ale and reaches
  greybeard-ale-public by snapshot (`ROADMAP.md:21-22`).
- `build.sh` gains one step after the core is running. It runs that installer from the pinned
  greybeard-ale-public checkout.
- Its header names steps 3, 4 and 8 as stand-ins that go when the owning repo has the step
  (mars-suite `install/build.sh:35-37`). Step 3 (the amateur table) folds into the new step.
- *Inference:* step 6 (gale-tx) folds in as well. The header does not list it as a stand-in. But
  the script it runs is for our dev host (`scripts/install_dev_modem.sh:4`, `:14-15`), and the
  controller's installer carries gale-tx (`scripts/install_rx_sched.sh:29`).
- The pin moves only with a new bare-box run (mars-suite `install/pins:2-3`). A bare box has no
  radio, so that run proves the install up to "ready for the steps". The keyed proof is a radio
  walk on a real station.
- `build.sh` still ends before any key. Its last line changes from "cannot transmit yet"
  (mars-suite `install/build.sh:199`) to naming the first step on the screen.
- Decision 7 in section 6.

## 6. Decisions for Alex

### Already answered, so not asked

- **Does #93 wait for "ready"?** Yes, if it is stage 8 work. "stage 8 is on hold until I say the
  appliance is ready." (Alex, 2026-12-11, `ROADMAP.md:117`, private development tree only).
- **Which radios first?** The current radios, the FT-897D and FT-857 families, with more as
  testers provide them (`ROADMAP.md:47`).
- **Family or each radio?** Family (`ROADMAP.md:823`, `:886-888`).
- **Who attests the first-key steps?** An agent, by walk (Alex, 2026-11-29,
  `docs/gale-tx.md:644-648`).
- **Does the member's box carry the engineering kiosk?** No. Its steps "stay out of the operator
  appliance" (Alex, 2026-12-04, `docs/gale-tx.md:651-656`). Applying that to a member's box is
  an *inference*.
- **Is an RTL-SDR, or any new receiver, stage 8 work?** No. Receivers stay for later
  (`push_to_phase_8.md`, section "Filed, and not on this path", private work order, not in this repository).
- **Tuner control in #93?** No. Alex-Pennington/greybeard-ale#111 is off the phase 8 path (Alex, 2026-12-16,
  deed 4 of `push_to_phase_8.md`, private work order, not in this repository). Applying that to #93 is an *inference*.

### Alex's rulings, 2026-12-17

Given in the question dialog of `tyr-ale-install-1217-1123`. An option label is the coordinator's
text, chosen by him; a quote is his own words, spelling corrected.

1. **A command-line install joins stage 8.** He chose "Yes, add it beside the image": stage 8 gains
   the command-line install from the public repos, beside the image and the mailed USB.
2. **The public installer is approved** (recommendation 1). He chose "Approve it".
3. **Our two stations and the SCU-17: deferred** (recommendation 2). His words: "when the lead ale
   agent working towards t6 green has it green we will move all work to the public repo and
   address this question at that time".
4. **The radio model** (recommendation 4). He answered "1 and 2", the two options being "Yes,
   member picks" and "No member input". *Coordinator's reading, for him to correct:* the installer
   finds the model when the radio reports it, and the member picks from the list when it cannot.
5. **One SDR and one transceiver for now.** His words: "some stations will have multiple sdr, scr,
   and radios for now we only support one sdr and one trx, in the future we will support multiples
   by implementing those STANAG standards". Filed as Alex-Pennington/mars-suite#41.
6. **Many SDRs: the design is approved** (recommendation 6). He chose "Approve it".

7. **The walk is keyboard steps** (recommendation 8). Asked whether a self-installing member joins
   the tester route so an agent can attest, his words: "the reason the agent walk is so important
   is that, all the walks are things a person can do at a keyboard. Understand?" *Coordinator's
   reading:* the agent's walk proves each step is a keyboard action, so a member who installs
   alone makes the same dummy-load, PTT and first on-air steps at his own keyboard; he does not
   need the tester route for them. For the installer's design review: the first on-air step now
   records `attested = agent` (`docs/gale-tx.md:483`, `:485`), and a member's own walk needs its place there.
8. **`build.sh` takes the radio side as an option** (recommendation 9). His words: "use --radio as
   an option, record it in the plan then an agent, setup gui or user can call it". A plain
   `build.sh` stops at the core and the screen; `--radio` runs the radio-side installer. An agent,
   a setup GUI or the user can call it.

### Open, one decision each

None. Every decision this plan asked has a ruling above.

## Sources

- greybeard-ale-public, main `a57d42a`: `ROADMAP.md`, `README.md`, `tools/public_export.allow`, `docs/station-controller.md`, `docs/gale-tx.md`,
  `docs/services.md`, `docs/ldg-tuner.md`, `docs/cat-hamlib.md`, `deploy/tester-pc/README.md`,
  `deploy/tester-card/README.md`, `plans/radios/`, `plans/radios.json`, `plans/radios-har.json`,
  `CMakeLists.txt`, `src/ale_scan.cpp`, `src/sdr_model.h`, `tools/radio_drivers.py`,
  `tools/gale_rx.py`, `tools/gale_key.py`, `tools/radio_head.py`, `tools/audio_setup.py`,
  `tools/tuner_primitive.py`, `tools/radio_walk.py`, `tools/radio_identify.py`,
  `tools/eng_gates.py`, `tools/tester_scan.py`, `tools/build_pi_scan.sh`, and the scripts
  `install_gale_key.sh`, `install_rx_sched.sh`, `install_rx_root_gangleri.sh`, `station_setup.sh`,
  `become_gangleri.sh`, `install_core.sh`, `deploy_station.sh`, `install_dev_modem.sh`,
  `ale_scan_gangleri.sh`, `install_scan_unit.sh`; also `deploy/tester-scan/run.sh`.
- Private, not in this repository: the work order `push_to_phase_8.md`, and the private ROADMAP.md
  line 117 cited above.
- mars-suite, origin main `424930c1`: `docs/install-report.md`, `install/build.sh`,
  `install/README.md`, `install/packages.txt`, `install/pins`. Author: Alex Pennington,
  https://github.com/Alex-Pennington/mars-suite.
- Issues, read 2026-12-17: greybeard-ale-public #93; Alex-Pennington/mars-suite#29 to #38 and #41; and, in the private
  repository greybeard-ale, Alex-Pennington/greybeard-ale#111, #150, #160 and #169 (titles and state only).
- Alex's words of 2026-12-17 are from the coordinator session `tyr-ale-install-1217-1123`, as that
  coordinator gave them in this plan's brief.
