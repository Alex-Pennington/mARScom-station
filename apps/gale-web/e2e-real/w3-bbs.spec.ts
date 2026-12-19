// W3 against a real appliance-core (a --loopback-pair AAM491,AAM492 in scratch, no --link): the
// app loaded from the core's own web port. BBS-SETUP, BBS-GUARD and BBS-ROUTES in the Station
// layer, by keyboard and mouse, each change after a trusted keyboard y, checked on the core's
// line API afterwards. Machine mode ON and routing ON run on the loopback pair's route, which
// reaches no radio; each is turned OFF again at the end. Nothing here dials, links or tunes.
import { expect, test, type Page } from '@playwright/test';
import { API, ME, PEER_API, line, open, yes } from './core';

test.skip(process.env.GALE_REAL_MODE === 'fresh', 'runs against a loopback pair, not a fresh core');

async function station(page: Page, letter: string, id: string): Promise<void> {
  await open(page);
  await page.keyboard.press('F8');
  await page.keyboard.press(letter);
  await expect(page.getByTestId('screen-id')).toHaveText(id);
}
const help = (page: Page) => page.getByTestId('help-line');
const bbs = () => line(API, { cmd: 'bbs_get' });

test.beforeAll(async () => {
  await line(API, { cmd: 'training', on: 'N' });
  await line(API, { cmd: 'emcon', on: 'N' });
  await line(API, { cmd: 'bbs_set', machine_mode: 'N', routing: 'N' });
});
test.afterAll(async () => {
  await line(API, { cmd: 'bbs_set', machine_mode: 'N', routing: 'N' });
});

test('BBS-SETUP on the real core: a number and a choice saved alone; an out-of-range number refused before asking', async ({ page }) => {
  const before = await bbs();
  const days = Number(before.purge_days) === 31 ? 32 : 31;
  await station(page, 'b', 'BBS-SETUP');
  await expect(page.getByTestId('bbs-val-machine_call')).toHaveText(`${ME}-CM`);
  await expect(page.getByTestId('bbs-auto')).toContainText('PNA MESSAGE CORE BBS 1. Automatic sends: machine mode is off');
  await page.getByTestId('bbs-row-purge_days').click();
  await page.keyboard.press('Enter');
  await page.getByTestId('f-bbs-value').fill(String(days));
  await page.getByTestId('f-bbs-value').press('Enter');
  await page.getByTestId('bbs-row-zee_multi').dblclick();
  await page.keyboard.press('s');
  await yes(page, /Save these machine mode settings, and only these:.*ZEE: allow multi-message: (Y|N).*Purge processed\/discarded after days: \d+/);
  await expect(help(page)).toHaveText('machine mode settings saved');
  const after = await bbs();
  expect(after.purge_days).toBe(days);
  expect(after.zee_multi).toBe(!before.zee_multi);
  // Everything else as it was.
  for (const k of ['accept', 'ack', 'ack_delay_ms', 'max_errors', 'machine_mode', 'routing']) expect(after[k], k).toEqual(before[k]);
  // A value outside the core's range (bbs.cpp:351, W3 review N6) is refused on the screen, before any question.
  await page.getByTestId('bbs-row-max_errors').click();
  await page.keyboard.press('Enter');
  await page.getByTestId('f-bbs-value').fill('101');
  await page.getByTestId('f-bbs-value').press('Enter');
  await expect(help(page)).toHaveText('Ignore a message with more errors than: 0 to 100');
  expect((await line(API, { cmd: 'bbs_set', max_errors: '101' })).ok).toBe(false);
  expect((await line(API, { cmd: 'bbs_set', zee_max_bytes: '255' })).ok).toBe(false);
});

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

test('bbs_set carries expect_store on the real core 0fb6c5b: made for the store in force, refused for the other (phoenix_nest_mars#3)', async ({ page }) => {
  const before = await bbs();
  // On the line API: the other store is refused and nothing changes; the store in force is taken.
  const other = Number(before.purge_days) === 40 ? 41 : 40;
  const no = await line(API, { cmd: 'bbs_set', purge_days: String(other), expect_store: 'training' });
  expect(no.ok).toBe(false);
  expect(no.store_mismatch).toBe(true);
  expect((await bbs()).purge_days).toBe(before.purge_days);
  const yes1 = await line(API, { cmd: 'bbs_set', purge_days: String(before.purge_days), expect_store: 'real' });
  expect(yes1.ok, String(yes1.error)).toBe(true);
  // Through the screen: the save goes out stamped and is made.
  const sent = await watchFrames(page);
  const days = Number(before.purge_days) === 33 ? 34 : 33;
  await station(page, 'b', 'BBS-SETUP');
  await page.getByTestId('bbs-row-purge_days').click();
  await page.keyboard.press('Enter');
  await page.getByTestId('f-bbs-value').fill(String(days));
  await page.getByTestId('f-bbs-value').press('Enter');
  await page.keyboard.press('s');
  await yes(page, /Purge processed\/discarded after days: \d+/);
  await expect(help(page)).toHaveText('machine mode settings saved');
  expect((await bbs()).purge_days).toBe(days);
  const saves = sent.filter((f) => f.cmd === 'bbs_set');
  expect(saves).toHaveLength(1);
  expect(saves[0]).toMatchObject({ purge_days: days, expect_store: 'real' });
  await line(API, { cmd: 'bbs_set', purge_days: String(before.purge_days) });
});

