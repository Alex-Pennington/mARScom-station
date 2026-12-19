// Choice 6's payload mode step (e2e-roundtrip/payload-air.ts; docs/test-procedure.md, "Choice 6: payload modes on the
// air"). tools/payload_modes_leg.py runs the T3 test once per direction; its result goes in $GALE_RT_OUT/payload-air.json.
//   T3 payload modes: A's and B's kiosks through their relays (GALE_A_RELAY, GALE_B_RELAY). It keys radios: nothing here
//                     starts it, and agent_walk t1 never sets the relays or GALE_RT_PAYLOAD_STEP.
//   payload walk logic: the walk against a stand-in kiosk and core, no station and no browser (every T1 runs it). The
//                     stand-in core is a real core's receive path: the live decode reaches it as a DEC- row named by
//                     its bytes' sha256, and its rx_log carries no verdict for it. A station that keys another mode than
//                     the one picked, a decode in another mode, bytes that are not the ones sent, or an earlier decode
//                     of the same bytes fails the walk.
import { createHash } from 'node:crypto';
import { join } from 'node:path';
import { createConnection } from 'node:net';
import { expect, test } from '@playwright/test';
import amateur from '../plans/services/amateur.json' with { type: 'json' };
import { FREQ } from '../src/core/paths';
import { screenDef } from '../src/screens';
import { SCREEN_KEYS } from '../src/screens/msg/keys';
import { sendQuestion } from '../src/screens/msg/text';
import { KioskRelay, RelayUI } from './relay';
import { COMPOSE_READY_EXPR } from './roundtrip';
import {
  ACTIVE_EXPR, body, decodeCheck, decodedId, MARK, optionsExpr, payloadModes, runTag, savePayload, sendInMode, TEMPLATE, valueExpr,
} from './payload-air';
import { lineApi, type Reply, type Station, type StationAPI, type StationUI } from './station';
import { words } from './sheet';

test.use({ screenshot: 'off', video: 'off', trace: 'off' });

const env = (k: string, d = '') => process.env[k] || d;
const OUT = () => env('GALE_RT_OUT', join('test-results', 'roundtrip'));
const STEP = process.env.GALE_RT_PAYLOAD_STEP === '1';
const W = 60_000;

function selectedModes(selection: string, listed: string[]): string[] {
  const modes = selection.split(',');
  const unlisted = modes.find((mode) => !listed.includes(mode));
  if (unlisted !== undefined) throw new Error(`services_list does not offer payload mode ${unlisted || '(empty)'}`);
  return modes;
}

async function controllerStatus(path: string): Promise<{
  heard?: Record<string, unknown>[];
  radios?: Record<string, unknown>[];
  send_channel?: Record<string, string>;
}> {
  const reply = await new Promise<string>((resolve, reject) => {
    const socket = createConnection(path);
    socket.setEncoding('utf8');
    socket.setTimeout(15_000, () => socket.destroy(new Error('controller status timed out')));
    socket.once('error', reject);
    socket.once('connect', () => socket.write('{"cmd":"status"}\n'));
    let response = '';
    socket.on('data', (chunk) => {
      response += chunk;
      const end = response.indexOf('\n');
      if (end >= 0) {
        socket.destroy();
        resolve(response.slice(0, end));
      }
    });
    socket.once('close', () => reject(new Error('controller closed before replying')));
  });
  return JSON.parse(reply);
}

async function heardByDigest(path: string, service: string, sha: string): Promise<Record<string, unknown> | undefined> {
  const status = await controllerStatus(path);
  return status.heard?.find((row) => row.sha256 === sha && row.service === service && Number(row.delivered) > 0);
}

