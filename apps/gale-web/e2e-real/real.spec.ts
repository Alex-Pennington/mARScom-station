// W1 against a real appliance-core (a --loopback-pair AAM491,AAM492 in scratch, no --link): the
// app loaded from the core's own web port, every screen by keyboard and mouse, and the
// section 8 walk. AAM492 (GALE_PEER_API) sends traffic to AAM491, whose screen this is.
// Nothing here reaches a radio: the pair is wired back to back inside one process.
import net from 'node:net';
import { expect, test, type Page } from '@playwright/test';

test.skip(process.env.GALE_REAL_MODE === 'fresh', 'runs against a loopback pair, not a fresh core');

const API = Number(process.env.GALE_API ?? 4110);
const PEER_API = Number(process.env.GALE_PEER_API ?? 4111);
const ME = process.env.GALE_STATION ?? 'AAM491';
const PEER = process.env.GALE_PEER ?? 'AAM492';

/** One request to a core's line API (one JSON object per line). */
function line(port: number, req: Record<string, string>): Promise<Record<string, unknown>> {
  return new Promise((resolve, reject) => {
    const s = net.connect(port, '127.0.0.1', () => s.write(JSON.stringify(req) + '\n'));
    let buf = '';
    s.on('data', (d) => {
      buf += d.toString();
      const n = buf.indexOf('\n');
      if (n >= 0) {
        s.end();
        resolve(JSON.parse(buf.slice(0, n)));
      }
    });
    s.on('error', reject);
  });
}

/** A message from the peer to this station; resolves with its id once this station holds it. */
async function peerSends(subj: string, prec = 'R'): Promise<string> {
  const r = await line(PEER_API, { cmd: 'compose_send', service: 'mars', template: 'GENADMIN_SIMPLE', prec, routing: ME, to: ME, subj, remarks: `PRACTICE ${subj}` });
  expect(r.ok, String(r.error)).toBe(true);
  const id = String(r.id);
  await expect.poll(async () => {
    const l = await line(API, { cmd: 'list', dir: 'in', include_processed: 'Y', limit: '200' });
    return (l.messages as { id: string }[]).some((m) => m.id === id);
  }, { timeout: 15_000 }).toBe(true);
  return id;
}

async function inRow(id: string): Promise<Record<string, unknown>> {
  const l = await line(API, { cmd: 'list', dir: 'in', include_processed: 'Y', limit: '200' });
  return (l.messages as Record<string, unknown>[]).find((m) => m.id === id) ?? {};
}

async function yes(page: Page, text?: string | RegExp): Promise<void> {
  const q = page.getByTestId('confirm');
  await expect(q).toBeFocused();
  if (text) await expect(q).toContainText(text);
  await page.waitForTimeout(400);
  await page.keyboard.press('y');
  await expect(q).toHaveCount(0);
}

async function open(page: Page): Promise<void> {
  await page.goto('/');
  await expect(page.getByTestId('st-core')).toHaveText('core up');
  await expect(page.getByTestId('station')).toHaveText(ME);
}

test.beforeAll(async () => {
  await line(API, { cmd: 'emcon', on: 'N' });
  await line(API, { cmd: 'training', on: 'N' });
});

