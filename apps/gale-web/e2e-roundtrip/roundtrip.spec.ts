// The round trip on two real stations (T1: one appliance-core --loopback-pair; T2: two benches),
// started outside this file (tools/agent_walk.py t1 starts the pair; t3 runs the T3 test). Each test writes its
// result to $GALE_RT_OUT/<test>.json, which agent_walk folds into last.json and last.txt.
//
//   GALE_A / GALE_B           each station's call: the frame's name, its message ids (AAM491, AAM492)
//   GALE_A_ADDR / GALE_B_ADDR each station's address in the run's service (default: its call)
//   GALE_A_URL / GALE_B_URL   each station's gale-web, served by its own core (4101, 4102)
//   GALE_A_API / GALE_B_API   each station's line API (4110, 4111)
//   GALE_RT_SEND, GALE_RT_RECEIPT   ui or api (api: a loopback pair has no key calls; t1's controller
//                             stand, tests/rt_stand.py, and T3 send and receipt from the screens: ui)
//   GALE_RT_BOOK              1: put each station in the other's book first
//   GALE_RT_BREAK             a step name: fail it on purpose, to see a failure's captures
//   GALE_RT_WAIT_MS           each wait's cap; T3 holds it to CAP_MS, 60 s (ROADMAP 4.1 rule 5)
import { execFileSync } from 'node:child_process';
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { basename, dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium, expect, test, type Browser, type Page } from '@playwright/test';
import { KioskRelay, relayMethods, RelayUI } from './relay';
import { standInRelay } from './standin';
import { arqTrip, bothWays, capWait, composeTo, keepLink, resultText, roundTrip, STEPS, waitOut, wentOut, type RoundTripOptions, type RoundTripResult } from './roundtrip';
import { goTo, lineApi, railEntry, PlaywrightUI, until, yes, type CallLog, type Station, type StationAPI } from './station';
import { lead, pattern, words } from './sheet';

const env = (k: string, d: string) => process.env[k] || d;
const A0 = env('GALE_A', 'AAM491');
const B0 = env('GALE_B', 'AAM492');
const A = { name: A0, addr: env('GALE_A_ADDR', A0), url: env('GALE_A_URL', 'http://127.0.0.1:4101'), api: Number(env('GALE_A_API', '4110')) };
const B = { name: B0, addr: env('GALE_B_ADDR', B0), url: env('GALE_B_URL', 'http://127.0.0.1:4102'), api: Number(env('GALE_B_API', '4111')) };
const OUT = env('GALE_RT_OUT', join(dirname(fileURLToPath(import.meta.url)), '..', 'test-results', 'roundtrip'));
const via = (k: string): 'ui' | 'api' => (env(k, 'api') === 'ui' ? 'ui' : 'api');

function options(name: string, extra: Partial<RoundTripOptions> = {}): RoundTripOptions {
  return {
    dir: join(OUT, name),
    send: via('GALE_RT_SEND'),
    receipt: via('GALE_RT_RECEIPT'),
    book: env('GALE_RT_BOOK', '1') === '1',
    service: env('GALE_RT_SERVICE', 'mars'),
    subject: `ROUND TRIP ${Date.now() % 100000}`,
    waitMs: Number(env('GALE_RT_WAIT_MS', '20000')),
    ...(process.env.GALE_RT_BREAK ? { breakAt: process.env.GALE_RT_BREAK } : {}),
    ...extra,
  };
}

function save(name: string, r: RoundTripResult): void {
  mkdirSync(OUT, { recursive: true });
  writeFileSync(join(OUT, `${name}.json`), JSON.stringify(r, null, 2));
  console.log(resultText(r));
}

// The stand-in relay's socket: Linux's abstract namespace, not a file under OUT. A socket path is
// at most 107 bytes, and OUT under a worktree's test-results/T1/runs/<id>/roundtrip passes that.
const standInSock = (name: string) => `\0gale-rt-${process.pid}-${name}`;

const screen = async (browser: Browser, url: string): Promise<Page> => (await PlaywrightUI.open(browser, url)).page;

test.describe.configure({ mode: 'serial' });

test('T1: the round trip both ways, both stations driven by Playwright', async ({ browser }) => {
  const calls: CallLog[] = [];
  const a: Station = { name: A.name, addr: A.addr, ui: new PlaywrightUI(await screen(browser, A.url)), api: lineApi(A.name, A.api, calls) };
  const b: Station = { name: B.name, addr: B.addr, ui: new PlaywrightUI(await screen(browser, B.url)), api: lineApi(B.name, B.api, calls) };
  const r = await bothWays(a, b, options('playwright'), calls);
  save('playwright', r);
  expect(r.steps.filter((s) => !s.ok)).toEqual([]);
  expect(r.ok).toBe(true);
});