test('T3 payload modes: A keys each payload mode of its table to B, and B decodes each, byte for byte', async () => {
  test.skip(!STEP || !process.env.GALE_A_RELAY || !process.env.GALE_B_RELAY, 'T3 only: GALE_RT_PAYLOAD_STEP and both relays');
  test.setTimeout(30 * 60_000);
  const node = (n: 'A' | 'B') => ({ name: env(`GALE_${n}`, env(`GALE_${n}_ADDR`)), addr: env(`GALE_${n}_ADDR`), url: env(`GALE_${n}_URL`), api: Number(env(`GALE_${n}_API`)) });
  const [A, B] = [node('A'), node('B')];
  const service = env('GALE_RT_SERVICE');
  const relays = [await KioskRelay.connect(process.env.GALE_A_RELAY!), await KioskRelay.connect(process.env.GALE_B_RELAY!)];
  try {
    const a: Station = { name: A.name, addr: A.addr, ui: new RelayUI(await relays[0].attach(new URL(A.url).origin)), api: lineApi(A.name, A.api) };
    const b: Station = { name: B.name, addr: B.addr, ui: new RelayUI(await relays[1].attach(new URL(B.url).origin)), api: lineApi(B.name, B.api) };
    const list = await a.api.call('services_list');
    const listed = (list.services as { service: string; payload_modes?: string[] }[]).find((r) => r.service === service)?.payload_modes ?? [];
    const modes = selectedModes(env('GALE_RT_PAYLOAD_MODES'), listed);
    const ctl = env('GALE_RT_PAYLOAD_RX_CTL');
    const tx = env('GALE_RT_PAYLOAD_TX_CTL');
    const channel = env('GALE_RT_PAYLOAD_CHANNEL');
    if (!ctl || !tx || !channel) throw new Error('payload modes require the LQA choice and both controller sockets');
    // A schedule or a scanner cue can move a radio during a long walk.
    const checkChannel = async () => {
      const pair = await Promise.all([controllerStatus(tx), controllerStatus(ctl)]);
      if (!pair.every((s) => s.send_channel?.[service] === channel &&
        s.radios?.some((r) => r.transmit && r.service === service && r.radioChannel === channel))) {
        throw new Error('both radios must still be on the LQA choice before sending');
      }
    };
    const r = await payloadModes(a, b, modes, W, join(OUT(), 'payload-air'), undefined,
      (sha) => heardByDigest(ctl, service, sha), checkChannel);
    savePayload(OUT(), 'payload-air', r);
    expect(r.steps.filter((s) => !s.ok).map((s) => s.name)).toEqual([]);
  } finally {
    for (const relay of relays) await relay.close();
  }
});

// ---- the walk's logic, against a stand-in kiosk and core ----------------------------------------------------------

const MODES = ['600S', '75S', '75L', '1200S'];
const sid = (expr: string) => /data-testid=\\?"([^"\\]+)\\?"\]"?\)\?\.textContent/.exec(expr)?.[1];

interface Faults {
  keysFirstMode?: boolean; decodesAs?: string; contentWrong?: boolean; heldBefore?: boolean; otherBytesSameId?: boolean;
  noTemplate?: boolean; noReport?: boolean;
  /** COMPOSE's template list arrives only after this many reads of it, as when the core answers compose_templates
   * late (its send just keyed): until then the select holds only the form's current template. */
  templatesAfter?: number;
}

/** Reads of a live decode's row before the controller's report fills its reception, as a real core's row reads
 * "report none" until its status read (api.md, "reception"). */
const REPORT_AFTER_READS = 3;

const hex = (t: string) => createHash('sha256').update(t).digest('hex');

/** A kiosk and core pair as the walk sees them: A's COMPOSE keyed by Tab, Home, ArrowDown and the template key; its y
 * keys the send in the mode the question names, and B's core takes the live decode as a real core does: one DEC- row
 * per decoded sha256, its decode line naming the bytes, and the controller's reception. B's rx_log gives nothing. */
