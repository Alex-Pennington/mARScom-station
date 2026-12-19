// gale-term parity against a real appliance-core 0fb6c5b (a --loopback-pair AAM491,AAM492 in
// scratch, an empty --gale-dir, no --link-socket): the app loaded from the core's own web port.
//  - The state word and the start screen from the core's radio side (no scanner: Idle and why).
//  - HELP, DETAILS and SETTINGS only read; SETTINGS says which lines the core does not serve.
//  - FORMS lists the core's own forms; CARD_SEND to the peer asks with the traffic gate on the
//    pair's loopback route and queues the card after a trusted y, checked on the line API.
//  - KEYS: the peer's card checked by its real fingerprint after a y; a keymaster acceptance with
//    a wrong fingerprint is refused by the core and changes nothing.
//  - Compose: the core's templates in the picker; Priority goes in compose_check.
//  - CAPTURES: the core serves no recording's sound: "not served by this core", and no
//    capture_audio is ever sent.
// Nothing here reaches a radio: the pair is wired back to back.
import { expect, test, type Page } from '@playwright/test';
import { API, ME, PEER, PEER_API, line, open, yes } from './core';

test.skip(process.env.GALE_REAL_MODE === 'fresh', 'runs against a loopback pair, not a fresh core');

const help = (page: Page) => page.getByTestId('help-line');
const id = (page: Page) => page.getByTestId('screen-id');
const noDial = async (page: Page) => expect(await page.locator('body').innerText()).not.toMatch(/\b\d{3,5}\.\d{1,3}\b|[kM]Hz/i);

/** Every frame the page sends the core, in order, through a pass-through proxy. Register before goto. */
async function watchFrames(page: Page): Promise<Record<string, unknown>[]> {
  const sent: Record<string, unknown>[] = [];
  await page.routeWebSocket(/\/ws$/, (ws) => {
    const s = ws.connectToServer();
    ws.onMessage((m) => {
      try {
        sent.push(JSON.parse(typeof m === 'string' ? m : m.toString()) as Record<string, unknown>);
      } catch {
        // not JSON: passed on unread
      }
      s.send(m);
    });
    s.onMessage((m) => ws.send(m));
  });
  return sent;
}

test.beforeAll(async () => {
  await line(API, { cmd: 'training', on: 'N' });
  await line(API, { cmd: 'emcon', on: 'N' });
});

test('the state word, the start screen and the strip on the real core: no scanner, so Idle and why', async ({ page }) => {
  const sc = await line(API, { cmd: 'scanner_status' });
  expect(sc.view).toBe('no scanner');
  const sent = await watchFrames(page);
  await open(page);
  await expect(page.getByTestId('state-word')).toHaveAttribute('data-state', /^(Idle|No radio)$/);
  await expect(page.getByTestId('main-incoming')).toContainText(/Idle - the scanner is not running|No radio - /);
  await expect(page.getByTestId('sig-ch')).toHaveText('CH -');
  await expect(page.getByTestId('main-log')).toContainText('core log ');
  await expect(page.getByTestId('st-clock')).toBeVisible();
  await noDial(page);
  // Reads only: nothing the start screen and frame sent carried a store.
  expect(sent.filter((f) => f.expect_store !== undefined)).toEqual([]);
  await expect.poll(() => [...new Set(sent.map((f) => String(f.cmd)))]).toEqual(expect.arrayContaining(['scanner_status', 'station_health', 'word_feed', 'heard_stations', 'log']));
  expect(sent.filter((f) => f.expect_store !== undefined)).toEqual([]);
});

test('HELP, DETAILS and SETTINGS on the real core: they only read; SETTINGS names what the core does not serve', async ({ page }) => {
  const sent = await watchFrames(page);
  await open(page);
  await page.keyboard.press('Shift+F1');
  await expect(id(page)).toHaveText('HELP');
  await page.keyboard.press('Escape');
  await page.keyboard.press('n');
  await expect(id(page)).toHaveText('DETAILS');
  await expect(page.getByTestId('details-clock')).toContainText(/NOT SET|set by/);
  await page.keyboard.press('q');
  await page.keyboard.press('F8');
  await page.keyboard.press('x');
  await expect(id(page)).toHaveText('SETTINGS');
  await expect(page.getByTestId('set-station')).toContainText(ME);
  await expect(page.getByTestId('set-audio')).toHaveCount(0);
  await expect(page.getByTestId('set-words')).toBeVisible();
  for (const s of ['DETAILS', 'SETTINGS', 'HELP', 'FORMS', 'NO-DATA']) expect((await line(API, { cmd: 'guide_help', screen: s })).found, s).toBe(true);
  await noDial(page);
  expect(sent.filter((f) => f.expect_store !== undefined)).toEqual([]);
});