async function grantAle(ui: PlaywrightUI, api: StationAPI, service: string): Promise<void> {
  const page = ui.page;
  await (await railEntry(page, 'SETTINGS')).click();
  await expect(page.getByTestId('screen-id')).toHaveText('SETTINGS');
  await page.keyboard.press('p');
  await expect(page.getByTestId('screen-id')).toHaveText('STEPS');
  const ale = page.getByTestId('steps').locator('[data-id="ale_answer"]');
  // The core's why for a step not granted yet, as its steps reply gives it (read only).
  const row = ((await api.call('steps')).steps as Record<string, { ok?: boolean; why?: string }> | undefined)?.ale_answer;
  expect(row?.ok).not.toBe(true);
  expect(row?.why).toBeTruthy();
  await expect(ale).toContainText(row!.why!);
  await ale.click();
  await page.keyboard.press('Enter');
  const typed = page.getByTestId('confirm-typed');
  await expect(typed).toContainText(pattern('confirm.typed-ask', { expect: 'ALE ANSWER' }));
  await page.keyboard.type('ALE ANSWER');
  await page.keyboard.press('Enter');
  await expect(typed).toHaveAttribute('data-done', 'true');
  // The step's question is the core's (step_prepare), as it words it.
  await yes(ui, "Answer ALE calls to this station's own address");
  await expect(ale).toContainText(words('step.granted-in', { services: service }));
}

test('T1: a kiosk standing grant names its service until EMCON revokes it', async ({ browser }) => {
  const service = process.env.GALE_RT_SERVICE;
  test.skip(!service || via('GALE_RT_SEND') !== 'ui', 'requires the controller stand');
  const ui = await PlaywrightUI.open(browser, A.url);
  const { page } = ui;
  const api = lineApi(A.name, A.api);
  await expect(page.getByTestId('st-core')).toHaveText(words('strip.core-up'));
  await grantAle(ui, api, service!);

  await page.keyboard.press('F9');
  await expect(page.getByTestId('screen-id')).toHaveText('BBS-ROUTES');
  const grants = page.getByTestId('routes-standing');
  await expect(grants).toContainText(words('mode.ale'));
  await expect(grants).toContainText(new RegExp(service!, 'i'));

  expect((await api.call('emcon', { on: 'Y' })).ok).toBe(true);
  try {
    await expect(page.getByTestId('st-emcon')).toContainText(words('strip.emcon-on'));
    await expect(grants).toContainText(words('keying.none'));
  } finally {
    expect((await api.call('emcon', { on: 'N' })).ok).toBe(true);
  }
  await expect(page.getByTestId('st-emcon')).toHaveText(words('strip.emcon-off'));
  await expect(grants).toContainText(words('keying.none'));
});