test('BBS-SETUP on the real core: machine mode ON is protected, a y turns it on; OFF goes at once', async ({ page }) => {
  await station(page, 'b', 'BBS-SETUP');
  await page.getByTestId('bbs-row-machine_mode').dblclick();
  await expect(page.getByTestId('bbs-machine-on')).toBeVisible();
  await page.getByTestId('action-s').click();
  await yes(page, /Machine mode ON \(MACHINE MODE\).*They stay on the pinned route: loopback\..*Turn Machine mode ON and save\?/);
  await expect(help(page)).toHaveText('machine mode ON; settings saved');
  expect((await bbs()).machine_mode).toBe(true);
  await expect(page.getByTestId('bbs-auto')).toContainText('Automatic sends: on');
  // OFF goes at once (coordinator ruling on W3, point 2).
  await page.getByTestId('bbs-row-machine_mode').click();
  await page.keyboard.press('Enter');
  await expect(help(page)).toContainText('machine mode OFF: ');
  await expect(page.getByTestId('confirm')).toHaveCount(0);
  expect((await bbs()).machine_mode).toBe(false);
});

test('BBS-SETUP P on the real core: the dry run is read first', async ({ page }) => {
  await station(page, 'b', 'BBS-SETUP');
  await expect(page.getByTestId('bbs-fields')).toBeVisible();
  await page.keyboard.press('P');
  await page.getByTestId('f-purge-days').fill('3650');
  await page.getByTestId('f-purge-days').press('Enter');
  // A scratch store has nothing ten years old: the real dry run says so, and nothing is asked.
  await expect(help(page)).toContainText('nothing to purge (kept back: ');
  await expect(page.getByTestId('confirm')).toHaveCount(0);
});

test('BBS-GUARD on the real core: add a call, add and remove an alias; the -CM refusal', async ({ page }) => {
  await line(API, { cmd: 'guard_set', items: ME });
  for (const a of ((await line(API, { cmd: 'alias_list' })).aliases as { ri: string }[])) await line(API, { cmd: 'alias_del', ri: a.ri });
  await station(page, 'g', 'BBS-GUARD');
  await expect(page.getByTestId('guard-row-0')).toHaveAttribute('data-id', ME);
  await page.keyboard.press('a');
  await page.getByTestId('f-guard').fill('AAM493');
  await page.getByTestId('f-guard').press('Enter');
  await yes(page, `The guard list becomes: ${ME}, AAM493.`);
  await expect(help(page)).toHaveText('guard list saved');
  expect((await line(API, { cmd: 'guard_list' })).items).toEqual([ME, 'AAM493']);
  await page.keyboard.press('Tab');
  await page.keyboard.press('a');
  await page.getByTestId('f-alias-ri').fill('AAM49X');
  await page.getByTestId('f-alias-members').fill('AAM493;AAM494');
  await page.getByTestId('f-alias-members').press('Enter');
  await yes(page, 'AAM49X stands for: AAM493, AAM494.');
  // The act runs once the store is read again after the y (W4 review B1): wait for its line.
  await expect(help(page)).toHaveText('AAM49X set');
  expect((await line(API, { cmd: 'alias_list' })).aliases).toEqual([{ ri: 'AAM49X', members: ['AAM493', 'AAM494'] }]);
  await page.getByTestId('alias-row-0').click();
  await page.getByTestId('action-Delete').click();
  await yes(page, 'The RI alias AAM49X is removed.');
  await expect(help(page)).toHaveText('AAM49X removed');
  expect((await line(API, { cmd: 'alias_list' })).aliases).toEqual([]);
  // The core refuses a -CM call; the screen refuses it before asking.
  await page.keyboard.press('Tab');
  await page.keyboard.press('a');
  await page.getByTestId('f-guard').fill(`${ME}-CM`);
  await page.getByTestId('f-guard').press('Enter');
  await expect(help(page)).toContainText('without -CM');
  await line(API, { cmd: 'guard_set', items: ME });
});

