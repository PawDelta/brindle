#!/usr/bin/env node
/* Run with node shots/chat-lag-check.mjs from app, with Playwright Chromium
   installed. Pass --channel chrome to use a local Chrome installation. */
import "../scripts/noBrowser.mjs";
import assert from "node:assert/strict";
import { fileURLToPath } from "node:url";
import { chromium } from "@playwright/test";
import { createServer } from "vite";

const app = fileURLToPath(new URL("../", import.meta.url));
// A 100-session jsdom probe took about 8 ms to commit a key and 39 ms to
// commit the new route. These provisional limits also allow browser paint
// and background events. The switch includes the destination's editor.
const KEY_MS = 150;
const SWITCH_MS = 400;
const ACTION_MS = 6_000;
const sceneSize = 100;
const first = "sup-42";
const second = "lag-1";
const editor = '[data-testid="chat-box"] textarea';
const agent = '[data-testid="agent-id"]';
const channelArg = process.argv.indexOf("--channel");
const channel = channelArg < 0 ? undefined : process.argv[channelArg + 1];

const server = await createServer({
  root: app,
  logLevel: "warn",
  server: { host: "127.0.0.1", port: 4178, open: false },
});
let browser;
const deadline = AbortSignal.timeout(55_000);

async function check() {
  await server.listen();
  deadline.throwIfAborted();
  browser = await chromium.launch({ channel, headless: true, timeout: ACTION_MS });
  deadline.throwIfAborted();
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 } });
  page.setDefaultTimeout(ACTION_MS);
  page.setDefaultNavigationTimeout(2 * ACTION_MS);
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("crash", () => errors.push("Page crashed"));
  const url = new URL("shots/preview.html?scene=chat-empty&renderer=dom", server.resolvedUrls.local[0]);
  await page.goto(url.href, { waitUntil: "domcontentloaded" });
  await page.locator(editor).waitFor();

  // Preview exposes its FakeDaemon as window.fake. Keep the first pane and
  // clone its rows and pane for the rest of the sessions in the same repo.
  await page.evaluate(({ first, sceneSize }) => {
    const daemon = window.fake;
    const workspace = daemon.data.workspaces.find((ws) => ws.agents?.some(({ id }) => id === first));
    const lead = workspace.agents.find(({ id }) => id === first);
    const session = daemon.data.sessions.find(({ id }) => id === first);
    const repo = daemon.data.repos.find(({ name }) => name === workspace.id);
    const rows = Array.from({ length: sceneSize - 1 }, (_, i) => {
      const id = `lag-${i + 1}`;
      return {
        ...workspace,
        id: `${workspace.id}/${id}`,
        path: `${repo.repo_root}/.brindle/worktrees/${id}`,
        branch: id,
        agents: [{ ...lead, id, window: `brindle:${id}`, status: i === 0 ? "idle" : "processing" }],
      };
    });
    daemon.data.repos = [repo];
    daemon.data.workspaces = [{ ...workspace, agents: [lead] }, ...rows];
    daemon.data.sessions = [session, ...rows.map((row, i) => ({
      ...session,
      id: row.agents[0].id,
      workspace_id: row.id,
      name: `Busy scene session ${i + 1}`,
      goal: null,
      created_at: session.created_at - i - 1,
      status: row.agents[0].status,
    }))];
    daemon.data.inbox = [];
    for (const row of rows) daemon.data.terminals[row.agents[0].id] = daemon.data.terminals[first];
    daemon.publish("session.changed", { repo_root: repo.repo_root });
    daemon.send({ type: "resnapshot", reason: "events_lost" });
  }, { first, sceneSize });
  await page.waitForFunction((count) => document.querySelectorAll('button[data-tree-session]').length === count, sceneSize);
  await page.evaluate(({ editor, agentSelector }) => {
    const daemon = window.fake;
    const background = daemon.data.workspaces.slice(2);
    const repo = daemon.data.repos[0].repo_root;
    const sample = { key: null, click: null, missingOnSwitch: false, events: 0, frame: 0 };
    window.chatLag = sample;
    function measure(kind, started, ready, finish = () => {}) {
      sample[kind] = null;
      function frame() {
        if (ready()) {
          // The previous frame had an opportunity to paint the committed DOM.
          requestAnimationFrame(() => {
            finish();
            sample[kind] = performance.now() - started;
          });
        } else {
          requestAnimationFrame(frame);
        }
      }
      requestAnimationFrame(frame);
    }
    window.addEventListener("keydown", (event) => {
      if (event.target.matches(editor)) measure("key", event.timeStamp, () => true);
    }, true);
    window.addEventListener("click", (event) => {
      const row = event.target.closest("button[data-tree-session]");
      if (!row) return;
      sample.missingOnSwitch = false;
      // A single React commit can replace one editor with another. Record
      // commits or frames with no editor, including before the new route shows.
      const observer = new MutationObserver(() => {
        if (!document.querySelector(editor)) sample.missingOnSwitch = true;
      });
      observer.observe(document.getElementById("root"), { childList: true, subtree: true });
      const visible = () => {
        if (!document.querySelector(editor)?.getClientRects().length) sample.missingOnSwitch = true;
      };
      measure("click", event.timeStamp, () => {
        visible();
        return document.querySelector(agentSelector)?.textContent === row.dataset.treeSession;
      }, () => {
        visible();
        observer.disconnect();
      });
    }, true);
    let last = -Infinity;
    function publish(now) {
      if (now - last >= 50) {
        last = now;
        const ws = background[sample.events++ % background.length];
        const agent = ws.agents[0];
        agent.status = agent.status === "processing" ? "waiting" : "processing";
        agent.status_since = Date.now() / 1000;
        daemon.publish("agent.status", {
          agent_id: agent.id, root_id: agent.id, workspace_id: ws.id, repo_root: repo,
          ts: agent.status_since, payload: { status: agent.status },
        });
      }
      sample.frame = requestAnimationFrame(publish);
    }
    sample.frame = requestAnimationFrame(publish);
  }, { editor, agentSelector: agent });

  const draft = page.locator(editor);
  const text = new Map([[first, ""], [second, ""]]);
  const keys = [];
  const switches = [];
  let current = first;
  const painted = async (event) => {
    const result = await page.waitForFunction((event) => window.chatLag[event] ?? false, event);
    const elapsed = await result.jsonValue();
    await result.dispose();
    return elapsed;
  };

  for (const [id, phrase] of [[first, "alpha123"], [second, "bravo456"], [first, "charlie789"], [second, "delta012"], [first, "echo"]]) {
    if (current !== id) {
      await page.locator(`button[data-tree-session="${id}"]`).click();
      switches.push(await painted("click"));
      assert.equal(await page.evaluate(() => window.chatLag.missingOnSwitch), false, `composer stayed visible while switching to ${id}`);
      assert.equal(await draft.inputValue(), text.get(id), `draft after switching to ${id}`);
      current = id;
    }
    await draft.focus();
    for (const char of phrase) {
      await page.keyboard.press(char);
      keys.push(await painted("key"));
      text.set(id, text.get(id) + char);
      assert.equal(await draft.inputValue(), text.get(id), `draft after key in ${id}`);
    }
  }
  const events = await page.evaluate(() => {
    cancelAnimationFrame(window.chatLag.frame);
    return window.chatLag.events;
  });
  const slowestKey = Math.max(...keys);
  const slowestSwitch = Math.max(...switches);
  console.log(`${sceneSize} sessions, ${events} bus events, ${keys.length} keystrokes, ${switches.length} switches`);
  console.log(`Slowest keystroke ${slowestKey.toFixed(1)} ms (budget ${KEY_MS} ms)`);
  console.log(`Slowest switch ${slowestSwitch.toFixed(1)} ms (budget ${SWITCH_MS} ms)`);
  assert.deepEqual(errors, [], "page errors");
  assert.ok(events >= 8, "the app received a steady background workload");
  assert.ok(slowestKey <= KEY_MS, "keystroke exceeded the budget");
  assert.ok(slowestSwitch <= SWITCH_MS, "switch exceeded the budget");
}

try {
  await Promise.race([
    check(),
    new Promise((_, reject) => deadline.addEventListener("abort", () => reject(new Error("Chat lag check exceeded 55 seconds")), { once: true })),
  ]);
} finally {
  try {
    await browser?.close();
  } finally {
    await server.close();
  }
}