test('T1: standing routing delivers a message from B through A to C over the simulated air', async ({ browser }) => {
  const service = process.env.GALE_RT_SERVICE ?? '';
  test.skip(!service || via('GALE_RT_SEND') !== 'ui', 'requires the controller stand');
  const a = { ...A, ui: await PlaywrightUI.open(browser, A.url), api: lineApi(A.name, A.api) };
  const b = { ...B, ui: await PlaywrightUI.open(browser, B.url), api: lineApi(B.name, B.api) };
  const addr = env('GALE_C_ADDR', '');
  expect(addr).toBeTruthy();
  expect(new Set([a.addr, b.addr, addr]).size).toBe(3);
  const c = { addr, ui: await PlaywrightUI.open(browser, env('GALE_C_URL', '')), api: lineApi(addr, Number(process.env.GALE_C_API)) };
  for (const [station, peer] of [[a, b], [b, a], [a, c], [c, a]]) {
    expect((await station.api.call('book_put', {
      name: peer.addr, kind: 'station', call: peer.addr, service,
    })).ok).toBe(true);
  }
  const page = a.ui.page;
  const pendingAnswers = async () => {
    const status = await a.api.call('status');
    const keying = status.keying as { answers_written?: number } | undefined;
    return {
      ready: status.ok === true,
      queued: status.acks_waiting,
      sending: status.sending !== '',
      written: keying?.answers_written,
    };
  };
  const waitForAnswers = () => until('machine answers clear the simulated air', async () => {
    const pending = await pendingAnswers();
    return pending.ready && pending.queued === 0 && !pending.sending && pending.written === 0;
  }, capWait(Number(process.env.GALE_RT_WAIT_MS)), pendingAnswers);
  const turnRoutingOn = async () => {
    await expect(page.getByTestId('routes-routing')).toHaveText(words('bbs-value.off'));
    const read = async () => a.ui.evaluate<{ question: string; help: string }>(`({
      question: document.querySelector('[data-testid="confirm"]')?.textContent ?? '',
      help: document.querySelector('[data-testid="help-line"]')?.textContent ?? '',
    })`);
    let requested = false;
    await until('routing grant prepared after machine keying', async () => {
      const { question, help } = await read();
      if (question.includes(words('bbs-acts.ron-question'))) return true;
      if (requested && !help.includes(words('bbs-acts.ron-refused'))) return false;
      // The station controller's refusal while an automatic answer is on the air, as it words it.
      if (requested && !help.includes('busy: keyed')) throw new Error(help);
      // Try again only after the controller explicitly refused a previous
      // prepare because an automatic answer was still on the simulated air.
      await page.getByTestId('action-o').click();
      requested = true;
      return false;
    }, capWait(Number(process.env.GALE_RT_WAIT_MS)), read);
    await yes(a.ui, words('bbs-acts.ron-question'));
  };
  await expect(page.getByTestId('st-core')).toHaveText(words('strip.core-up'));
  await page.keyboard.press('F8');
  await (await railEntry(page, 'BBS-SETUP')).click();
  await expect(page.getByTestId('screen-id')).toHaveText('BBS-SETUP');
  await expect(page.getByTestId('bbs-val-ack')).toHaveText(words('bbs-field.ack.auto'));
  await page.getByTestId('bbs-row-ack').dblclick();
  await page.getByTestId('action-s').click();
  await yes(a.ui, words('bbs-acts.save-question'));
  await expect(page.getByTestId('help-line')).toHaveText(words('bbs-acts.save-done', { practice: '' }));

  await goTo(a.ui, 'BBS-ROUTES');
  await page.getByTestId('action-a').click();
  await page.getByTestId('f-rule-match').fill(a.addr);
  await page.getByTestId('f-rule-route').fill('BENCH');
  await page.getByTestId('f-rule-ale').fill(c.addr);
  await page.getByTestId('f-rule-ale').press('Enter');
  await yes(a.ui, words('bbs-acts.rule-ale'));
  await expect(page.getByTestId('routes-row-0')).toContainText(c.addr);

  await turnRoutingOn();
  await expect(page.getByTestId('routes-routing')).toHaveText(words('bbs-value.on'));
  await expect(page.getByTestId('routes-standing')).toContainText(words('keying.grant', { mode: words('mode.routing'), service }));

  // Grant routing before Machine mode can start the ACKs left by the receipt walk.
  await (await railEntry(page, 'BBS-SETUP')).click();
  await expect(page.getByTestId('screen-id')).toHaveText('BBS-SETUP');
  await expect(page.getByTestId('bbs-val-machine_mode')).toHaveText(words('bbs-value.off'));
  await page.getByTestId('bbs-row-machine_mode').click();
  await page.keyboard.press('Enter');
  await expect(page.getByTestId('bbs-val-machine_mode')).toHaveText(words('bbs-value.on'));
  await page.keyboard.press('s');
  await yes(a.ui, words('bbs-acts.mm-question'));
  const grants = page.getByTestId('bbs-standing');
  await expect(grants).toContainText(words('keying.grant', { mode: words('mode.machine'), service }));
  await goTo(a.ui, 'BBS-ROUTES');

  const wait = 60_000;
  await waitForAnswers();
  const subject = `ROUTING BENCH ${Date.now()}`;
  const { id } = await composeTo(b, a, subject, 'Automatic forwarding check', wait);
  const forwarded = await until('the received message has a forwarding submission', async () => {
    const status = await a.api.call('route_list');
    const rows = status.routed as { msg_id: string; out_id: string; state: string; why: string }[];
    const route = rows.find((row) => row.msg_id === id);
    if (route?.state === 'refused' || route?.state === 'failed') throw new Error(route.why);
    return route?.out_id;
  }, wait);
  expect(forwarded).not.toBe(id);
  await waitOut(a, forwarded, wentOut, 'the unattended forward keys', wait);
  await goTo(c.ui, 'MSG-INBOX');
  const inbox = c.ui.page.getByTestId('inbox').locator(`[data-id="${forwarded}"]`);
  await expect(inbox).toBeVisible({ timeout: wait });
  const received = await c.api.call('get', { id: forwarded });
  expect(received.messages).toMatchObject([{ id: forwarded, direction: 'in', service, to: c.addr }]);
  await inbox.dblclick();
  await expect(c.ui.page.getByTestId('view-pane')).toContainText(subject);
  await (await railEntry(page, 'BBS-SETUP')).click();
  await expect(page.getByTestId('screen-id')).toHaveText('BBS-SETUP');
  await expect(page.getByTestId('bbs-val-ack')).toHaveText(words('bbs-field.ack.off'));
  await page.getByTestId('bbs-row-ack').dblclick();
  await page.getByTestId('action-s').click();
  await yes(a.ui, words('bbs-acts.save-question'));
  await expect(grants).toContainText(words('keying.grant', { mode: words('mode.auto_qsl'), service }));
  await expect(grants).toContainText(words('keying.grant', { mode: words('mode.routing'), service }));

  await goTo(a.ui, 'BBS-ROUTES');
  await expect(page.getByTestId('routes-routing')).toHaveText(words('bbs-value.on'));
  await page.getByTestId('action-o').click();
  await expect(page.getByTestId('routes-routing')).toHaveText(words('bbs-value.off'));

  // The rule matches all traffic to A. Remove it before the QSL and the
  // second routing grant, so later B-to-A sends cannot also go to C.
  const bench = page.getByTestId('routes-row-0');
  await expect(bench).toContainText(c.addr);
  await bench.click();
  await page.keyboard.press('Delete');
  await yes(a.ui, words('bbs-acts.remove-question'));
  await expect(bench).toHaveCount(0);

  const sentBefore = await a.api.call('list', { dir: 'out', limit: '200' });
  const prior = new Set((sentBefore.messages as { id: string }[]).map(({ id }) => id));
  const format = await b.api.call('link_format', { station: a.addr });
  expect(format.ok).toBe(true);
  expect((await b.api.call('link_format', { station: a.addr, format: 'plain' })).ok).toBe(true);
  try {
    await waitForAnswers();
    await composeTo(b, a, `AUTO QSL BENCH ${Date.now()}`, 'Plain traffic receipt check', wait);
    const receipt = await until('plain traffic produces an unattended QSL submission', async () => {
      const out = await a.api.call('list', { dir: 'out', limit: '200' });
      for (const msg of out.messages as { id: string; service: string }[]) {
        if (prior.has(msg.id) || msg.service !== service) continue;
        const detail = await a.api.call('get', { id: msg.id });
        const row = (detail.messages as { body: string }[] | undefined)?.[0];
        if (/\bQSL\b/.test(row?.body ?? '')) return msg.id;
      }
      return undefined;
    }, wait);
    await waitOut(a, receipt, wentOut, 'the unattended QSL keys', wait);
    await goTo(b.ui, 'MSG-INBOX');
    await expect(b.ui.page.getByTestId('inbox').locator(`[data-id="${receipt}"]`))
      .toBeVisible({ timeout: wait });
  } finally {
    expect((await b.api.call('link_format', { station: a.addr, format: String(format.format) })).ok).toBe(true);
  }

  // The receipt is clear of the route rule. Restore routing before the
  // watched link and revoke the four simultaneous grants together.
  await goTo(a.ui, 'BBS-ROUTES');
  await turnRoutingOn();
  await grantAle(a.ui, a.api, service);

  const caller = b.ui.page;
  await (await railEntry(caller, 'BOOK')).click();
  await expect(caller.getByTestId('screen-id')).toHaveText('BOOK');
  await caller.locator('[data-testid^="book-row-"]').filter({ hasText: a.addr }).click();
  await caller.keyboard.press('l');
  await expect(caller.getByTestId('book-ale-pick')).toBeVisible();
  await caller.keyboard.press('Enter');
  await yes(b.ui, lead('book-ale-call.ask'));
  const link = caller.getByTestId('book-ale-link');
  await expect(link).toContainText(a.addr, { timeout: wait });
  await caller.keyboard.press('r');
  await yes(b.ui, lead('book-ale-end.ask'));
  await expect(link).toHaveCount(0, { timeout: wait });

  await goTo(a.ui, 'BBS-ROUTES');
  const remaining = page.getByTestId('routes-standing');
  for (const mode of ['ale', 'machine', 'routing', 'auto_qsl'])
    await expect(remaining).toContainText(words('keying.grant', { mode: words(`mode.${mode}`), service }));
  expect((await a.api.call('emcon', { on: 'Y' })).ok).toBe(true);
  try {
    await expect(remaining).toContainText(words('keying.none'));
  } finally {
    expect((await a.api.call('emcon', { on: 'N' })).ok).toBe(true);
  }
  await expect(remaining).toContainText(words('keying.none'));
  // Revoking the grants leaves routing configured. Restore the bench settings
  // before the live timing case sends a message it must find in MSG-INBOX.
  await expect(page.getByTestId('routes-routing')).toHaveText(words('bbs-value.on'));
  await page.getByTestId('action-o').click();
  await expect(page.getByTestId('routes-routing')).toHaveText(words('bbs-value.off'));
  await (await railEntry(page, 'BBS-SETUP')).click();
  await expect(page.getByTestId('bbs-val-machine_mode')).toHaveText(words('bbs-value.on'));
  await page.getByTestId('bbs-row-machine_mode').click();
  await page.keyboard.press('Enter');
  await expect(page.getByTestId('bbs-val-machine_mode')).toHaveText(words('bbs-value.off'));
});

