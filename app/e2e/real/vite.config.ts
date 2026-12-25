/* The app's own Vite config, pointed at one real brindle daemon for the Team chat browser journey
   (scripts/team_chat_browser_journey.py, playwright.real.config.ts). Development only.

   The app in a browser reaches a daemon through VITE_BRINDLE_DAEMON_URL and _TOKEN (src/main.tsx). The
   daemon refuses a request whose Origin is not the app's webview or its own TCP address
   (brindle/daemon/auth.py), and a page on Vite's port is neither. So the page talks to its own origin, and
   Vite passes /v1 (WebSockets too) on to the daemon as from the daemon's own address, which the daemon
   already accepts for pages it serves: no change to the daemon, and the token still goes on every request.

   E2E_DAEMON_URL: the daemon, e.g. http://127.0.0.1:52011. Unset, this is the app's config unchanged. */

import { mergeConfig } from "vite";
import app from "../../vite.config.ts";

const daemon = process.env.E2E_DAEMON_URL;

export default daemon
  ? mergeConfig(app, {
      cacheDir: process.env.E2E_VITE_CACHE || undefined,
      server: {
        proxy: {
          "/v1": {
            target: daemon,
            changeOrigin: true,
            ws: true,
            configure(proxy: { on: (event: string, fn: (req: { getHeader(n: string): unknown; setHeader(n: string, v: string): void }) => void) => void }) {
              const own = (req: { getHeader(n: string): unknown; setHeader(n: string, v: string): void }) => {
                if (req.getHeader("origin")) req.setHeader("origin", daemon);
              };
              proxy.on("proxyReq", own);
              proxy.on("proxyReqWs", own);
            },
          },
        },
      },
    })
  : app;
