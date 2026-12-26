/* The Team chat browser journey over real daemons (e2e/real/*.real.ts): run by
   scripts/team_chat_browser_journey.py, which starts the server's local backend and two brindle daemons
   and sets, for each person (owner, member), E2E_<PERSON>_DAEMON (the daemon's http://127.0.0.1:<port>)
   and E2E_<PERSON>_TOKEN, and E2E_DRIVER, its own address for what no screen does (an outside agent's
   request, a session's status). The app is served twice by Vite (e2e/real/vite.config.ts), once per
   daemon, so each person has their own page on their own daemon. playwright.config.ts, the fake daemon's
   suite, is separate and unchanged. */

import { execFileSync } from "node:child_process";
import { defineConfig, devices } from "@playwright/test";

if (process.env.BRINDLE_NO_BROWSER) {
  console.error("browsers are disabled for this worker; use vitest (jsdom) instead of Playwright");
  process.exit(1);
}

const PEOPLE = ["owner", "member"] as const;
for (const who of PEOPLE) {
  for (const name of [`E2E_${who.toUpperCase()}_DAEMON`, `E2E_${who.toUpperCase()}_TOKEN`]) {
    if (!process.env[name]) {
      console.error(`${name} is not set: run scripts/team_chat_browser_journey.py, which starts the daemons`);
      process.exit(1);
    }
  }
}

function freePort(): number {
  const probe =
    "const s=require('node:net').createServer();" +
    "s.listen(0,'127.0.0.1',()=>{console.log(s.address().port);s.close()})";
  return Number(execFileSync(process.execPath, ["-e", probe], { encoding: "utf8" }).trim());
}

// Workers re-load this file: the ports chosen go in the environment for them to see the same ones.
for (const who of PEOPLE) {
  const name = `E2E_${who.toUpperCase()}_PORT`;
  if (!process.env[name]) process.env[name] = String(freePort());
}
const app = (who: (typeof PEOPLE)[number]) => `http://127.0.0.1:${process.env[`E2E_${who.toUpperCase()}_PORT`]}`;

export default defineConfig({
  testDir: "e2e/real",
  testMatch: "*.real.ts",
  // One folder per engine and part: the script runs each on its own, and a run empties its folder first.
  outputDir: `e2e/out-real/${process.env.E2E_ENGINE ?? "run"}`,
  reporter: "list",
  // One journey, its steps in order, two people at once: one worker.
  workers: 1,
  fullyParallel: false,
  retries: 0,
  timeout: 120_000,
  expect: { timeout: 30_000 },
  use: { viewport: { width: 1440, height: 960 }, trace: "retain-on-failure" },
  projects: [
    { name: "chromium", use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 960 } } },
    // No screenshots in WebKit's trace: recording them held both people's pages to 10 frames a second, so
    // every click took seconds and steps ran out of time. The trace keeps its DOM snapshots and requests.
    { name: "webkit", use: { ...devices["Desktop Safari"], viewport: { width: 1440, height: 960 },
      trace: { mode: "retain-on-failure", screenshots: false } } },
  ],
  webServer: PEOPLE.map((who) => {
    const port = process.env[`E2E_${who.toUpperCase()}_PORT`];
    return {
      command: `npx vite --config e2e/real/vite.config.ts --host 127.0.0.1 --port ${port} --strictPort`,
      url: `${app(who)}/index.html`,
      reuseExistingServer: false,
      env: {
        E2E_DAEMON_URL: process.env[`E2E_${who.toUpperCase()}_DAEMON`]!,
        // Two dev servers at once: each pre-bundles into a folder of its own.
        E2E_VITE_CACHE: `node_modules/.vite-real-${who}`,
        VITE_BRINDLE_DAEMON_URL: app(who),
        VITE_BRINDLE_DAEMON_TOKEN: process.env[`E2E_${who.toUpperCase()}_TOKEN`]!,
      },
    };
  }),
});