test("T1: station A through the kiosk relay's calls only (Runtime.evaluate, Input.dispatchKeyEvent)", async ({ browser }) => {
  const calls: CallLog[] = [];
  const pageA = await screen(browser, A.url);
  const sock = standInSock('relay');
  const seen: string[] = [];
  const server = await standInRelay(pageA, sock, seen);
  const relay = await KioskRelay.connect(sock);
  try {
    const a: Station = { name: A.name, addr: A.addr, ui: new RelayUI(await relay.attach(new URL(A.url).origin)), api: lineApi(A.name, A.api, calls) };
    const b: Station = { name: B.name, addr: B.addr, ui: new PlaywrightUI(await screen(browser, B.url)), api: lineApi(B.name, B.api, calls) };
    const r = await roundTrip(a, b, options('relay'), calls);
    save('relay', r);
    expect(r.steps.filter((s) => !s.ok)).toEqual([]);
    // The adapter used nothing the relay refuses, and drove the screen with the two calls the brief names.
    expect([...new Set(seen)].filter((m) => !relayMethods().has(m))).toEqual([]);
    expect(seen).toContain('Runtime.evaluate');
    expect(seen).toContain('Input.dispatchKeyEvent');
  } finally {
    await relay.close();
    await new Promise((r) => server.close(r));
  }
});

