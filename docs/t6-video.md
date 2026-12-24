# The T6 video: one choice 6 run, recorded

`tools/t6_record.sh` records one choice 6 run on Gangleri and Har. `tools/t6_video.py` makes one side-by-side MP4 with
a transcript from that recording. Choice 6 itself is in [test-procedure.md](test-procedure.md), "Choice 6: the run in
order".

## Before you record

Two things keep a run from being recorded from this repository alone:

- **The menu refuses `T6_NO_T0_T1` in a paired release.** The recorder sets `T6_NO_T0_T1=1`. A menu checkout that holds
  `tools/suite_release.py`, as this repository does, exits 2 with no message when that variable is set
  (`scripts/test-menu.sh`). The menu checkout must be one without that file.
- **The kiosk frame hooks are not here.** The recorder loads `apps/gale-web/e2e-roundtrip/frames-tap.mjs` from its own
  checkout, and `tools/agent_walk.py` starts `tools/frames_tap.py`. Neither `frames-tap.mjs` nor `agent_walk.py` is in
  this repository.

## Record a run

Run it on saga:

```
tools/t6_record.sh [--menu-checkout DIR] [RUN_DIR]
```

- `RUN_DIR` defaults to `.t/t6-video/<UTC>` in the recorder's checkout. Git ignores `.t`.
- `--menu-checkout` names the checkout the menu runs from. The default is `main-run` beside `RUN_DIR`. When it is
  absent, the recorder makes it as a detached worktree of `saga/main`, and exits 2 if it cannot. The stations get that
  checkout's code from the menu's own `--fresh` steps, never the recorder's.
- `GALE_FRAMES_MS` sets the pace of the kiosk pictures. The default is 1000 ms.

In order, the recorder:

1. Measures each station's clock against this host's over ssh, and keeps the reading with the smallest round trip of
   five.
2. Starts four taps, each piped to a station over ssh: `tools/rtp_tap.py` (receive audio) and `tools/state_tap.py` (the
   station's own records), on each station. It waits 4 s, so that what the taps read first is before the start.
3. Runs `scripts/test-menu.sh 6` in the menu checkout, and stamps each line of its output with this host's clock.
4. Stops the taps, measures the clocks again, and writes `meta.json`.

It exits with the menu's code.

The taps write no file on a station. `rtp_tap.py` joins the audio stream as one more listener and sends nothing.
`state_tap.py` sends only the read commands `ale_calls`, `list` and `status`. It ends when its ssh session does.

### What RUN_DIR holds

| File | What it is |
|---|---|
| `frames/frames.jsonl` | One line per kiosk picture: the station, the time in epoch ms, the file. A picture that failed is a line with `error` |
| `frames/<station>/<ms>.jpg` | The pictures, named by the time they were taken |
| `audio-<station>.rtp` | Each receive audio packet with its arrival time |
| `state-<station>.jsonl` | ALE call states, message states, keyed and unkeyed, failed reads, and a heartbeat every 10 s |
| `audio-*.err`, `state-*.err` | Each tap's error output |
| `leg.log` | The menu's output, each line stamped, then `exit N` |
| `meta.json` | `start`, `end`, `exit`, `clock_before`, `clock_after`, `menu_head`, `taps_ended_before_the_run_did`, `tap_exit` |

A recording holds real station audio and screens. Do not commit it.

Pictures are taken only while a test walk is attached to a kiosk (`tools/frames_tap.py`). With no walk there are none.

## Make the video

```
python3 -I tools/t6_video.py build RUN OUTDIR [LEG.log]
```

Give `RUN` and `OUTDIR` as absolute paths. With relative ones ffmpeg does not find the pictures, and `build` fails. It
needs ffmpeg with libx264, NumPy and Pillow. `RUN` is only read. `LEG.log` replaces the run's own `leg.log`.

| Command | What it writes |
|---|---|
| `audio RUN OUTDIR` | `audio-<station>.wav`, on the run's clock, with silence where the stream had none |
| `align RUN OUTDIR` | Nothing. It prints how far the two stations' clocks differ, from the run's own data. It needs the WAV files |
| `subs RUN OUTDIR` | `t6-transcript.vtt` and `video.ass`. `OUTDIR` must exist |
| `evidence RUN OUTDIR` | `flip-evidence.png`, Har's pictures before and after the screen filter, when there is a stretch to show. `OUTDIR` must exist |
| `build RUN OUTDIR [LEG.log]` | All of the above but `align`, then `flip-report.json` and `t6-gangleri-har.mp4` |

`stamp` is the recorder's own: it copies stdin to stdout with a time on each line. Any other use prints the help and
exits 2.

`build` keeps its work in `OUTDIR` and uses it again: the WAV files, the picture signatures and a panel whose pictures
did not change. Use a new `OUTDIR` for a new run. An `offsets.json` there replaces the measured clock offsets. No
command writes one.

## What the video shows

- **The panels.** Gangleri is on the left and Har on the right. A picture belongs to the station the recorder tagged it
  with. Its size is only a check, and `build` prints how many pictures are not at the kiosk's display size.
- **The pictures.** A picture is shown when its screen is new or its content changed, not counting the title bar's
  clock, and is held until the next one. Where a walk bounces between two screens, at least four runs in turn, only the
  watched screen is shown: the one whose content changes more, else the one the walk settles on.
- **The sound.** Gangleri's receive audio is the left channel and Har's the right.
- **The stage.** A heading in plain words, from the menu's `==` headers in `leg.log`. Most legs print their whole report
  when they end, so a heading is placed at the last line printed before the leg's own output, which is where the leg
  began.
- **The transcript.** The last eight lines the stations reported: ALE call states with their MIL-STD-188-141B paragraph,
  message states, and each key down with its length. A state a station never reported is not shown.
- **A gap in the pictures.** When a station has no picture for more than 12 s, a line says from the tenth second that
  the test walk is not attached and the picture stays as it was, and another says when it is attached again. The gap is
  inferred from the missing pictures.

Every time is on the recorder's clock: a station's own time less the mean of the offsets measured before and after the
run.

## Tests

```
python3 -I tests/test_t6_video.py      # headings at each leg's true start; the panel is the tagged station
python3 -I tests/test_state_tap.py     # the state tap, and its key lines in the transcript
```

The fixtures in `tests/fixtures/t6_video` hold one run's times and the menu's headers, and no other text.