test('served by the core: CSP meta holds, fonts load, the WebSocket is up, rid comes back as sent', async ({ page }) => {
  const violations: string[] = [];
  const outside: string[] = [];
  page.on('console', (m) => {
    if (/Content Security Policy|Refused to/i.test(m.text())) violations.push(m.text());
  });
  page.on('request', (r) => {
    if (!r.url().startsWith('http://127.0.0.1:4101/') && !r.url().startsWith('ws://127.0.0.1:4101/')) outside.push(r.url());
  });
  await open(page);
  const fonts = await page.evaluate(async () => {
    await document.fonts.ready;
    return [...document.fonts].filter((f) => f.status === 'loaded').length;
  });
  expect(fonts).toBeGreaterThan(0);
  const csp = await page.evaluate(() => document.querySelector('meta[http-equiv="Content-Security-Policy"]')?.getAttribute('content'));
  expect(csp).toContain('connect-src ws://127.0.0.1:4101');
  // The CSP is the meta's: a connection anywhere else is refused by the page.
  const blocked = await page.evaluate(() => new Promise<string>((res) => {
    try {
      const w = new WebSocket('ws://127.0.0.1:4102/ws');
      w.onerror = () => res('error');
      w.onopen = () => res('open');
    } catch (e) {
      res(`threw ${String(e)}`);
    }
  }));
  expect(blocked).not.toBe('open');
  // The core echoes rid as it was sent: a number as a number, a string as a string.
  const rids = await page.evaluate(() => new Promise<unknown[]>((res) => {
    const w = new WebSocket('ws://127.0.0.1:4101/ws');
    const got: unknown[] = [];
    w.onopen = () => {
      w.send(JSON.stringify({ cmd: 'status', rid: 41 }));
      w.send(JSON.stringify({ cmd: 'status', rid: '42' }));
    };
    w.onmessage = (e) => {
      got.push(JSON.parse(String(e.data)).rid);
      if (got.length === 2) {
        w.close();
        res(got);
      }
    };
  }));
  expect(rids).toEqual([41, '42']);
  expect(violations.filter((v) => !v.includes('4102'))).toEqual([]);
  expect(outside).toEqual([]);
});

test('section 8 walk on the real core: a first-time member sends one message in the Operate layer, under 10 keystrokes', async ({ page }) => {
  const pressed: string[] = [];
  const press = async (k: string) => {
    pressed.push(k);
    await page.keyboard.press(k);
  };
  await page.addInitScript(() => {
    const w = window as unknown as { __walk: { guide: boolean; station: boolean } };
    w.__walk = { guide: false, station: false };
    new MutationObserver(() => {
      if (document.querySelector('[data-testid="screen-guide"]')) w.__walk.guide = true;
      if (document.querySelector('[data-testid="layer"]')?.textContent === 'Station setup') w.__walk.station = true;
    }).observe(document, { subtree: true, childList: true, characterData: true });
  });
  await open(page);
  await expect(page.getByTestId('layer')).toHaveText('Operate');
  await press('F2');
  await expect(page.getByTestId('f-to_station')).toBeFocused();
  await expect(page.getByTestId('shown-routing')).toBeVisible();
  await page.keyboard.type(PEER);
  await press('Tab');
  await page.keyboard.type('WALK CHECK-IN');
  await press('Tab');
  await page.keyboard.type('ALL WELL HERE');
  await press('Control+Enter');
  await expect(page.getByTestId('confirm')).toContainText('Loopback practice; nothing goes on the air.');
  await expect(page.getByTestId('confirm')).not.toContainText('This will key the radio');
  await page.waitForTimeout(400);
  await press('y');
  await expect(page.getByTestId('help-line')).toContainText(new RegExp(`Queued ${ME}-\\d+ to ${PEER}`));
  const id = (await page.getByTestId('help-line').textContent())!.match(new RegExp(`${ME}-\\d+`))![0];
  const walk = await page.evaluate(() => (window as unknown as { __walk: { guide: boolean; station: boolean } }).__walk);
  expect(walk).toEqual({ guide: false, station: false });
  console.log(`real-core walk keystrokes beyond the text: ${pressed.length} (${pressed.join(', ')})`);
  expect(pressed.length).toBeLessThanOrEqual(9);
  // It left this station and the peer holds it: the real queue took it.
  await expect.poll(async () => {
    const l = await line(PEER_API, { cmd: 'list', dir: 'in', include_processed: 'Y', limit: '200' });
    return (l.messages as { from: string; serial: string }[]).some((m) => m.from === ME);
  }, { timeout: 15_000 }).toBe(true);
  const out = await line(API, { cmd: 'list', dir: 'out', limit: '200' });
  expect((out.messages as { id: string }[]).map((m) => m.id)).toContain(id);
});