test('a failing step captures both stations: text and DOM from Playwright and the relay', async ({ browser }) => {
  const calls: CallLog[] = [];
  const pageA = await screen(browser, A.url);
  const sock = standInSock('relay-fail');
  const server = await standInRelay(pageA, sock, []);
  const relay = await KioskRelay.connect(sock);
  try {
    const a: Station = { name: A.name, addr: A.addr, ui: new RelayUI(await relay.attach(new URL(A.url).origin)), api: lineApi(A.name, A.api, calls) };
    const b: Station = { name: B.name, addr: B.addr, ui: new PlaywrightUI(await screen(browser, B.url)), api: lineApi(B.name, B.api, calls) };
    const breakAt = STEPS[5];
    const r = await roundTrip(a, b, options('made-to-fail', { breakAt }), calls);
    save('made-to-fail', r);
    expect(r.ok).toBe(false);
    const failed = r.steps.find((s) => !s.ok)!;
    expect(failed.name).toBe(breakAt);
    expect(failed.error).toContain('on purpose');
    const files = failed.captures ?? [];
    expect(files.map((f) => basename(f)).sort()).toEqual([
      'A-relay.html', 'A-relay.txt', 'B-playwright.html', 'B-playwright.txt',
    ]);
    for (const f of files) expect(existsSync(f), f).toBe(true);
    expect(r.steps.length).toBe(STEPS.indexOf(breakAt) + 1); // the run stopped at the failure
  } finally {
    await relay.close();
    await new Promise((r) => server.close(r));
  }
});