class Pair {
  screen = { A: 'MAIN', B: 'MAIN' } as Record<'A' | 'B', string>;
  active: string | null = null;
  values: Record<string, string> = {};
  options: Record<string, string[]>;
  order = ['f-to_station', 'f-template', 'f-text', 'f-payload-mode'];
  question: string | null = null;
  help = '';
  n = 0;
  sent: { id: string; mode: string; text: string }[] = [];
  /** B's core: its rows by id, and each live row's reception once the controller's report is in. */
  rows = new Map<string, Reply>();
  reports = new Map<string, { reception: Record<string, unknown>; reads: number }>();
  constructor(readonly f: Faults = {}) {
    this.options = { 'f-template': f.noTemplate ? ['GENADMIN_SIMPLE'] : ['GENADMIN_SIMPLE', TEMPLATE], 'f-payload-mode': MODES };
  }
  ui(who: 'A' | 'B'): StationUI {
    const p = this;
    return {
      kind: 'relay',
      async evaluate<T>(expr: string): Promise<T> {
        const v = p.read(who, expr);
        return v as T;
      },
      async key(k: string) { p.key(who, k); },
      async type(t: string) { if (who === 'A' && p.active) p.values[p.active] = (p.values[p.active] ?? '') + t; },
      async capture() { return []; },
    };
  }
  /** Reads of the template list since COMPOSE last opened. */
  templateReads = 0;
  read(who: 'A' | 'B', expr: string): unknown {
    if (expr === ACTIVE_EXPR) return who === 'A' ? this.active : null;
    if (expr === COMPOSE_READY_EXPR) return 'ready';
    if (expr === optionsExpr('f-template') && this.f.templatesAfter !== undefined && ++this.templateReads <= this.f.templatesAfter) {
      return [this.values['f-template'] ?? 'GENADMIN_SIMPLE'];
    }
    for (const id of Object.keys(this.options)) {
      if (expr === optionsExpr(id)) return this.options[id];
    }
    for (const id of this.order) if (expr === valueExpr(id)) return this.values[id] ?? null;
    const id = sid(expr);
    if (id === 'screen-id') return this.screen[who];
    if (id === 'confirm') return who === 'A' ? this.question : null;
    if (id === 'help-line') return who === 'A' ? this.help : '';
    return null;
  }
  /** B's core takes a decode of bytes, heard in mode, as decode_in does. */
  decode(bytes: string, mode: string, named = bytes) {
    const sha = hex(bytes);
    const id = `DEC-${hex(named).slice(0, 12)}`;
    if (this.rows.has(id)) return;   // the same modem decode came again: not stored twice
    this.rows.set(id, {
      ok: true, store_mode: 'real', messages: [{ id, state: 'NEW' }],
      events: [{ seq: 1, ts: 0, text: `UNVERIFIED modem decode: 110A, ${Buffer.byteLength(bytes)} bytes from SIS sis-x.sock SAP 13, sha256 ${sha}; not checked by the core, shown whole` }],
      // The live row's block until the controller's status says (core.cpp decode_in, reception_none).
      reception: { report: 'none', why: "no report yet: the controller's status is read at once and again 2 s later",
        channel: null, radio: null, waveform: '110A (assumed)', mode: null, rate_bps: null },
    });
    if (!this.f.noReport) {
      this.reports.set(id, { reads: 0, reception: { report: 'controller', waveform: '110A', mode, rate_bps: Number(mode.replace(/\D/g, '')) } });
    }
  }
  /** B's get: a live row's reception turns to the controller's report after REPORT_AFTER_READS reads. */
  getRow(id: string): Reply {
    const row = this.rows.get(id);
    if (!row) return { ok: false, error: 'no message with that id', store_mode: 'real' };
    const rep = this.reports.get(id);
    if (rep && ++rep.reads > REPORT_AFTER_READS) row.reception = rep.reception;
    return row;
  }
  key(who: 'A' | 'B', k: string) {
    if (who === 'B') return;
    if (k === screenDef('MSG-COMPOSE').fkey) {
      this.screen.A = 'MSG-COMPOSE';
      this.templateReads = 0;
      this.active = 'f-to_station';
      this.values = { 'f-template': 'GENADMIN_SIMPLE', 'f-payload-mode': MODES[0] };
      return;
    }
    if (k === screenDef('MSG-OUTBOX').fkey) { this.screen.A = 'MSG-OUTBOX'; this.active = null; return; }
    if (this.screen.A !== 'MSG-COMPOSE') return;
    if (k === SCREEN_KEYS['MSG-COMPOSE'].template.key) { this.active = 'f-template'; return; }
    if (k === 'Tab') { this.active = this.order[(this.order.indexOf(this.active ?? '') + 1) % this.order.length]; return; }
    const opts = this.active ? this.options[this.active] : undefined;
    if (opts && k === 'Home') { this.values[this.active!] = opts[0]; return; }
    if (opts && k === 'ArrowDown') { this.values[this.active!] = opts[Math.min(opts.length - 1, opts.indexOf(this.values[this.active!]) + 1)]; return; }
    if (k === SCREEN_KEYS['MSG-COMPOSE'].send.key) {
      const mode = this.f.keysFirstMode ? MODES[0] : this.values['f-payload-mode'];
      this.question = `${sendQuestion()} ${words('compose-ask-payload-mode', { mode })}`;
      return;
    }
    if (k === 'y' && this.question) {
      this.question = null;
      const mode = this.f.keysFirstMode ? MODES[0] : this.values['f-payload-mode'];
      const id = `QQ9AAA-${++this.n}`;
      const text = this.values['f-text'];
      this.sent.push({ id, mode, text });
      this.help = words('compose-note-queued', { id });
      const heard = this.f.contentWrong ? text.replace(/.$/, (c) => (c === 'X' ? 'Y' : 'X')) : text;
      if (this.f.otherBytesSameId) this.decode(heard + ' ', this.f.decodesAs ?? mode, text);
      else this.decode(heard, this.f.decodesAs ?? mode);
    }
  }
  api(who: 'A' | 'B'): StationAPI {
    const p = this;
    return {
      async call(cmd: string, a: Record<string, string> = {}): Promise<Reply> {
        const args = a as unknown as Record<string, unknown>;
        if (cmd === 'get' && who === 'A') return { ok: true, messages: [{ id: args.id, state: 'sent' }] };
        if (cmd === 'get' && who === 'B') return p.getRow(String(args.id));
        if (cmd === 'rx_log' && who === 'B') return { ok: true, available: true, lines: [], cursor: '0', more: false };
        return { ok: false, error: `the stand-in core has no ${cmd}` };
      },
    };
  }
  stations(): [Station, Station] {
    return [{ name: 'QQ9AAA', addr: 'QQ9AAA', ui: this.ui('A'), api: this.api('A') },
      { name: 'QQ9BBB', addr: 'QQ9BBB', ui: this.ui('B'), api: this.api('B') }];
  }
}

