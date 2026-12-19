// The radio side against a real appliance-core 80f5721 (a --loopback-pair AAM491,AAM492 in
// scratch, no --link-socket, an empty --gale-dir): the app loaded from the core's own web port.
//  - RADIO: with no scanner socket the core says NO SCANNER, and refuses H (hold) and r (release)
//    in its own words. Both go out at once carrying expect_store; no read carries it. c and p are
//    refused before any question, since no scanner answers.
//  - expect_store: a change sent for the other store is refused (store_mismatch) and does nothing.
//  - CALLS, HEARD, HEALTH and CAPTURES read the core's empty files and say so; F1 opens each
//    screen's own page from the core.
//  - r in the in box goes through reply_draft and opens MSG-COMPOSE addressed to the sender.
// Nothing here reaches a radio: there is no scanner socket, and the pair is wired back to back.
import { expect, test, type Page } from '@playwright/test';
import { API, ME, PEER, PEER_API, line, open } from './core';

test.skip(process.env.GALE_REAL_MODE === 'fresh', 'runs against a loopback pair, not a fresh core');

/** No text on screen looks like a dial: digits, a point and digits, or a kHz/MHz figure. */
const noDial = async (page: Page) => expect(await page.locator('body').innerText()).not.toMatch(/\b\d{3,5}\.\d{1,3}\b|[kM]Hz/i);
const help = (page: Page) => page.getByTestId('help-line');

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

async function station(page: Page, letter: string, id: string): Promise<void> {
  await open(page);
  await page.keyboard.press('F8');
  await page.keyboard.press(letter);
  await expect(page.getByTestId('screen-id')).toHaveText(id);
}

/** F1 on the screen shows exactly the core's page for its id. */
async function guideIs(page: Page, id: string): Promise<void> {
  await page.keyboard.press('F1');
  const shown = page.getByTestId('guide-page');
  await expect(shown).toHaveAttribute('data-page', id);
  const r = await line(API, { cmd: 'guide_help', screen: id });
  expect(await shown.textContent()).toBe((r.page as { lines: string[] }).lines.join('\n'));
  await page.keyboard.press('Escape');
}

test.beforeAll(async () => {
  await line(API, { cmd: 'training', on: 'N' });
});

test('RADIO on the real core: NO SCANNER; H and r are refused by the core and carry expect_store; c and p refused before a question', async ({ page }) => {
  const st = await line(API, { cmd: 'scanner_status' });
  expect(st.ok, String(st.error)).toBe(true);
  expect(st.view).toBe('no scanner');
  const sent = await watchFrames(page);
  await station(page, 'd', 'RADIO');
  await expect(page.getByTestId('radio-view')).toContainText('NO SCANNER');
  // h with no window from the scanner: refused here, nothing sent.
  await page.keyboard.press('h');
  await expect(help(page)).toContainText('not held: the scanner has not said which window it is on');
  // H: a window typed. The core refuses it (no link-socket) and the line says so in its words.
  const hold = await line(API, { cmd: 'scanner_hold', window: '1', seconds: '60' });
  expect(hold.ok).toBe(false);
  await page.keyboard.press('H');
  await page.getByTestId('f-radio').fill('1 60');
  await page.keyboard.press('Enter');
  await expect(help(page)).toContainText(`not held: ${String(hold.error)}`);
  const release = await line(API, { cmd: 'scanner_release' });
  expect(release.ok).toBe(false);
  await page.keyboard.press('r');
  await expect(help(page)).toContainText(`not released: ${String(release.error)}`);
  // c and p: no scanner answers, so no question is put.
  await page.keyboard.press('c');
  await page.getByTestId('f-radio').fill('NET-A 60');
  await page.keyboard.press('Enter');
  await expect(help(page)).toContainText('not recorded: no scanner answers');
  await expect(page.getByTestId('confirm')).toHaveCount(0);
  await page.keyboard.press('p');
  await expect(page.getByTestId("f-radio")).toHaveCount(0);
  await expect(page.getByTestId('confirm')).toHaveCount(0);
  // The frames: hold and release went out with the store expected; record and plan never went.
  const orders = sent.filter((f) => String(f.cmd).startsWith('scanner_') && f.cmd !== 'scanner_status');
  expect(orders.map((f) => `${String(f.cmd)}:${String(f.expect_store)}`)).toEqual(['scanner_hold:real', 'scanner_release:real']);
  expect(orders[0]).toMatchObject({ window: 1, seconds: 60 });
  expect(sent.filter((f) => f.cmd === 'scanner_status').length).toBeGreaterThan(0);
  expect(sent.filter((f) => f.cmd !== undefined && !String(f.cmd).match(/^scanner_(hold|release)$/) && f.expect_store !== undefined)).toEqual([]);
  await guideIs(page, 'RADIO');
  await noDial(page);
});