function senderMark(a: Station, first: string) {
  const second = first === 'gangleri' ? 'har' : 'gangleri';
  return (sender: Station): unknown => {
    try {
      return JSON.parse(execFileSync('python3', ['-I', join(process.env.MARSCOM_LINK ?? '../mARScom-link', 'tools/link_quality.py'), sender === a ? first : second],
        { encoding: 'utf8', timeout: 15000 }));
    } catch {
      return null; // A missing mark cannot excuse a miss.
    }
  };
}

// T3 only, under the on-air rules: both kiosks through their relays (GALE_A_RELAY and GALE_B_RELAY,
// each station's walk socket forwarded here), each station's line API forwarded to GALE_A_API and
// GALE_B_API. Both ways, A to B then B to A, each sent from the screens (Ctrl+Enter, K, each answered
// y), so this keys radios: nothing here starts it, and agent_walk t1 never sets these. Every wait is
// held to 60 s and fails at once on a final state (ROADMAP 4.1 rule 5). Once through: a second pass is
// the same command run again.
test('T3: both kiosks through their relays, sent from the screens', async () => {
  test.skip(!process.env.GALE_A_RELAY || !process.env.GALE_B_RELAY, 'T3 only: GALE_A_RELAY and GALE_B_RELAY are not set');
  const calls: CallLog[] = [];
  const relays = [await KioskRelay.connect(process.env.GALE_A_RELAY!), await KioskRelay.connect(process.env.GALE_B_RELAY!)];
  try {
    const a: Station = { name: A.name, addr: A.addr, ui: new RelayUI(await relays[0].attach(new URL(A.url).origin)), api: lineApi(A.name, A.api, calls) };
    const b: Station = { name: B.name, addr: B.addr, ui: new RelayUI(await relays[1].attach(new URL(B.url).origin)), api: lineApi(B.name, B.api, calls) };
    const mark = senderMark(a, 'gangleri');
    const r = await bothWays(a, b, options('t3', { mark, send: 'ui', receipt: 'ui', book: false, waitMs: capWait(Number(env('GALE_RT_WAIT_MS', '60000'))) }), calls);
    save('t3', r);
    expect(r.steps.filter((s) => !s.ok)).toEqual([]);
  } finally {
    for (const x of relays) await x.close();
  }
});

// The ALE leg's traffic (tools/ale_leg.py; docs/test-procedure.md, 4a): once the caller's link to the called
// station is up, one message on it, the caller (A) to the called station (B), sent from the screens and receipted
// from them, both kiosks through their relays, as T3 keys one way (Alex, 2026-12-01: "once linked, send traffic
// over the link (a short message), then end it ... the traffic keeps Twa reset"). The leg starts this before its
// call, with the env t3_env builds, and writes GALE_RT_LEG_GO once BOOK shows the call linked: "go", or "stop" when
// the call did not link. Nothing touches a relay before then, so the leg's own walks have the kiosks to themselves
// (each relay serves one walk at a time). Without GALE_RT_LEG_GO it is skipped.
const LEG_GO = process.env.GALE_RT_LEG_GO ?? '';
test('ALE leg: the caller sends to the called station on the link, both kiosks through their relays', async () => {
  test.skip(!LEG_GO || !process.env.GALE_A_RELAY || !process.env.GALE_B_RELAY, 'the ALE leg only: GALE_RT_LEG_GO and both relays');
  await until('the leg\'s go (GALE_RT_LEG_GO): the call linked', async () => existsSync(LEG_GO), Number(env('GALE_RT_LEG_GO_MS', '600000')));
  const word = readFileSync(LEG_GO, 'utf8').trim();
  test.skip(word !== 'go', `the leg wrote "${word}": the call did not link, so nothing is sent`);
  const calls: CallLog[] = [];
  const relays = [await KioskRelay.connect(process.env.GALE_A_RELAY!), await KioskRelay.connect(process.env.GALE_B_RELAY!)];
  try {
    const a: Station = { name: A.name, addr: A.addr, ui: new RelayUI(await relays[0].attach(new URL(A.url).origin)), api: lineApi(A.name, A.api, calls) };
    const b: Station = { name: B.name, addr: B.addr, ui: new RelayUI(await relays[1].attach(new URL(B.url).origin)), api: lineApi(B.name, B.api, calls) };
    const first = process.env.GALE_RT_FOLLOW_ON;
    const mark = first ? senderMark(a, first) : undefined;
    const r = await roundTrip(a, b, options('leg-send', { mark, send: 'ui', receipt: 'ui', book: false, waitMs: capWait(Number(env('GALE_RT_WAIT_MS', '60000'))) }), calls);
    save('leg-send', r);
    expect(r.steps.filter((s) => !s.ok)).toEqual([]);
  } finally {
    for (const x of relays) await x.close();
  }
});