test('MSG-INBOX and MSG-VIEW on the real core: arrival without a key, read on open, QSL, tabs, send again, done and undo', async ({ page }) => {
  await open(page);
  await page.keyboard.press('m');
  await expect(page.getByTestId('screen-MSG-INBOX')).toBeVisible();
  const id = await peerSends(`INBOX ${Date.now() % 100000}`, 'P');
  const row = page.locator(`[data-id="${id}"]`);
  await expect(row).toContainText('New (NEW)', { timeout: 10_000 }); // the status counters moved: read again
  await expect(row).toContainText('Priority (P)');
  await row.click();
  await page.keyboard.press('Enter');
  await expect(page.getByTestId('view-state')).toHaveText('Read (READ) · Unconfirmed');
  await expect(page.getByTestId('confirm')).toHaveCount(0);
  expect((await inRow(id)).state).toBe('READ');
  await expect(page.getByTestId('view-pane')).toContainText(`SUBJ/INBOX`);
  await page.keyboard.press('ArrowRight');
  await expect(page.getByTestId('view-pane')).toHaveText('Sent in the clear: nothing to decode.');
  await page.getByTestId('tab-EVENTS').click();
  await expect(page.getByTestId('view-pane')).toContainText(`received PRIORITY from ${PEER}`);
  await page.getByTestId('tab-PROPS').click();
  await expect(page.getByTestId('view-pane')).toContainText('Checksum');
  await page.keyboard.press('k');
  await expect(page.getByTestId('confirm')).toHaveCount(0); // acts at once (calls.ts DIRECT)
  await expect(page.getByTestId('view-state')).toHaveText('Got it (QSL) · Unconfirmed');
  expect((await inRow(id)).qsl).toEqual([ME]);
  await page.keyboard.press('t');
  await page.keyboard.type('PRACTICE TAG');
  await page.keyboard.press('Enter');
  await expect(page.getByTestId('confirm')).toHaveCount(0); // acts at once (calls.ts DIRECT)
  await expect(page.getByTestId('view-tag')).toHaveText('PRACTICE TAG');
  await page.keyboard.press('T');
  await expect(page.getByTestId('f-tx-to')).toHaveValue(PEER);
  await page.keyboard.press('Control+Enter');
  await yes(page, 'Loopback practice; nothing goes on the air.');
  await expect(page.getByTestId('help-line')).toContainText(new RegExp(`queued ${ME}-\\d+ to ${PEER}`));
  await page.mouse.click(700, 300, { button: 'right' });
  await expect(page.getByTestId('screen-id')).toHaveText('MSG-INBOX');
  await page.locator(`[data-id="${id}"]`).click();
  await page.getByTestId('action-x').click();
  await expect(page.getByTestId('confirm')).toHaveCount(0); // acts at once (calls.ts DIRECT)
  await expect(page.locator(`[data-id="${id}"]`)).toHaveCount(0);
  expect((await inRow(id)).state).toBe('PROC');
  await page.keyboard.press('u'); // undo: the core puts it back exactly as it was (N3)
  await expect(page.locator(`[data-id="${id}"]`)).toBeVisible();
  expect(await inRow(id)).toMatchObject({ state: 'QSL', read: true, processed: false, discarded: false, qsl: [ME] });
});

