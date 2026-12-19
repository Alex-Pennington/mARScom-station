import { defineConfig, devices } from '@playwright/test';

// The W1 walk against a real appliance-core, started by hand in scratch (README, "Against the
// real core"). The core serves dist/ itself (--web-root) and refuses a WebSocket from any other
// origin, so the app is loaded from the core: GALE_REAL_URL, default http://127.0.0.1:4101 (the
// port the built app's CSP and client name). GALE_API is this station's line API port and
// GALE_PEER_API the other station's, of a --loopback-pair core. No web server is started here.
export default defineConfig({
  testDir: 'e2e-real',
  // One worker, one spec at a time (W4 review N3): training is global to the core, so a spec that
  // turns it on must never overlap another spec's run. Each training spec turns it off after.
  fullyParallel: false,
  workers: 1,
  reporter: [['list']],
  use: {
    baseURL: process.env.GALE_REAL_URL ?? 'http://127.0.0.1:4101',
    viewport: { width: 1280, height: 720 },
    trace: 'off',
    ...(process.env.GALE_CHROME ? { launchOptions: { executablePath: process.env.GALE_CHROME } } : {}),
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'], viewport: { width: 1280, height: 720 } } }],
});