test('FORMS on the real core: the core\'s forms; CARD_SEND to the peer asks with the traffic gate and queues after a y', async ({ page }) => {
  const list = await line(API, { cmd: 'form_list' });
  expect(list.ok, String(list.error)).toBe(true);
  const before = await line(API, { cmd: 'queue', limit: '200' });
  const sent = await watchFrames(page);
  await open(page);
  await page.keyboard.press('F8');
  await page.keyboard.press('f');
  await expect(id(page)).toHaveText('FORMS');
  await expect(page.getByTestId('forms-list')).toContainText('CARD_SEND');
  await page.getByTestId('forms-list').getByText('CARD_SEND', { exact: true }).dblclick();
  await expect(id(page)).toHaveText('FORM-EDIT');
  await expect(page.getByTestId('form-gate')).toHaveAttribute('data-gate', 'traffic');
  await page.getByTestId('ff-to').fill(PEER.toLowerCase());
  await expect(page.getByTestId('ff-to')).toHaveValue(PEER);
  await page.getByTestId('ff-to').blur();
  await expect(page.getByTestId('form-ready')).toHaveText("The core's check: ready.");
  await page.keyboard.press('Control+Enter');
  await yes(page, /card_send queues traffic for the air.*Loopback practice/s);
  await expect(help(page)).toContainText('CARD_SEND: card_send done');
  const after = await line(API, { cmd: 'queue', limit: '200' });
  const ids = (r: Record<string, unknown>) => ((r.queue ?? r.messages ?? []) as { id: string }[]).map((m) => m.id);
  expect(ids(after).length + Number(after.sent ?? 0)).toBeGreaterThanOrEqual(ids(before).length);
  const subs = sent.filter((f) => f.cmd === 'form_submit');
  expect(subs).toHaveLength(1);
  expect(subs[0]).toMatchObject({ form: 'CARD_SEND', to: PEER, expect_store: 'real' });
  // The core's own page for the form.
  await page.keyboard.press('F1');
  await expect(page.getByTestId('guide-page')).toHaveAttribute('data-page', 'FORM-CARD_SEND');
});

test('KEYS on the real core: the peer\'s card checked by its fingerprint after a y; a wrong fingerprint accepts nothing', async ({ page }) => {
  // The peer's card, held here (as w2.spec gives the pair each other's cards).
  const card = await line(PEER_API, { cmd: 'station_card' });
  const imp = await line(API, { cmd: 'card_import', text: String(card.card), source: 'test' });
  expect(imp.ok || /same|held/.test(String(imp.error)), String(imp.error)).toBe(true);
  await open(page);
  await page.keyboard.press('F8');
  await page.keyboard.press('j');
  await expect(id(page)).toHaveText('KEYS');
  const row = page.getByTestId('keys-list').locator('tr', { hasText: PEER }).filter({ hasText: 'card' }).first();
  await row.click();
  await page.keyboard.press('c');
  await page.getByTestId('f-fingerprint').fill(String(card.fingerprint));
  await page.keyboard.press('Control+Enter');
  await yes(page, `Mark ${PEER}'s card checked?`);
  await expect(help(page)).toContainText(`${PEER}'s card is checked`);
  const cards = await line(API, { cmd: 'cards_list' });
  expect((cards.cards as { station: string; checked: boolean }[]).find((c) => c.station === PEER)?.checked).toBe(true);
  // A wrong fingerprint: the core refuses, in its words, and no keymaster is named.
  await row.click();
  await page.keyboard.press('a');
  await page.getByTestId('f-fingerprint').fill('AAAA BBBB CCCC DDDD');
  await page.keyboard.press('Control+Enter');
  await yes(page, `Accept ${PEER} as your keymaster?`);
  await expect(help(page)).toContainText('not accepted: ');
  const km = await line(API, { cmd: 'keymaster_list' });
  expect(((km.accepted ?? []) as { station: string }[]).some((k) => k.station === PEER)).toBe(false);
});

test('Compose on the real core: the core\'s templates in the picker; Priority goes in compose_check', async ({ page }) => {
  const sent = await watchFrames(page);
  await open(page);
  await page.keyboard.press('F2');
  await expect(page.getByTestId('shown-prec')).toBeVisible();
  const tpl = await line(API, { cmd: 'compose_templates' });
  await expect(page.getByTestId('f-template').locator('option')).toHaveCount((tpl.templates as unknown[]).length);
  await page.keyboard.type(PEER);
  await page.getByTestId('f-prec').selectOption('P');
  await expect(page.getByTestId('shown-prec')).toContainText('Priority (PRECEDENCE P)');
  await expect.poll(() => sent.filter((f) => f.cmd === 'compose_check').at(-1)?.prec).toBe('P');
});

test('CAPTURES on the real core: a missing recording is refused, and no capture_audio is sent', async ({ page }) => {
  const sent = await watchFrames(page);
  await open(page);
  await page.keyboard.press('F8');
  await page.keyboard.press('v');
  await expect(page.getByTestId('captures-play-note')).toContainText('not served by this core');
  await page.keyboard.press('A');
  await expect(help(page)).toHaveText(/pick a recording first|not served by this core/);
  expect(sent.filter((f) => f.cmd === 'capture_audio')).toEqual([]);
  const r = await line(API, { cmd: 'capture_audio', id: 'x' });
  expect(String(r.error)).toMatch(/^id: no recording with that id$/);
});

