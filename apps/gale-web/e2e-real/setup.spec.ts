// First start against a real appliance-core 76390b1 started with no call (setup mode), served
// on 4101 from dist/: SETUP through the core's own form, the port closing and reopening on the
// new station, then the section 8 send. Run with GALE_REAL_MODE=fresh against a core started
// as README "Against the real core" says; its tx program is a do-nothing stand-in named
// gale-tx, so the route reads "via gale-tx" and nothing is keyed.
import { expect, test } from '@playwright/test';

test.skip(process.env.GALE_REAL_MODE !== 'fresh', 'needs a fresh core in setup mode (GALE_REAL_MODE=fresh)');

const CALL = process.env.GALE_FRESH_CALL ?? 'AAM497';

test('a fresh real box: SETUP through the core\'s form, the station starts, then one message queued', async ({ page }) => {
  const setupKeys: string[] = [];
  const sendKeys: string[] = [];
  const press = async (into: string[], key: string) => {
    into.push(key);
    await page.keyboard.press(key);
  };
  await page.goto('/');
  await expect(page.getByTestId('screen-first-run')).toBeVisible();
  await expect(page.getByRole('heading')).toHaveText('First start: Your station (SETUP)'); // the core's form title
  await expect(page.getByTestId('setup-f-call')).toBeFocused();
  await page.keyboard.type('aam49 x');
  await page.keyboard.press('Tab'); // not counted: shows the core's problem, then back
  await expect(page.getByTestId('setup-problem-call')).toContainText('a station call: letters, digits and -, up to 12');
  await page.getByTestId('setup-f-call').fill('');
  await page.getByTestId('setup-f-call').focus();
  await page.keyboard.type(CALL.toLowerCase());
  await press(setupKeys, 'Enter');
  await expect(page.getByTestId('confirm')).toContainText(`Set this station's call: ${CALL}`);
  await page.waitForTimeout(400);
  await press(setupKeys, 'y');
  // The core closes the port and reopens it as the station; the screen reconnects and keeps the
  // fingerprint on STATION (from the core's station_card) until the member moves on (N6).
  await expect(page.getByTestId('screen-STATION')).toBeVisible({ timeout: 20_000 });
  await expect(page.getByTestId('station')).toHaveText(CALL);
  await expect(page.getByTestId('st-core')).toHaveText('connected');
  await expect(page.getByTestId('station-fingerprint')).toHaveText(/^[A-Z0-9]{4}( [A-Z0-9]{4}){3}$/);
  await press(setupKeys, 'Enter');
  await expect(page.getByTestId('screen-MAIN')).toBeVisible();
  await page.keyboard.press('i'); // not counted: it comes back on i
  await expect(page.getByTestId('station-fingerprint')).toHaveText(/^[A-Z0-9]{4}( [A-Z0-9]{4}){3}$/);
  await page.keyboard.press('Escape');
  await expect(page.getByTestId('screen-MAIN')).toBeVisible();

  await press(sendKeys, 'F2');
  await expect(page.getByTestId('f-to_station')).toBeFocused();
  await expect(page.getByTestId('shown-routing')).toBeVisible();
  await page.keyboard.type('AAM492');
  await press(sendKeys, 'Tab');
  await page.keyboard.type('FIRST CHECK-IN');
  await press(sendKeys, 'Tab');
  await page.keyboard.type('ALL WELL HERE');
  await press(sendKeys, 'Control+Enter');
  if (process.env.GALE_DUMMY_TX === '1') {
    // The disposable host holds the queued message until the channel clears.
    await expect(page.getByTestId('help-line')).toContainText(new RegExp(`Queued ${CALL}-\\d+ to AAM492`));
    await expect(page.getByTestId('help-line')).toContainText('until the channel has been quiet');
    await expect(page.getByTestId('confirm')).toHaveCount(0);
    expect(sendKeys.length).toBeLessThanOrEqual(9);
    return;
  }
  await expect(page.getByTestId('confirm')).toContainText("Queue on the station's outbox as audio (WAV); the radio is not keyed.");
  await page.waitForTimeout(400);
  await press(sendKeys, 'y');
  await expect(page.getByTestId('help-line')).toContainText(new RegExp(`Queued ${CALL}-\\d+ to AAM492`));
  console.log(`real fresh walk: SETUP keystrokes beyond the call: ${setupKeys.length} (${setupKeys.join(', ')}); send keystrokes beyond the text: ${sendKeys.length} (${sendKeys.join(', ')})`);
  expect(sendKeys.length).toBeLessThanOrEqual(9);
});