test('BBS-ROUTES on the real core: rules added, edited, removed; moved at once with u; routing ON protected, OFF at once; the re-run', async ({ page }) => {
  for (const r of ((await line(API, { cmd: 'route_list' })).rules as { id: number }[])) await line(API, { cmd: 'route_del', id: String(r.id) });
  // A held message for the re-run: AAM492 sends this station one.
  const sent = await line(PEER_API, { cmd: 'compose_send', service: 'mars', template: 'FREE_FORM', routing: ME, to: ME, text: 'PRACTICE ROUTING W3' });
  expect(sent.ok, String(sent.error)).toBe(true);
  await expect.poll(async () => ((await line(API, { cmd: 'list', dir: 'in', include_processed: 'Y', limit: '500' })).messages as { id: string }[]).some((m) => m.id === sent.id), { timeout: 15_000 }).toBe(true);

  await station(page, 'u', 'BBS-ROUTES');
  await expect(page.getByTestId('routes-routing')).toHaveText('OFF');
  for (const [m, ale] of [['AAM5*', 'AAM495'], [ME, 'AAM493, AAM494']]) {
    await page.keyboard.press('a');
    await page.getByTestId('f-rule-match').fill(m);
    await page.getByTestId('f-rule-route').fill('PRACTICE');
    await page.getByTestId('f-rule-ale').fill(ale);
    await page.getByTestId('f-rule-ale').press('Enter');
    await yes(page, 'nothing is called now');
    await expect(help(page)).toHaveText(/^rule \d+ saved$/);
  }
  const rules = () => line(API, { cmd: 'route_list' }).then((r) => r.rules as { id: number; pos: number; match: string; ale: string[]; sched: string }[]);
  expect((await rules()).map((r) => [r.match, r.ale])).toEqual([['AAM5*', ['AAM495']], [ME, ['AAM493', 'AAM494']]]);
  // Edit the second: a schedule. Then move it up.
  await page.getByTestId('routes-row-1').dblclick();
  await page.getByTestId('f-rule-sched').fill('2359Z');
  await page.getByTestId('f-rule-sched').press('Enter');
  await yes(page, 'at 2359Z');
  await expect.poll(async () => (await rules())[1].sched).toBe('2359Z');
  await page.getByTestId('routes-row-1').click();
  await page.keyboard.press('-');
  await expect(help(page)).toHaveText(`rule ${ME} moved up: first match wins (u moves it back)`);
  expect((await rules()).map((r) => r.match)).toEqual([ME, 'AAM5*']);
  await page.keyboard.press('u');
  await expect(help(page)).toHaveText(`rule ${ME} moved back down`);
  expect((await rules()).map((r) => r.match)).toEqual(['AAM5*', ME]);
  await page.keyboard.press('-');
  await expect(help(page)).toHaveText(`rule ${ME} moved up: first match wins (u moves it back)`);
  expect((await rules()).map((r) => r.match)).toEqual([ME, 'AAM5*']);
  // Routing ON: protected, on the pair's loopback route.
  await page.keyboard.press('o');
  await yes(page, /Routing ON \(ROUTING\).*pinned route: loopback/);
  await expect(page.getByTestId('routes-routing')).toHaveText('ON');
  expect((await bbs()).routing).toBe(true);
  // The re-run: the real dry run's count, then the real run.
  const dry = await line(API, { cmd: 'route_rerun', dry_run: 'true' });
  expect(Number(dry.count)).toBeGreaterThanOrEqual(1);
  await page.keyboard.press('R');
  await yes(page, `The rules match ${String(dry.count)} held message(s) not routed yet (a dry run).`);
  await expect(help(page)).toHaveText(/^re-run: \d+ routed/);
  // Routing OFF: at once, no question.
  await page.keyboard.press('o');
  await expect(page.getByTestId('routes-routing')).toHaveText('OFF');
  await expect(page.getByTestId('confirm')).toHaveCount(0);
  expect((await bbs()).routing).toBe(false);
  // Remove the rules again, by Del.
  const left = (await rules()).length;
  for (let i = 0; i < 2; i++) {
    // The screen's own list first: the core's list can shrink before the screen reads it again,
    // and a click then lands on the row just removed.
    await expect(page.locator('[data-testid^="routes-row-"]')).toHaveCount(left - i);
    await page.getByTestId('routes-row-0').click();
    await page.keyboard.press('Delete');
    await yes(page, 'Remove it?');
    await expect.poll(async () => (await rules()).length).toBe(left - i - 1);
  }
  await expect(page.getByTestId('routes-empty')).toBeVisible();
  expect(await rules()).toEqual([]);
});
