# mARScom Web

The browser kiosk is the operator interface. React renders the screens, TypeScript handles commands and the application host in [Apps](https://github.com/Alex-Pennington/mARScom-apps) serves the built site and loopback WebSocket. Web owns neither radio control nor the decision to transmit.

| Area | Owner and checks |
| --- | --- |
| [Screens](src/screens), [sheet text](sheets), [kiosk](kiosk) | Keyboard, mouse, language, profiles and offline behavior |
| [Browser client](src/core) | Typed requests, response correlation, connection state and guide mirror |
| [Stub](e2e), [host](e2e-real), [two-station tests](e2e-roundtrip) | Isolate rendering, API integration and delivery respectively |
| [Operator tools](operator) | Compatibility overlay for terminal, CLI, tutorials, UI audits and tests. Paths are relative to the disposable station tree after staging. |
| [Verification](verification) | Source comparison, bundle hashes, isolated host runner and [results](verification/RESULTS.md) |

## Local development

Use Node 24, npm 11 and Python 3. Place mARScom-contracts, mARScom-apps, mARScom-station and mARScom-link beside this checkout. The simulator and link test helpers also accept absolute MARSCOM_STATION and MARSCOM_LINK paths. The production build uses only this checkout.

```sh
npm ci
npm run core-api:check -- ../mARScom-contracts
npm run core-guide:check -- ../mARScom-apps
node scripts/gen-testids.mjs check
npm run build
npm test -- --maxWorkers=1
# Install Chromium with Playwright or set GALE_CHROME to the Chromium executable.
unset GALE_WEB_URL
GALE_TASK_WALK_CHECK=1 npm run test:e2e
```

For a reviewed contract change use the corresponding core-api:sync or core-guide:sync script with the same directory argument. Regenerate from Contracts v1 and the Apps guide, then review the diff and repeat the checks. Serve dist through Apps. The CISA [field manuals](docs/references/cisa) are separate station resources at /references/ and are also served by the development server.

Use the [main index](https://github.com/Alex-Pennington/mARScom/blob/main/PHASE7.md) for pinned assembly and integration commands. The [original development notes](docs/upstream.md) describe historical paths and host configurations. Never aim the mutating browser tests at a working station.

Derived from the Phase 6 assembled Greybeard web tree and the reconciled API and guide fixtures. [GPLv3](LICENSE). See the font and field manual notices in their respective directories.
