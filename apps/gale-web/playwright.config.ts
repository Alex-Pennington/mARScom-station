import { defineConfig, devices } from '@playwright/test';

// The walk runs headless chromium against the dev server with the stub core (?stub=1).
// Browsers live in ~/.cache/ms-playwright; set TMPDIR to the worktree's .tmp/ (README).
// Only the station step supplies the tunneled origin. Keep page diagnostics out of its logs.
const live = process.env.GALE_WEB_URL;
export default defineConfig({
  ...(live && { testMatch: '**/first-send.spec.ts', outputDir: process.env.GALE_FIRST_SEND_OUTPUT }),
  testDir: 'e2e',
  fullyParallel: false,
  workers: 1,
  reporter: live ? [['null']] : [['list']],
  use: {
    baseURL: live || 'http://127.0.0.1:5173',
    viewport: { width: 1280, height: 720 },
    trace: 'off',
    ...(process.env.GALE_CHROME ? { launchOptions: { executablePath: process.env.GALE_CHROME } } : {}),
    storageState: live ? { cookies: [], origins: [] } : undefined,
  },
  projects: [{ name: live ? 'first-send-live' : 'chromium', use: { ...devices['Desktop Chrome'], viewport: { width: 1280, height: 720 } } }],
  webServer: live ? undefined : [
    {
      command: 'npx vite --host 127.0.0.1 --port 5173 --strictPort',
      url: 'http://127.0.0.1:5173/',
      reuseExistingServer: false,
      timeout: 60_000,
    },
    {
      // The built app, as the core will serve it: production build, CSP on, no stub.
      command: 'npm run build && npx vite preview --host 127.0.0.1 --port 4173 --strictPort',
      url: 'http://127.0.0.1:4173/',
      reuseExistingServer: false,
      timeout: 180_000,
    },
  ],
});