// The ALE leg's link past the old bound (tools/ale_leg.py, step 6b; docs/test-procedure.md, 4a). Alex, 2026-12-01:
// "Remove the hard limit that cuts an ALE link at about 110 s. A link should stay up as long as traffic is flowing,
// and end only on Twa idle or an end key, per 141B." Once the caller's link is up (GALE_RT_LEG_KEEP_GO reads "go"), A
// sends B a short message and B receipts it, strictly alternating as an ARQ exchange: A's next goes once B's receipt
// is in at A, or the exchange is known lost, or 25 s after A's message went out (roundtrip.ts keepLink), for
// GALE_RT_LEG_KEEP_S. At once after the last exchange this lets the relays go and writes GALE_RT_LEG_KEEP_DONE, so the
// leg checks the link and waits for both nodes before pressing r; each core is read on until the leg writes
// GALE_RT_LEG_KEEP_END (r pressed), so the result's frames reach r, for the leg's MEASURED gaps. Without
// GALE_RT_LEG_KEEP_GO it is skipped.
const KEEP_GO = process.env.GALE_RT_LEG_KEEP_GO ?? '';
test('ALE leg: traffic keeps the link up past the old bound, both kiosks through their relays', async () => {
  test.skip(!KEEP_GO || !process.env.GALE_A_RELAY || !process.env.GALE_B_RELAY, 'the ALE leg only: GALE_RT_LEG_KEEP_GO and both relays');
  await until('the leg\'s go (GALE_RT_LEG_KEEP_GO): the call linked', async () => existsSync(KEEP_GO), Number(env('GALE_RT_LEG_GO_MS', '600000')));
  const word = readFileSync(KEEP_GO, 'utf8').trim();
  test.skip(word !== 'go', `the leg wrote "${word}": the call did not link, so nothing is sent`);
  const untilMs = Date.now() + 1000 * Number(env('GALE_RT_LEG_KEEP_S', '130'));
  const doneFile = env('GALE_RT_LEG_KEEP_DONE', '');
  const endFile = env('GALE_RT_LEG_KEEP_END', '');
  const calls: CallLog[] = [];
  const relays = [await KioskRelay.connect(process.env.GALE_A_RELAY!), await KioskRelay.connect(process.env.GALE_B_RELAY!)];
  let closed = false;
  const close = async () => {
    if (closed) return;
    closed = true;
    for (const x of relays) await x.close();
  };
  try {
    const a: Station = { name: A.name, addr: A.addr, ui: new RelayUI(await relays[0].attach(new URL(A.url).origin)), api: lineApi(A.name, A.api, calls) };
    const b: Station = { name: B.name, addr: B.addr, ui: new RelayUI(await relays[1].attach(new URL(B.url).origin)), api: lineApi(B.name, B.api, calls) };
    const r = await keepLink(a, b, options('leg-keep', { send: 'ui', receipt: 'ui', book: false, waitMs: capWait(Number(env('GALE_RT_WAIT_MS', '60000'))) }), untilMs, {
      done: async () => {
        await close();
        if (doneFile) writeFileSync(doneFile, 'done\n');
      },
      ended: async () => !endFile || existsSync(endFile),
      endCapMs: Number(env('GALE_RT_LEG_KEEP_END_MS', '180000')),
    }, []);
    save('leg-keep', r);
    expect(r.steps.filter((s) => !s.ok)).toEqual([]);
  } finally {
    await close();
  }
});