test('B1 on the real core: a Flash that arrives never moves the selection; mark all marks only the ids it named', async ({ page }) => {
  await open(page);
  await page.keyboard.press('m');
  const first = await peerSends(`B1 FIRST ${Date.now() % 100000}`);
  const row = page.locator(`[data-id="${first}"]`);
  await expect(row).toBeVisible({ timeout: 10_000 });
  await page.keyboard.press('x');
  await expect(page.getByTestId('help-line')).toContainText('pick a message first'); // nothing selected by default
  await row.click();
  const flashId = await peerSends(`B1 FLASH ${Date.now() % 100000}`, 'Z');
  await expect(page.getByTestId('inbox-row-0')).toHaveAttribute('data-id', flashId, { timeout: 10_000 });
  await expect(page.locator('[data-testid^="inbox-row-"][aria-selected="true"]')).toHaveAttribute('data-id', first);
  await page.keyboard.press('x');
  await expect(page.getByTestId('help-line')).toContainText(`${first} marked processed`);
  expect((await inRow(first)).state).toBe('PROC');
  expect((await inRow(flashId)).state).toBe('NEW');

  await page.keyboard.press('q');
  await page.keyboard.press('F8');
  await page.keyboard.press('p');
  await expect(page.getByTestId('pending-row-0')).toBeVisible();
  await page.keyboard.press('X');
  await expect(page.getByTestId('confirm')).toContainText(flashId);
  const late = await peerSends(`B1 LATE ${Date.now() % 100000}`, 'Z'); // arrives between the question and the y
  await yes(page, 'and only these:');
  await expect(page.getByTestId('help-line')).toContainText('marked processed');
  expect((await inRow(flashId)).state).toBe('PROC');
  expect((await inRow(late)).state).toBe('NEW');
  const p = await line(API, { cmd: 'pending' });
  expect((p.pending as { id: string }[]).map((m) => m.id)).toEqual([late]);
});

test('MSG-OUTBOX on the real core: hold, release, cancel, requeue under radio silence', async ({ page }) => {
  await line(API, { cmd: 'emcon', on: 'Y' }); // nothing leaves: the message stays in the queue for the screen
  try {
    const r = await line(API, { cmd: 'compose_send', service: 'mars', template: 'GENADMIN_SIMPLE', routing: PEER, to: PEER, subj: 'OUTBOX PRACTICE', remarks: 'PRACTICE' });
    const id = String(r.id);
    await open(page);
    await page.keyboard.press('o');
    const row = page.locator(`[data-testid^="outbox-row-"][data-id="${id}"]`);
    await expect(row).toContainText('Waiting (QUEUED)');
    await row.click();
    await page.keyboard.press('h');
    await expect(page.getByTestId('confirm')).toHaveCount(0); // acts at once (calls.ts DIRECT)
    await expect(row).toContainText('Held (HELD)');
    await page.keyboard.press('l');
    await yes(page, 'Loopback practice; nothing goes on the air.');
    await expect(row).toContainText('Waiting (QUEUED)');
    await page.getByTestId('action-x').click();
    await yes(page, `Cancel ${id} (CANCEL)`);
    await expect(row).toContainText('Cancelled (CANCELLED)');
    await page.getByTestId('action-R').click();
    await yes(page, `Send ${id} again (REQUEUE)`);
    await expect(row).toContainText('Waiting (QUEUED)');
    await row.dblclick();
    await expect(page.getByTestId('view-state')).toHaveText('Waiting (QUEUED)');
  } finally {
    await line(API, { cmd: 'emcon', on: 'N' });
  }
});

test('MSG-PENDING on the real core: Station layer, mark all done by keyboard y', async ({ page }) => {
  await peerSends(`PENDING ${Date.now() % 100000}`);
  await open(page);
  await page.keyboard.press('p');
  await expect(page.getByTestId('help-line')).toContainText('press F8 first');
  await page.keyboard.press('F8');
  await page.keyboard.press('p');
  await expect(page.getByTestId('pending-row-0')).toBeVisible();
  const n = Number((await page.getByTestId('pending-counts').textContent())!.match(/Needs action: (\d+)/)![1]);
  expect(n).toBeGreaterThan(0);
  await page.keyboard.press('X');
  await yes(page, `These ${n} message(s) in Needs action are marked processed, and only these:`);
  await expect(page.getByTestId('help-line')).toContainText(`${n} marked processed`);
  await expect(page.getByTestId('pending-counts')).toContainText('Needs action: 0');
  const p = await line(API, { cmd: 'pending' });
  expect(p.pending_count).toBe(0);
});