// Review N8: gale-web's map of the built-in forms' calls is the core's. Every built-in form's
// calls, as form_get names them (`actions`) and as its template's ACTION lines say, are the ones
// screens/forms/gates.ts BUILT_IN_ACTION holds; a built-in form gale-web does not know fails too.
test('the built-in forms\' calls on the real core are BUILT_IN_ACTION, by form_get and by the templates', async () => {
  const { BUILT_IN_ACTION } = await import('../src/screens/forms/gates');
  const list = await line(API, { cmd: 'form_list' });
  const builtIn = ((list.forms ?? []) as { id: string; origin: string }[]).filter((f) => f.origin === 'built in').map((f) => f.id);
  for (const id of builtIn) expect(Object.keys(BUILT_IN_ACTION), `${id} is built in but not in BUILT_IN_ACTION`).toContain(id);
  for (const [id, calls] of Object.entries(BUILT_IN_ACTION)) {
    const t = await line(API, { cmd: 'form_template_get', form: id });
    expect(t.ok, `${id}: ${String(t.error)}`).toBe(true);
    const fromText = String(t.text).split('\n').filter((l) => /^ACTION /.test(l)).map((l) => l.split(/\s+/)[1]).join('|');
    expect(fromText, id).toBe(calls);
    if (id === 'SETUP') continue; // not offered once the call is set
    const g = await line(API, { cmd: 'form_get', form: id });
    expect(g.ok, `${id}: ${String(g.error)}`).toBe(true);
    expect(((g.actions ?? []) as { cmd: string }[]).map((a) => a.cmd).join('|'), id).toBe(calls);
  }
});

// Review N6: what form_submit acts on. A form whose template SETs a value (forms.cpp:843-844): the
// question shows the fixed value, not what was typed in that box, and the core uses the fixed one.
test('a form\'s fixed value on the real core: the question shows it, and form_submit uses it, not the typed one', async ({ page }) => {
  const form = 'WEBTEST_SET';
  const text = [
    `FORM ${form}`, 'TITLE Test of a value the form sets', 'SUMMARY A station book entry whose note the form sets.', 'LEVEL ZERO', 'ORDER 99',
    'ACTION book_put', 'SET note SET BY THE FORM', 'FIELD name Name(X) required upper max=40', 'FIELD call Call(X) upper max=16 check=station', 'FIELD note Note(X) max=60', '',
  ].join('\n');
  const put = await line(API, { cmd: 'form_template_put', form, text });
  expect(put.ok, String(put.error)).toBe(true);
  try {
    const g = await line(API, { cmd: 'form_get', form });
    expect(g.fixed).toEqual([{ key: 'note', value: 'SET BY THE FORM' }]);
    const sent = await watchFrames(page);
    await open(page);
    await page.keyboard.press('F8');
    await page.keyboard.press('f');
    await page.getByTestId('forms-list').getByText(form, { exact: true }).dblclick();
    await expect(id(page)).toHaveText('FORM-EDIT');
    await expect(page.getByTestId('form-gate')).toHaveAttribute('data-gate', 'unknown');
    await page.getByTestId('ff-name').fill('WEBTEST1');
    await page.getByTestId('ff-call').fill(PEER);
    await page.getByTestId('ff-note').fill('TYPED');
    await page.getByTestId('ff-note').blur();
    await page.keyboard.press('Control+Enter');
    const q = page.getByTestId('confirm');
    await expect(q).toContainText('Note: SET BY THE FORM (set by the form; what is typed in that box is not used)');
    await expect(q).toContainText('The core names: book_put.');
    await expect(q).not.toContainText('TYPED');
    // N10: a form changed here takes its ID, typed, then Enter, before the y.
    await expect(page.getByTestId('confirm-typed')).toContainText(`Type ${form} on the keyboard`);
    await page.waitForTimeout(400);
    await page.keyboard.type(form);
    await page.keyboard.press('Enter');
    await expect(page.getByTestId('confirm-typed')).toHaveAttribute('data-done', 'true');
    await yes(page, `Type ${form}, Enter, then y to run it.`);
    await expect(help(page)).toContainText(`${form}: book_put done`);
    expect(sent.filter((f) => f.cmd === 'form_submit')).toHaveLength(1);
    const book = await line(API, { cmd: 'form_get', form: 'BOOK', name: 'WEBTEST1' });
    const note = ((book.fields ?? []) as { key: string; value?: string }[]).find((f) => f.key === 'note');
    expect(note?.value).toBe('SET BY THE FORM');
  } finally {
    await line(API, { cmd: 'form_template_reset', form });
  }
});