test.describe('payload walk logic', () => {
  test.setTimeout(60_000);

  test('every payload mode clears the frequency guard alone and in table order', () => {
    // The core also recognizes KC and MC before a digit (tools/core_channels.py FREQ_SHAPE).
    const unit = /\b\d+\s*(?:MHZ|KHZ|HZ|MC|KC)(?![A-Z])/;
    const tag = runTag(Date.parse('2026-12-12T11:29:57Z'));
    expect(tag).toBe('KC1Y4O');
    // mode-matrix starts a fresh walk at step 1 for each mode and direction.
    amateur.radio.payload_modes.forEach((mode, i) => {
      for (const n of [1, i + 1]) {
        for (const t of [tag, 'MC0ABC', 'HZ1234', '123456']) {
          const sent = body(mode, n, t);
          expect(sent).not.toMatch(unit);
          expect(sent).not.toMatch(FREQ);
        }
      }
    });
  });

  test('every mode keyed as picked and decoded byte for byte by the far core passes, with no rx_log verdict', async () => {
    const p = new Pair();
    const [a, b] = p.stations();
    const r = await payloadModes(a, b, MODES, 2_000, undefined, 'T1TAG');
    expect(r.steps.map((s) => [s.mode, s.ok, s.error])).toEqual(MODES.map((m) => [m, true, undefined]));
    expect(r.ok).toBe(true);
    expect(p.sent.map((s) => s.mode)).toEqual(MODES);
    expect(p.sent.map((s) => s.text)).toEqual(MODES.map((m, i) => body(m, i + 1, 'T1TAG')));
    expect(p.sent.every((s) => s.text.startsWith(MARK))).toBe(true);
    expect(r.ids).toEqual(p.sent.map((s) => s.id));
    expect(r.steps[0].note).toContain(`holds ${decodedId(body('600S', 1, 'T1TAG'))}: all `);
    // Each row was first read while its reception still waited on the controller's report.
    expect([...p.reports.values()].every((x) => x.reads > REPORT_AFTER_READS)).toBe(true);
  });

  test('Harris and digital voice sends require the modem’s shared preamble label', () => {
    const text = 'test payload';
    const sha = createHash('sha256').update(text).digest('hex');
    const reception = { report: 'controller', waveform: '110A', mode: '' };
    const row = { ok: true, reception, events: [{ text: `modem decode: 12 bytes sha256 ${sha}` }] };
    for (const rate of [600, 1200]) {
      reception.mode = `${rate}H`;
      expect(decodeCheck(row, text, `${rate}H`)?.passed).toBe(true);
      expect(decodeCheck(row, text, `${rate}V`)?.passed).toBe(true);
      reception.mode = `${rate}S`;
      expect(decodeCheck(row, text, `${rate}V`)?.passed).toBe(false);
    }
  });

  test('110D uses the controller mode and the core bytes', () => {
    const text = 'test payload';
    const sha = createHash('sha256').update(text).digest('hex');
    const row = { ok: true, events: [{ text: `modem decode: 12 bytes sha256 ${sha}` }] };
    expect(decodeCheck(row, text, 'D7S')).toBeNull();
    expect(decodeCheck(row, text, 'D7S', { waveform: '110D', mode: 'D7S' })?.passed).toBe(true);
    expect(decodeCheck(row, text, 'D7S', { waveform: '110D', mode: 'D8S' })?.passed).toBe(false);
  });

  test('Appendix C uses the controller mode and the core bytes', () => {
    const text = 'test payload';
    const sha = createHash('sha256').update(text).digest('hex');
    const row = { ok: true, events: [{ text: `modem decode: 12 bytes sha256 ${sha}` }] };
    expect(decodeCheck(row, text, 'C3200VL')).toBeNull();
    expect(decodeCheck(row, text, 'C3200VL', { waveform: '110B-AppC', mode: 'C3200VL' })?.passed).toBe(true);
    expect(decodeCheck(row, text, 'C3200VL', { waveform: '110B-AppC', mode: 'C3200L' })?.passed).toBe(false);
  });

  test('Appendix C looks up the keyed payload digest in the receiver controller', async () => {
    const p = new Pair({ noReport: true });
    const [a, b] = p.stations();
    const mode = 'C3200VL';
    p.options['f-payload-mode'] = [...MODES, mode];
    const tag = 'T1TAG';
    const digest = hex(body(mode, 1, tag));
    const got = await sendInMode(a, b, mode, 1, 2_000, 2_000, tag, async (sha) => {
      expect(sha).toBe(digest);
      return { waveform: '110B-AppC', mode };
    });
    expect(got.note).toContain('110B-AppC C3200VL');
  });

  test('the runner selection keys only the requested modes in order', async () => {
    const p = new Pair();
    const [a, b] = p.stations();
    const modes = selectedModes('1200S,75L', MODES);
    expect((await payloadModes(a, b, modes, 2_000)).ok).toBe(true);
    expect(p.sent.map((s) => s.mode)).toEqual(['1200S', '75L']);
    expect(() => selectedModes('600S,4800L', MODES)).toThrow('does not offer payload mode 4800L');
  });

  test('two runs send different bytes, so the decode of an earlier run never stands for this one', async () => {
    const p = new Pair();
    const [a, b] = p.stations();
    expect((await payloadModes(a, b, ['600S'], 2_000, undefined, 'RUN1')).ok).toBe(true);
    expect((await payloadModes(a, b, ['600S'], 2_000, undefined, 'RUN2')).ok).toBe(true);
    expect(new Set(p.sent.map((s) => decodedId(s.text))).size).toBe(2);
  });

  test('a radio leaving the LQA choice after the first mode stops the next confirmation', async () => {
    const p = new Pair();
    const [a, b] = p.stations();
    const r = await payloadModes(a, b, MODES, 2_000, undefined, 'TAG', undefined, async () => {
      if (p.sent.length) throw new Error('channel changed');
    });
    expect(p.sent.map((s) => s.mode)).toEqual([MODES[0]]);
    expect(r.steps[1].error).toBe('channel changed');
  });

  test('a station that keys its first mode whatever is picked: no y, and the walk stops', async () => {
    const p = new Pair({ keysFirstMode: true });
    const [a, b] = p.stations();
    const r = await payloadModes(a, b, MODES, 2_000);
    expect(r.ok).toBe(false);
    expect(r.steps[0].ok).toBe(true);
    expect(r.steps[1].error).toContain('the y question does not name payload mode 75S');
    expect(p.sent.length).toBe(1);
    expect(r.steps.slice(2).every((s) => s.error === 'not run: an earlier mode failed')).toBe(true);
  });

  test('a decode in another mode, bytes not the ones sent, or an earlier decode of the same bytes fails', async () => {
    for (const [f, want] of [
      [{ decodesAs: '75L' }, 'the reception names 110A 75L, not 110A 600S'],
      [{ contentWrong: true }, 'its core holds the 600S decode of the bytes sent'],
      [{ otherBytesSameId: true }, 'its decoded bytes are not the bytes sent (sha256 differs)'],
      [{ heldBefore: true }, 'already holds'],
      [{ noReport: true }, '"report":"none"'],
    ] as [Faults, string][]) {
      const p = new Pair(f);
      if (f.heldBefore) p.decode(body('600S', 1, 'TAG'), '600S');
      const [a, b] = p.stations();
      await expect(sendInMode(a, b, '600S', 1, 2_000, 3_000, 'TAG')).rejects.toThrow(want);
      if (f.heldBefore) expect(p.sent).toEqual([]);
    }
  });

  test('a template list the core fills late is waited for, every mode', async () => {
    const p = new Pair({ templatesAfter: 4 });
    const [a, b] = p.stations();
    const r = await payloadModes(a, b, MODES, 3_000, undefined, 'LATE');
    expect(r.steps.map((s) => [s.mode, s.ok, s.error])).toEqual(MODES.map((m) => [m, true, undefined]));
    expect(p.sent.map((s) => s.mode)).toEqual(MODES);
  });

  test('a COMPOSE that does not offer the plain template sends nothing', async () => {
    const p = new Pair({ noTemplate: true });
    const [a, b] = p.stations();
    const r = await payloadModes(a, b, ['600S'], 2_000);
    expect(r.steps[0].error).toContain(`does not offer ${TEMPLATE}`);
    expect(p.sent).toEqual([]);
  });

  test('a table with no payload mode is a failed step', async () => {
    const [a, b] = new Pair().stations();
    const r = await payloadModes(a, b, [], 2_000);
    expect(r.ok).toBe(false);
    expect(r.steps[0].error).toBe('the table lists no payload mode');
  });
});
