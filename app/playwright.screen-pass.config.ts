/* The e2e specs over the fake daemon in Edge (WebView2's engine), for the screen pass
   (scripts/windows/screen_pass.py). Not part of npm run test:e2e. The specs that need a real tmux
   and Claude Code of their own are left out. */

import { defineConfig, devices } from "@playwright/test";
import base from "./playwright.config";

export default defineConfig({
  ...base,
  testIgnore: ["pty.e2e.ts", "scroll.e2e.ts", "terminal.e2e.ts"],
  projects: [
    {
      name: "edge",
      use: { ...devices["Desktop Chrome"], ...base.use, channel: "msedge" },
    },
  ],
});
