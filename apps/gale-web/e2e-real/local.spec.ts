import { expect, test } from '@playwright/test';
import { API, PEER, PEER_API, line, open } from './core';

test.skip(process.env.GALE_REAL_MODE !== 'pair', 'disposable controller-free pair only');

test('no controller blocks a protected send before confirmation or queue mutation', async ({ page }) => {
  const ids = async (port: number, cmd: string) => {
    const reply = await line(port, { cmd, dir: 'in', limit: '200' });
    expect(reply.ok).toBe(true);
    return ((reply.messages ?? reply.queue) as { id: string }[]).map(m => m.id);
  };
  const before = await ids(API, 'queue');
  const inbox = await ids(PEER_API, 'list');
  const commands: string[] = [];
  page.on('websocket', socket => socket.on('framesent', ({ payload }) => {
    commands.push(JSON.parse(payload.toString()).cmd);
  }));
  await open(page);
  await page.keyboard.press('F2');
  await expect(page.getByTestId('shown')).toHaveAttribute('data-compose-ready', 'ready');
  await page.getByTestId('f-to_station').fill(PEER);
  await page.keyboard.press('Tab');
  await page.keyboard.type('LOCAL CHECK');
  await page.keyboard.press('Tab');
  await page.keyboard.type('NO CONTROLLER');
  await page.keyboard.press('Control+Enter');
  await expect(page.getByTestId('help-line')).toContainText('no station controller is set up');
  await expect(page.getByTestId('confirm')).toHaveCount(0);
  expect(commands).not.toContain('compose_send');
  expect(await ids(API, 'queue')).toEqual(before);
  expect(await ids(PEER_API, 'list')).toEqual(inbox);
});