// ALE link control on the controller stand (docs/station-controller.md, "ALE link control"). tools/agent_walk.py
// t1 runs this by name, between its own steps on the stations' controllers and cores, and sets GALE_RT_ALE_GO: the
// file it writes once A's link to B is up. Without it (the loopback pair) it is skipped.
// The ALE leg's 6c (tools/ale_leg.py; docs/test-procedure.md, 4a): once the caller's link is up (GALE_RT_LEG_ARQ_GO
// reads "go"), one message from the caller (A) with STANAG 5066 ARQ on the link, at least 3 data frames, and its
// receipt from the called station (B) by ARQ, each read from MSG-VIEW's EVENTS on the screens (roundtrip.ts arqTrip).
// The leg sets the called station's test drop before and clears it after; this test touches no controller. Without
// GALE_RT_LEG_ARQ_GO it is skipped.
const ARQ_GO = process.env.GALE_RT_LEG_ARQ_GO ?? '';
// The relay path drives the kiosks' own chromium, so only the bench launches a local browser, here and not as the
// browser fixture, which Playwright would launch before the body on every path.
test('ALE leg: a message by ARQ on the link', async ({ launchOptions }) => {
  const bench = process.env.GALE_RT_ARQ_BENCH === '1'
    && [A.url, B.url].every((url) => new URL(url).hostname === '127.0.0.1');
  const haveRelays = process.env.GALE_A_RELAY && process.env.GALE_B_RELAY;
  test.skip(!ARQ_GO || (!bench && !haveRelays), 'the ALE leg or local reply-window bench only');
  await until('the leg\'s go (GALE_RT_LEG_ARQ_GO): the call linked', async () => existsSync(ARQ_GO), Number(env('GALE_RT_LEG_GO_MS', '600000')));
  const word = readFileSync(ARQ_GO, 'utf8').trim();
  test.skip(word !== 'go', `the leg wrote "${word}": the call did not link, so nothing is sent`);
  const calls: CallLog[] = [];
  const relays: KioskRelay[] = [];
  let browser: Browser | undefined;
  try {
    if (bench) browser = await chromium.launch(launchOptions);
    else {
      relays.push(await KioskRelay.connect(process.env.GALE_A_RELAY!));
      relays.push(await KioskRelay.connect(process.env.GALE_B_RELAY!));
    }
    const ui = async (url: string, index: number) => bench
      ? new PlaywrightUI(await screen(browser!, url))
      : new RelayUI(await relays[index].attach(new URL(url).origin));
    const a: Station = { name: A.name, addr: A.addr, ui: await ui(A.url, 0), api: lineApi(A.name, A.api, calls) };
    const b: Station = { name: B.name, addr: B.addr, ui: await ui(B.url, 1), api: lineApi(B.name, B.api, calls) };
    const r = await arqTrip(a, b, options('leg-arq', {
      send: 'ui', receipt: 'ui', book: false,
      arqSetupMs: Number(env('GALE_RT_ARQ_SETUP_MS', '0')),
      arqMessageObserveMs: Number(env('GALE_RT_ARQ_MESSAGE_OBSERVE_MS', '0')) || undefined,
      arqReceiptObserveMs: Number(env('GALE_RT_ARQ_RECEIPT_OBSERVE_MS', '0')) || undefined,
      arqAirFactor: Number(env('GALE_RT_ARQ_AIR_FACTOR', '1')),
      arqDataOnly: process.env.GALE_RT_ARQ_DATA_ONLY === '1',
      arqLinkGone: process.env.GALE_RT_ARQ_LINK_GONE === '1',
      sisDelivery: process.env.GALE_RT_SIS_DELIVERY === '1',
      nonArq: process.env.GALE_RT_NON_ARQ === '1',
      remarks: process.env.GALE_RT_NON_ARQ === '1' ? 'LOCAL TRANSMISSION CHECK' : undefined,
      subject: `ARQ ${Date.now() % 100000}`, waitMs: capWait(Number(env('GALE_RT_WAIT_MS', '60000'))),
    }));
    save('leg-arq', { ...r, calls });
    expect(r.steps.filter((s) => !s.ok)).toEqual([]);
  } finally {
    for (const x of relays) await x.close();
    await browser?.close();
  }
});

const ALE_GO = process.env.GALE_RT_ALE_GO ?? '';
test('T1 ALE: A sends to B on the link, B receipts it', async ({ browser }) => {
  test.skip(!ALE_GO, "the controller stand's ALE case only (GALE_RT_ALE_GO)");
  const calls: CallLog[] = [];
  const a: Station = { name: A.name, addr: A.addr, ui: new PlaywrightUI(await screen(browser, A.url)), api: lineApi(A.name, A.api, calls) };
  const b: Station = { name: B.name, addr: B.addr, ui: new PlaywrightUI(await screen(browser, B.url)), api: lineApi(B.name, B.api, calls) };
  // The runner asks A's controller for the link to B, and writes ALE_GO once both report it.
  await until('the link from A to B (the runner writes GALE_RT_ALE_GO)', async () => existsSync(ALE_GO), 120_000);
  const r = await roundTrip(a, b, options('ale-link', { book: false }), calls);
  save('ale-link', r);
  expect(r.steps.filter((x) => !x.ok)).toEqual([]);
  expect(r.ok).toBe(true);
});
