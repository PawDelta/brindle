/* The real App on its first launch, over the fake daemon's defaults: fresh
   localStorage, a Free account, no projects. walkthrough-shots.mjs skips the
   setup, steps the walkthrough to the step it wants and screenshots it.

     ?theme=light | dark   (default: light) */
import { createRoot } from "react-dom/client";
import App from "../src/App";
import { PtyViewsProvider } from "../src/api/ptyView";
import { THEME_KEY, applyTheme } from "../src/components/ThemeToggle";
import { createAppStore } from "../src/store/store";
import { startSync } from "../src/store/sync";
import { FakeDaemon } from "../src/test/fakeDaemon";
import "../src/styles.css";

localStorage.clear();
const theme = new URLSearchParams(location.search).get("theme") === "dark" ? "dark" : "light";
localStorage.setItem(THEME_KEY, theme);
applyTheme(theme);

const daemon = new FakeDaemon();
const client = daemon.client();
const store = createAppStore();
const sync = startSync({ client, store, connect: daemon.connect });

createRoot(document.getElementById("root")!).render(
  <PtyViewsProvider value={daemon.ptyViews()}>
    <App store={store} client={client} refresh={sync.refresh} />
  </PtyViewsProvider>,
);
document.documentElement.dataset.ready = "1";
