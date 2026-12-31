/* Three flows in a real browser engine, over the fake daemon (shots/preview.html)
   alone: no tmux, no Claude Code, so they run in CI. The page exposes the fake
   as `window.fake`: what a pane view wrote to its pty, and `print` into a pane. */

import { expect, test, type Locator, type Page } from "@playwright/test";

const WORKER = "a7aaa807";

type Fake = { views: { pane: string | null; written: string[] }[]; print(pane: string, text: string): void };

const open = async (page: Page, scene: string) => {
  await page.addInitScript(() => {
    // A plain tab's opener (api/open.ts openExternal) is window.open: record it instead of opening a tab.
    const opened: string[] = [];
    Object.assign(window, { opened });
    window.open = (url) => (opened.push(String(url)), null);
  });
  await page.goto(`/shots/preview.html?scene=${scene}&theme=light&renderer=dom`);
  await page.waitForSelector("html[data-ready]");
};

test("sidebar keeps its goal pinned and its lists reachable when resized", async ({ page }, testInfo) => {
  await open(page, "sidebar-resize");
  const sidebar = page.getByRole("complementary", { name: "Sidebar" });
  const goal = sidebar.getByRole("region", { name: "Goal", exact: true });
  const line = goal.getByTestId("goal-line");
  const count = goal.getByTestId("goal-count");
  const bar = goal.getByRole("progressbar");
  const milestones = goal.getByTestId("goal-scroll");
  const sessions = sidebar.getByRole("navigation", { name: "Sessions", exact: true });
  const box = async (locator: Locator) => (await locator.boundingBox())!;
  // Visibility here means inside every clipping ancestor, not merely a nonzero DOM box.
  const fullyInView = async (locator: Locator) => {
    await expect(locator).toBeInViewport({ ratio: 1 });
    expect(await locator.evaluate((el) => {
      const rect = el.getBoundingClientRect();
      for (let parent = el.parentElement; parent; parent = parent.parentElement) {
        const clip = parent.getBoundingClientRect();
        const css = getComputedStyle(parent);
        if (/(auto|scroll|hidden|clip)/.test(css.overflowX) && (rect.left < clip.left - 1 || rect.right > clip.right + 1)) return false;
        if (/(auto|scroll|hidden|clip)/.test(css.overflowY) && (rect.top < clip.top - 1 || rect.bottom > clip.bottom + 1)) return false;
      }
      return true;
    })).toBe(true);
  };

  await expect(count).toHaveText("9 of 15");
  await count.click();
  await goal.getByRole("button", { name: "5 pending" }).click();
  for (const [name, width, height] of [["normal", 1440, 960], ["short", 1440, 420], ["narrow", 760, 960]] as const) {
    await page.setViewportSize({ width, height });
    // A narrow window keeps the rail alone: pressing Sessions opens its list over the page.
    if (name === "narrow") await sidebar.locator('[data-place="sessions"]').click();
    await milestones.evaluate((el) => { el.scrollTop = 0; });
    const lineHeight = await line.evaluate((el) => parseFloat(getComputedStyle(el).lineHeight));
    expect((await box(line)).height).toBeLessThanOrEqual(2 * lineHeight + 1); // the goal title clamps to two lines
    await fullyInView(line);
    await fullyInView(count);
    expect(await count.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
    await fullyInView(bar);
    const pinned = await box(goal.getByTestId("goal-header"));
    expect(await milestones.evaluate((el) => el.scrollHeight > el.clientHeight)).toBe(true);
    await milestones.evaluate((el) => { el.scrollTop = el.scrollHeight; });
    expect(await milestones.evaluate((el) => el.scrollTop)).toBeGreaterThan(0);
    await fullyInView(goal.getByTestId("milestone").last());
    expect(await box(goal.getByTestId("goal-header"))).toEqual(pinned);
    await fullyInView(line);
    await fullyInView(bar);

    await fullyInView(sessions);
    expect((await box(sessions)).height).toBeGreaterThan(30);
    await sessions.evaluate((el) => { el.scrollTop = el.scrollHeight; });
    await fullyInView(sessions.locator("button[data-row]").last());
    await fullyInView(sidebar.getByTestId("sidebar-foot"));
    await fullyInView(sidebar.getByRole("group", { name: "Sidebar foot" }));
    // Opened over the page, the list lies outside the rail on purpose: there, only its own content must fit.
    expect(await (name === "narrow" ? sidebar.getByTestId("side-panel") : sidebar).evaluate((el) => [el, ...el.querySelectorAll<HTMLElement>("*")]
      .filter((node) => node.clientWidth > 0 && getComputedStyle(node).overflowX !== "hidden")
      .filter((node) => node.scrollWidth > node.clientWidth + 1)
      .map((node) => node.className))).toEqual([]);
    await page.screenshot({ path: testInfo.outputPath(`sidebar-${name}.png`) });
  }
});

test("sidebar foot pill stays compact, and the header reads the session's usage, in calm and busy states", async ({ page }, testInfo) => {
  for (const state of ["calm", "busy"]) {
    await open(page, `sidebar-foot-${state}`);
    const foot = page.getByTestId("sidebar-foot");
    const pill = foot.getByTestId("profile-pill");
    const usage = page.getByTestId("session-bar").getByTestId("session-usage");
    const busy = state === "busy";
    await expect(pill.getByTestId("profile-name")).toBeVisible();
    await expect(foot.getByTestId("session-usage")).toHaveCount(0);
    await expect(usage.getByTestId("usage-meter").locator("span")).toHaveAttribute("style", new RegExp(`width: ${busy ? 98 : 41}%`));
    await expect(usage).toHaveAttribute("data-tone", busy ? "warn" : "ok");
    await expect(foot.getByTestId("provider-problem")).toHaveCount(0);
    await expect(foot.getByTestId("app-update-pill")).toHaveCount(0);
    await page.screenshot({ path: testInfo.outputPath(`sidebar-foot-${state}.png`) });
    // The pill and strip shrink inside even a sidebar narrower than the app's usual rail.
    await page.getByRole("complementary", { name: "Sidebar" }).evaluate((el) => { el.style.width = "190px"; });
    expect(await foot.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
    await page.getByRole("complementary", { name: "Sidebar" }).evaluate((el) => { el.style.width = ""; });
    await usage.click();
    await page.getByTestId("usage-details").click();
    await expect(page.getByRole("tab", { name: "Usage", exact: true })).toHaveAttribute("aria-selected", "true");
  }
});

test("sidebar: a deep worker tree stays inside the list, and a tall split leaves the list in reach", async ({ page }) => {
  await open(page, "sidebar-resize");
  await page.evaluate(() => {
    type Ws = { id: string; path: string; agents: { id: string; parent_id?: string | null; mode: string }[] };
    const { fake } = window as unknown as { fake: { data: { workspaces: Ws[] }; publish(kind: string, fields: object): void } };
    const home = fake.data.workspaces.find((w) => w.id === "pawdelta")!;
    const agents = Array.from({ length: 12 }, (_, i) => ({ ...home.agents[0], id: `deep${i}`, mode: "worker", parent_id: i ? `deep${i - 1}` : "sup-42" }));
    fake.data.workspaces.push({ ...home, id: "pawdelta/deep", path: `${home.path}/.brindle/worktrees/deep`, agents });
    fake.publish("agent.status", { agent_id: "not-listed-yet", payload: {} }); // the store reads the snapshot again
  });
  const sessions = page.getByRole("navigation", { name: "Sessions", exact: true });
  const deepest = sessions.locator('[data-tree-agent="deep11"]');
  await expect(deepest).toBeVisible();
  expect(await sessions.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
  expect((await deepest.boundingBox())!.width).toBeGreaterThan(100); // room for a name and a state: one more step right would leave 92

  const handle = (await page.getByTestId("split-handle").boundingBox())!;
  await page.mouse.move(handle.x + handle.width / 2, handle.y + 4);
  await page.mouse.down();
  await page.mouse.move(handle.x + handle.width / 2, 950, { steps: 4 });
  await page.mouse.up();
  await page.setViewportSize({ width: 1200, height: 480 }); // the app window's minimum height
  await expect.poll(async () => (await sessions.boundingBox())!.height).toBeGreaterThanOrEqual(70);
});

test("New Session: the project chip's menu closes on an outside click and on Esc", async ({ page }) => {
  await open(page, "new");
  await expect(page.getByRole("button", { name: "Start the demo" })).toHaveCount(0); // the offer stays hidden once decided
  const chip = page.getByRole("button", { name: /^Project:/ });
  const menu = page.getByRole("menu", { name: "Project" });

  await chip.click();
  await expect(menu.getByRole("menuitemradio", { name: /^pawdelta/ })).toHaveAttribute("aria-checked", "true");

  await page.getByRole("region", { name: "New session" }).click({ position: { x: 4, y: 4 } });
  await expect(menu).toHaveCount(0);

  await chip.click();
  await expect(menu).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(menu).toHaveCount(0);
});

test("session terminal: a paste reaches the pty, and a printed URL opens in the app's opener", async ({ page }) => {
  await open(page, "session");
  const terminal = page.getByTestId("terminal").first();
  await expect(terminal).toHaveAttribute("data-view", "live");
  const written = () => page.evaluate((pane) => (window as unknown as { fake: Fake }).fake.views.filter((v) => v.pane === pane).flatMap((v) => v.written).join(""), WORKER);

  // Pasted text goes to the pane's pty, as one paste.
  await terminal.click();
  await terminal.evaluate((el) => {
    const data = new DataTransfer();
    data.setData("text/plain", "echo pasted-from-clipboard");
    el.querySelector("textarea")!.dispatchEvent(new ClipboardEvent("paste", { clipboardData: data, bubbles: true, cancelable: true }));
  });
  await expect.poll(written).toContain("echo pasted-from-clipboard");

  // A URL the pane prints is a link: a plain click is the pane's, ⌘-click (Ctrl off a Mac) opens it.
  await page.evaluate((pane) => (window as unknown as { fake: Fake }).fake.print(pane, "\r\nsee https://example.com/pr/7 for it\r\n"), WORKER);
  const link = terminal.getByText("https://example.com/pr/7");
  await expect(link).toBeVisible();
  const mac = await page.evaluate(() => /Mac|iPhone|iPad/.test(navigator.platform));
  const opened = () => page.evaluate(() => (window as unknown as { opened: string[] }).opened);
  // By position, as a person's mouse: xterm's screen layer sits over its rows and takes
  // the mouse, and a redraw can leave a locator's span with no size at the moment it clicks.
  const box = (await link.boundingBox())!;
  const at = { x: box.x + box.width / 2, y: box.y + box.height / 2 };
  await page.mouse.click(at.x, at.y);
  expect(await opened()).toEqual([]);
  const modifier = mac ? "Meta" : "Control";
  await page.keyboard.down(modifier);
  await page.mouse.click(at.x, at.y);
  await page.keyboard.up(modifier);
  await expect.poll(opened).toEqual(["https://example.com/pr/7"]);
});

test("a kept Library visual opens large, and zooms by the host's wheel and pinch", async ({ page }) => {
  await open(page, "library-kept");
  await page.evaluate(() => {
    const w = window as unknown as { seen: number[] };
    w.seen = [];
    new MutationObserver(() => {
      const r = document.querySelector('[data-testid="kept-reader"]');
      if (r) w.seen.push(r.getBoundingClientRect().height);
    }).observe(document.body, { childList: true, subtree: true });
  });
  await page.getByTestId("kept-k_1").click();
  // Never a frame of the reader squeezed into the list's old layout: the page around it has to
  // give the room back in the same commit the reader opens (a slow CI run measured the gap).
  const seen = await page.evaluate(() => (window as unknown as { seen: number[] }).seen);
  expect(seen.length).toBeGreaterThan(0);
  expect(Math.min(...seen)).toBeGreaterThan(page.viewportSize()!.height * 0.8);
  const reader = page.getByTestId("kept-reader");
  const frame = page.getByTestId("visual-frame");
  const viewport = page.viewportSize()!;
  // Measured in the engine: the reader runs down the content area (the old one was a fixed 70vh) and
  // its frame takes what the toolbar and border leave.
  const box = (await reader.boundingBox())!;
  // Edge to edge: the reader takes the whole window (the sidebar and its folder list step aside),
  // from the viewport's left, below the logo row that shows over it, to the right and bottom, no gutter.
  await expect(page.getByRole("complementary", { name: "Sidebar" })).toBeHidden();
  expect(Math.abs(box.x)).toBeLessThanOrEqual(1);
  // (the sidebar's own Home button is hidden, so only the row over the reader counts)
  const logoRow = page.locator("button[aria-label=Home]:visible").locator("..");
  const row = (await logoRow.count()) > 0 ? await logoRow.first().boundingBox() : null;
  expect(Math.abs(box.y - (row ? row.y + row.height : 0))).toBeLessThanOrEqual(1);
  expect(Math.abs(box.x + box.width - viewport.width)).toBeLessThanOrEqual(1);
  expect(Math.abs(box.y + box.height - viewport.height)).toBeLessThanOrEqual(1);
  expect((await frame.boundingBox())!.height).toBeGreaterThan(viewport.height * 0.6);

  const zoom = async () => Number(await frame.getAttribute("data-zoom"));
  const sandbox = page.getByTestId("visual-sandbox");
  await sandbox.hover();
  await page.keyboard.down("Meta");
  await page.mouse.wheel(0, -20);
  await page.keyboard.up("Meta");
  expect(await zoom()).toBeGreaterThan(1);
  await page.getByTestId("visual-zoom-reset").click();
  await page.mouse.wheel(0, 20);
  expect(await zoom()).toBe(1);
  await reader.focus();
  await page.keyboard.press("Control+=");
  expect(await zoom()).toBe(1.25);
  // Back returns to the Kept visuals list.
  await page.getByTestId("visual-back").click();
  await expect(page.getByTestId("kept-k_1")).toBeVisible();
  await expect(reader).toHaveCount(0);
});

test("a plan's versions: a draft is asked for approval, approved and built, and a new draft pauses it until discarded", async ({ page }) => {
  await open(page, "plan-versions");
  const shown = page.getByTestId("plan-version");
  await expect(shown).toHaveAttribute("data-state", "draft");
  await expect(page.getByTestId("plan-build")).toHaveCount(0);
  await page.getByTestId("plan-ask").click();
  await expect(shown).toHaveAttribute("data-state", "asking");
  await expect(shown).toHaveAttribute("data-version", "1");
  await expect(page.getByTestId("plan-build")).toHaveCount(0);
  // Approve and Build are two presses.
  await page.getByTestId("plan-approve").click();
  await expect(shown).toHaveAttribute("data-state", "approved");
  await page.getByTestId("plan-build").click();
  await expect(shown).toHaveAttribute("data-state", "building");
  // Editing a building version starts a new draft from it, which holds it.
  await page.getByRole("radio", { name: "Editing" }).click();
  const paused = page.getByTestId("plan-paused");
  await expect(paused).toHaveAttribute("data-version", "1");
  await expect(shown).toHaveAttribute("data-state", "draft");
  // Discarding the draft resumes Version 1 at once.
  await paused.getByTestId("plan-discard-draft").click();
  await expect(paused).toHaveCount(0);
  await expect(shown).toHaveAttribute("data-state", "building");
  await expect(shown).toHaveAttribute("data-version", "1");
});

test("a long Docs list stays inside the window and scrolls to its last doc", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1280, height: 600 });
  await page.goto("/shots/visuals.html?theme=dark");
  await page.getByTestId("visuals-button").click();
  const panel = page.getByTestId("visuals-panel");
  await panel.locator('[data-testid^="visual-row-"]').first().evaluate((row) => { for (let n = 0; n < 40; n++) row.after(row.cloneNode(true)); });
  await expect(panel).toBeInViewport({ ratio: 1 });
  await panel.hover();
  await page.mouse.wheel(0, 5000);
  await expect(panel.locator('[data-testid^="visual-row-"]').last()).toBeInViewport({ ratio: 1 });
  await page.screenshot({ path: testInfo.outputPath("long-docs-list.png") });
});
