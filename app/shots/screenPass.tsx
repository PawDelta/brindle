/* Dev-only (scripts/windows/screen_pass.py): the app in a browser over a real daemon, as src/main.tsx
   mounts it, with the terminal views main.tsx can't give a browser: the daemon's own WS /v1/pty_view,
   which the Windows app's shell uses too (src-tauri/src/pty_bridge.rs). The daemon's address and token
   come from VITE_BRINDLE_DAEMON_URL and _TOKEN. */

import { createRoot } from "react-dom/client";
import App from "../src/App";
import { DaemonClient } from "../src/api/client";
import type { WebSocketLike } from "../src/api/events";
import { PtyViewsProvider, wsPtyView, type PtyViews } from "../src/api/ptyView";
import { AppRoot } from "../src/components/AppRoot";
import { applyTheme, readTheme } from "../src/components/ThemeToggle";
import { createAppStore } from "../src/store/store";
import { startSync } from "../src/store/sync";
import "../src/styles.css";

const { VITE_BRINDLE_DAEMON_URL: baseUrl, VITE_BRINDLE_DAEMON_TOKEN: token } = import.meta.env;
applyTheme(readTheme());
const client = new DaemonClient({ baseUrl: baseUrl!, token: token! });
const store = createAppStore();
const sync = startSync({ client, store });

/* The daemon takes the token as a frame of its own, ahead of the view's (brindle/daemon/auth.py);
   wsPtyView's example server takes both in one. */
const connect = (url: string): WebSocketLike => {
  const ws = new WebSocket(url);
  ws.binaryType = "arraybuffer";
  const socket = ws as unknown as WebSocketLike;
  const send = socket.send.bind(socket);
  let first = true;
  socket.send = (text) => {
    if (first) send(token!);
    first = false;
    send(text);
  };
  return socket;
};
const views: PtyViews = {
  status: { kind: "ready", tmux: "daemon" },
  open: wsPtyView(`${location.origin.replace(/^http/, "ws")}/v1/pty_view`, token!, connect),
  copy: (text) => navigator.clipboard.writeText(text),
  paste: () => navigator.clipboard.readText(),
  recheck: () => {},
};

createRoot(document.getElementById("root")!).render(
  <AppRoot>
    <PtyViewsProvider value={views}>
      <App store={store} client={client} refresh={sync.refresh} />
    </PtyViewsProvider>
  </AppRoot>,
);