test('expect_store on the real core: a change sent for the other store is refused and does nothing', async () => {
  const today = new Date().toISOString().slice(0, 10);
  const want = { cmd: 'report_export', kind: 'comtrafstat', from: today, to: today };
  const no = await line(API, { ...want, expect_store: 'training' });
  expect(no.ok).toBe(false);
  expect(no.store_mismatch).toBe(true);
  expect(no.store_mode).toBe('real');
  expect(no.file).toBeUndefined();
  const yes = await line(API, { ...want, expect_store: 'real' });
  expect(yes.ok, String(yes.error)).toBe(true);
  expect(yes.file).toBe(`comtrafstat-${today}-${today}.txt`);
  expect(yes.store_mode).toBe('real');
  // The core holds any request that carries it, a read too (docs/api.md, top: only training and
  // training_status are not). gale-web never stamps a read, so its reads are never refused.
  const read = await line(API, { cmd: 'scanner_status', expect_store: 'training' });
  expect(read.store_mismatch).toBe(true);
});

test('CALLS, HEARD, HEALTH and CAPTURES on the real core: the core\'s own files, read only, each with its guide page', async ({ page }) => {
  const sent = await watchFrames(page);
  for (const [letter, id, call] of [['k', 'CALLS', 'word_feed'], ['w', 'HEARD', 'heard_stations'], ['h', 'HEALTH', 'station_health'], ['v', 'CAPTURES', 'captures_list']] as const) {
    const r = await line(API, { cmd: call });
    expect(r.ok, `${call}: ${String(r.error)}`).toBe(true);
    for (const k of Object.keys(r)) expect(k, `${call}: a key a frequency could hide in`).not.toMatch(/khz|hz|freq/i);
    await station(page, letter, id);
    await expect(page.getByTestId(`screen-${id}`)).toBeVisible();
    await expect(page.getByTestId(`${id.toLowerCase()}-not-served`)).toHaveCount(0);
    await expect(page.getByTestId(`${id.toLowerCase()}-store`)).toHaveCount(0);
    await guideIs(page, id);
    await noDial(page);
  }
  await station(page, 'h', 'HEALTH');
  await expect(page.getByTestId('health-table')).toBeVisible();
  // Read only: nothing these screens sent carried a store, so nothing was a change.
  expect(sent.filter((f) => f.expect_store !== undefined)).toEqual([]);
  expect([...new Set(sent.map((f) => String(f.cmd)))]).toEqual(expect.arrayContaining(['word_feed', 'heard_stations', 'station_health', 'captures_list']));
});

test('r on the real core: reply_draft opens MSG-COMPOSE addressed to the sender, and nothing is sent', async ({ page }) => {
  const subj = `REPLY PRACTICE ${Date.now() % 100000}`;
  const r = await line(PEER_API, { cmd: 'compose_send', service: 'mars', template: 'GENADMIN_SIMPLE', routing: ME, to: ME, subj, remarks: 'PRACTICE' });
  expect(r.ok, String(r.error)).toBe(true);
  const id = String(r.id);
  await expect.poll(async () => ((await line(API, { cmd: 'list', dir: 'in', include_processed: 'Y', limit: '500' })).messages as { id: string }[]).some((m) => m.id === id), { timeout: 15_000 }).toBe(true);
  const draft = await line(API, { cmd: 'reply_draft', id });
  expect(draft.ok, String(draft.error)).toBe(true);
  const before = ((await line(API, { cmd: 'list', dir: 'out', limit: '1000' })).messages as unknown[]).length;
  await open(page);
  await page.keyboard.press('m');
  await expect(page.getByTestId('screen-id')).toHaveText('MSG-INBOX');
  await expect(page.getByTestId('inbox-row-0')).toContainText(PEER);
  await page.getByTestId('inbox-row-0').click();
  await page.keyboard.press('r');
  await expect(page.getByTestId('screen-id')).toHaveText('MSG-COMPOSE');
  // To is the draft's own: on an ACP 127 form the original FM line (reply.ts draftOf); the core
  // still names the sender as the station it goes to over the air.
  expect(draft.to_station).toBe(PEER);
  await expect(page.getByTestId('f-to_station')).toHaveValue(String(draft.to));
  await expect(page.getByTestId('f-to_station')).toHaveValue(new RegExp(`\\b${PEER}$`));
  const after = ((await line(API, { cmd: 'list', dir: 'out', limit: '1000' })).messages as unknown[]).length;
  expect(after).toBe(before);
});
