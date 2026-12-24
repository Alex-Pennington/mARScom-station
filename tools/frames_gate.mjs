// SPDX-License-Identifier: GPL-3.0-or-later
// Holds a node walk at its start until the frame recorder (tools/frames_record.py) has let go of the kiosk relays the walk
// will use. tools/t6_record.sh loads it with NODE_OPTIONS="--import". The relay serves one client, and a node walk
// does not try again when it is turned away.
//
// The recorder sees this process's GALE_A_RELAY and GALE_B_RELAY and makes GALE_FRAMES_DIR/hold/<station> once no picture is
// under way there. With no relay named, no recorder alive, or no file in WAIT_MS, the walk goes on: it is never failed here.
import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

const WAIT_MS = 15_000;
const dir = process.env.GALE_FRAMES_DIR;
const stations = [process.env.GALE_A_RELAY, process.env.GALE_B_RELAY]
  .map((p) => /([A-Za-z0-9_]+)-kiosk\.sock$/.exec(p ?? '')?.[1]).filter(Boolean);

function recorderLives() {
  try {
    process.kill(Number(readFileSync(join(dir, 'hold', 'pid'), 'utf8')) || -1e9, 0);
    return true;
  } catch { return false; }
}

if (dir && stations.length) {
  const end = Date.now() + WAIT_MS;
  const tick = new Int32Array(new SharedArrayBuffer(4));
  for (const st of stations) {
    while (!existsSync(join(dir, 'hold', st)) && recorderLives()) {
      if (Date.now() > end) {
        process.stderr.write(`frames-gate: the recorder did not let go of ${st} in ${WAIT_MS / 1000} s\n`);
        break;
      }
      Atomics.wait(tick, 0, 0, 20);
    }
  }
}
