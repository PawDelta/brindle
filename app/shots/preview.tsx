/* The preview entry (dev only, served by `vite` at /shots/preview.html): the
   app over the fake daemon with fixtures.ts, opened on the scene the query
   names, in the theme it names. shots.mjs loads it for each scene and theme
   and screenshots the page once it marks itself ready.

     ?scene=new | session | session-review | inbox | agents ...   (default: new)
     ?theme=light | dark                                 (default: dark)
     ?renderer=dom    xterm.js's DOM renderer, not WebGL (its rows are text to read) */

import { createRoot } from "react-dom/client";
import App from "../src/App";
import { PtyViewsProvider, wsPtyView, type PtyViews } from "../src/api/ptyView";
import type { AppUpdateStatus, AppUpdates } from "../src/api/tauri";
import { THEME_KEY, applyTheme } from "../src/components/ThemeToggle";
import { ONBOARDED_KEY, markOnboarded } from "../src/api/providers";
import type { Route } from "../src/routes";
import { createAppStore } from "../src/store/store";
import { startSync } from "../src/store/sync";
import { usageScenario } from "../src/test/usage";
import { FakeDaemon, freshProviders } from "../src/test/fakeDaemon";
import { ORGS, REPO, data } from "./fixtures";
import { JOURNEY_SESSION, journeyData, startJourney } from "./journeys";
import { failSession, failedRoutes } from "./failedScenes";
import { installLibrary, libraryInbox } from "./library";
import { inboxDesignSteps, inboxMain, inboxMany, inboxNews, installInboxThreads, installThreads, prepareInboxDesign, seedDoneToday } from "./inbox";
import { installLibraryUx, libraryUxScene, playLibraryUx, prepareLibraryUx } from "./libraryUx";
import { wideCheckout, wideDiff } from "./wideDiff";
import { installProbe, probeSocket, swipe, swipeDeltas } from "./probe";
import { ChatPaneScene } from "./chatPane";
import { teamBrindleScene } from "./teamBrindle";
import { installPlanParts, planPartsRoutes, planPartsScene, planPartsSteps, preparePlanParts } from "./planParts";
import { sharedPlanScene, teamChatScene } from "./teamChat";
import { ASK, DEMO, WORKER_AFTER, stream } from "./sessionDemo";
import type { NativeDelta, NativeEvent } from "../src/screens/Session/Native/events";
import { PAUSES } from "../src/media/setup/fixtures";
import { need, press, runScene } from "./sceneReady";
import { STEPS } from "./sceneSteps";
import "../src/styles.css";

// A page that breaks still renders: the error is shown. It is never marked ready, so a capture waiting
// for html[data-ready] fails instead of saving a page that broke part way through its scene.
const broke = (text: string) => {
  const pre = document.createElement("pre");
  pre.style.cssText = "position:fixed;left:0;right:0;bottom:0;margin:0;padding:12px;background:#b4532a;color:#fff;font:13px/1.4 monospace;white-space:pre-wrap;z-index:9";
  pre.textContent = text;
  document.body.appendChild(pre);
  document.documentElement.dataset.setupError = text;
};
/* A scene whose setup could not do its job (a button or field it presses is gone) must not look like a
   good render of its parent page: it is left NOT ready, so shots.mjs (which waits for html[data-ready])
   fails for that scene, and says why on the page and in the console. */
const setupFailed = (scene: string, e: unknown) => {
  const text = `Scene "${scene}" setup failed: ${e instanceof Error ? e.message : String(e)}`;
  console.error(text);
  document.documentElement.dataset.setupError = text;
  const pre = document.createElement("pre");
  pre.style.cssText = "position:fixed;left:0;right:0;bottom:0;margin:0;padding:12px;background:#b4532a;color:#fff;font:13px/1.4 monospace;white-space:pre-wrap;z-index:9";
  pre.textContent = text;
  document.body.appendChild(pre);
};
addEventListener("error", (e) => broke(`${e.message}\n${e.error?.stack ?? ""}`));
addEventListener("unhandledrejection", (e) => broke(`unhandled rejection: ${e.reason?.stack ?? String(e.reason)}`));

const params = new URLSearchParams(location.search);
const scene = params.get("scene") ?? "new";
const theme = params.get("theme") === "light" ? "light" : "dark";
// As the person's own pick: the theme switch reads it back and keeps it applied.
localStorage.setItem(THEME_KEY, theme);
applyTheme(theme);
// An app already past its first launch (the real gate in App.tsx still runs): only the first-run walk-through starts without it.
if (scene === "flow") localStorage.removeItem(ONBOARDED_KEY);
else markOnboarded();
// No WebGL context to be had: the terminal falls back to the DOM renderer.
if (params.get("renderer") === "dom") {
  const getContext = HTMLCanvasElement.prototype.getContext;
  HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, id: string, ...rest: unknown[]) {
    return id === "webgl2" || id === "webgl" ? null : getContext.call(this, id as "2d", ...(rest as []));
  } as typeof getContext;
}

const SCENES: Record<string, Route> = {
  ...planPartsRoutes,
  "journey-agents": { screen: "agents" },
  "journey-inbox": { screen: "inbox" },
  "journey-session": JOURNEY_SESSION,
  new: { screen: "new" },
  "new-first": { screen: "new" },
  // The first run with Clone expanded; the composer with its project or CLI menu open.
  "new-first-clone": { screen: "new" },
  "new-projects": { screen: "new" },
  "new-cli": { screen: "new" },
  // A practice run under way, and finished: the session's repo is brindle's practice repo.
  practice: { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42" },
  "practice-done": { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42" },
  flow: { screen: "new" },
  "new-composer": { screen: "new" },
  "new-conflict": { screen: "new" },
  "new-codex-only": { screen: "new" },
  "new-runs-on-key": { screen: "new" },
  "new-runs-on-sub": { screen: "new" },
  "new-runs-on-none": { screen: "new" },
  inbox: { screen: "inbox" },
  chat: { screen: "inbox" },
  "chat-doc-finder": { screen: "chat", conv: "c_general" },
  "chat-doc-finder-search": { screen: "chat", conv: "c_general" },
  "chat-doc-finder-local": { screen: "chat", conv: "c_general" },
  "chat-doc-finder-picked": { screen: "chat", conv: "c_general" },
  "chat-doc-finder-empty": { screen: "chat", conv: "c_general" },
  "chat-shared-plan": { screen: "chat", conv: "c_general" },
  "chat-off": { screen: "inbox" },
  "team-brindle": { screen: "inbox" },
  "team-brindle-sam": { screen: "inbox" },
  "inbox-news": { screen: "inbox" },
  "inbox-clear": { screen: "inbox" },
  "inbox-loading": { screen: "inbox" },
  "inbox-many": { screen: "inbox" },
  "inbox-thread": { screen: "inbox" },
  "inbox-rest": { screen: "inbox" },
  "inbox-quiet": { screen: "inbox" },
  "inbox-plan": { screen: "inbox" },
  "inbox-related": { screen: "inbox" },
  "inbox-shelf": { screen: "inbox" },
  "inbox-set-aside": { screen: "inbox" },
  "inbox-set-aside-picker": { screen: "inbox" },
  "inbox-set-aside-search": { screen: "inbox" },
  "inbox-set-aside-chosen": { screen: "inbox" },
  "inbox-set-aside-nobody": { screen: "inbox" },
  "inbox-set-aside-message": { screen: "inbox" },
  "inbox-empty": { screen: "inbox" },
  "inbox-offer": { screen: "inbox" },
  "inbox-chat": { screen: "inbox" },
  // The session itself failed (its supervisor stopped with an error), and one worker that failed: failedScenes.ts.
  "session-failed": failedRoutes(REPO)["session-failed"],
  // Settings is tabs: the key and the sign-in are on Workers & providers, the health list on About.
  "settings-key": { screen: "settings", tab: "providers" },
  "settings-signin": { screen: "settings", tab: "providers" },
  "settings-login": { screen: "settings" },
  "settings-health": { screen: "settings", tab: "about" },
  "knowledge-empty": { screen: "knowledge" },
  // The Library is views picked in its sidebar: documents are on Imported, decisions on Decisions.
  "knowledge-add": { screen: "knowledge", view: "imported" },
  "account-team": { screen: "account" },
  "account-enterprise": { screen: "account" },
  agents: { screen: "agents" },
  "agents-make": { screen: "agents" },
  knowledge: { screen: "knowledge" },
  // The Library open from the foot's button: the sidebar is its navigation; then one of its Sources.
  library: { screen: "knowledge" },
  // The same Library as columns by stage (the List / Board switch, remembered).
  "library-board": { screen: "knowledge" },
  // A plan opened from the Library's list, and the same plan from a brindle:// link (the layouts must match).
  "library-plan": { screen: "knowledge" },
  "plan-link": { screen: "plan-link", link: { kind: "plan", token: "dsl_" + "Ab3_-".repeat(8) + "xyz", org: null, team: null, plan: null }, from: { screen: "inbox" } },
  "doc-link": { screen: "doc-link", link: { kind: "doc", doc: "d_cloud", org: null }, from: { screen: "inbox" } },
  "library-kept": { screen: "knowledge", view: "kept" },
  // The same kept doc open with its History, an older version picked.
  "library-kept-history": { screen: "knowledge", view: "kept" },
  // A personal plan, a draft, open over its session: e2e/flows.e2e.ts takes it through its versions.
  "plan-versions": { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42", sheet: { kind: "visual", id: "v_versions" } },
  "library-decisions": { screen: "knowledge", view: "decisions" },
  "knowledge-map": { screen: "knowledge", view: "map" },
  "knowledge-record": { screen: "knowledge", view: "decisions" },
  "knowledge-search": { screen: "knowledge", view: "decisions" },
  // Team rules with two undecided suggestions: one for a repository, one for the whole team.
  "knowledge-suggested": { screen: "knowledge", view: "rules" },
  settings: { screen: "settings" },
  // Settings › Library for the Library and sharing UX review (shots/libraryUx.ts).
  "settings-library": { screen: "settings" },
  "settings-library-servers": { screen: "settings" },
  "settings-library-locked": { screen: "settings" },
  "settings-library-admin": { screen: "settings" },
  "settings-usage": { screen: "settings", tab: "usage" },
  "settings-edit": { screen: "settings", tab: "project", repo: REPO },
  account: { screen: "account" },
  "account-free": { screen: "account" },
  "account-signed-out": { screen: "account" },
  // brindle Media (src/media): Set up, Team and a paused account, over the fake engine with its switch on.
  "media-setup": { screen: "media", view: "setup" },
  "media-team": { screen: "media", view: "team" },
  "media-pause": { screen: "media", view: "pause", item: "a6" },
  "media-accounts": { screen: "media", view: "accounts", item: "a6" },
  session: { screen: "session", root: "sup-42", repo: REPO, agent: "a7aaa807" },
  // The docked Terminal opened under the session, a shell in it printing in the 16 ANSI colours (SHELL_OUTPUT).
  terminal: { screen: "session", root: "sup-42", repo: REPO, agent: "a7aaa807" },
  "sidebar-foot-calm": { screen: "session", root: "sup-42", repo: REPO, agent: "a7aaa807" },
  "sidebar-foot-busy": { screen: "session", root: "sup-42", repo: REPO, agent: "a7aaa807" },
  "sidebar-foot-limit": { screen: "session", root: "sup-42", repo: REPO, agent: "a7aaa807" },
  "sidebar-foot-two": { screen: "session", root: "sup-42", repo: REPO, agent: "a7aaa807" },
  "sidebar-foot-unavailable": { screen: "session", root: "sup-42", repo: REPO, agent: "a7aaa807" },
  "sidebar-foot-paused": { screen: "session", root: "sup-42", repo: REPO, agent: "a7aaa807" },
  "sidebar-resize": { screen: "session", root: "sup-42", repo: REPO, agent: "a7aaa807" },
  "session-review": { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42", sheet: { kind: "review" } },
  "session-review-diff": { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42", sheet: { kind: "review" } },
  "session-review-diff-split": { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42", sheet: { kind: "review" } },
  // One scene per agent of the session: the supervisor, each worker, the reviewer, in the state its row shows.
  "agent-supervisor": { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42" },
  "agent-working": { screen: "session", root: "sup-42", repo: REPO, agent: "a7aaa807" },
  "agent-waiting": { screen: "session", root: "sup-42", repo: REPO, agent: "b31c9f02" },
  "agent-done": { screen: "session", root: "sup-42", repo: REPO, agent: "c58d1e77" },
  "agent-reviewer": { screen: "session", root: "sup-42", repo: REPO, agent: "d02f44a1" },
  "agent-failed": failedRoutes(REPO)["agent-failed"],
  "session-waiting": { screen: "session", root: "sup-42", repo: REPO, agent: "b31c9f02" },
  pty:{ screen: "session", root: "sup-42", repo: REPO, agent: "a7aaa807" },
  "session-paused": { screen: "session", root: "sup-39", repo: REPO },
  // A native session (the drawn view): paused before the sessions list says so (run-through 2's X1),
  // and its pane opened with Show raw where it can't be shown (X4).
  "session-native-paused": { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42" },
  "session-native-raw": { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42" },
  // Dev only: the lead's events arrive over time (window.demo, session-demo-capture.mjs).
  "session-native-demo": { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42" },
  "session-done": { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42" },
  // The app's own update offered (the strip on every screen), Update now under way, set aside.
  "update-inbox": { screen: "inbox" },
  "update-downloading": { screen: "inbox" },
  "update-later": { screen: "inbox" },
  "update-session": { screen: "session", root: "sup-42", repo: REPO, agent: "a7aaa807" },
  // The supervisor's message box: empty, a draft with files and an image, a long draft, a large paste
  // with its preview open, messages queued behind a working Claude, and files dragged over the session.
  "chat-empty": { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42" },
  "chat-typing": { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42" },
  "chat-long": { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42" },
  "chat-paste": { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42" },
  "chat-queued": { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42" },
  "chat-drop": { screen: "session", root: "sup-42", repo: REPO, agent: "sup-42" },
};

/* The long message of the chat scenes: 25 lines. */
const LONG_MESSAGE = [
  "Before you start milestone 4, tighten the sidebar: at 240px, 280px and 320px wide I found five problems, listed below with the fix I want for each.",
  "",
  "Problems:",
  "- The Changes row overlaps the milestone list at 240px.",
  "- The milestone list pushes the sessions out of view when the goal has more than eight rows.",
  "- The counter wraps under the title at 280px.",
  "- The resize handle is 2px tall and hard to grab.",
  "- The selected row loses its border in light mode.",
  "",
  "Fixes:",
  "- Keep the Changes row on one line at every width, and cut the branch name with an ellipsis first.",
  "- Let the milestone list scroll inside its panel, with the panel capped at 240px tall.",
  "- Put the counter on its own line when the title wraps.",
  "- Make the handle 6px tall, with the hover colour of the sidebar's border.",
  "- Give the selected row the stronger border in both modes.",
  "",
  "Rules for the workers:",
  "- One branch per fix, so I can take them one at a time.",
  "- A test for each width in Sidebar.test.tsx; the file already has a helper that sets the width.",
  "- No change to the session bar or the Inbox.",
  "- Dark and light screenshots of the sidebar at 240px, 280px and 320px with each branch.",
  "- Keep each branch under 200 changed lines.",
  "",
  "Tell me when the first branch is ready for review.",
  "If any of this clashes with milestone 3's goal panel, stop and ask me before merging either one.",
].join("\n");

/* The message box of the chat scenes, driven as a person's typing, pasting and dragging would. */
const chatEditor = () => document.querySelector<HTMLTextAreaElement>('[data-testid="chat-box"] textarea');
const chatTyped = (text: string) => {
  const el = chatEditor();
  if (!el) return;
  el.focus();
  Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set?.call(el, text);
  el.dispatchEvent(new Event("input", { bubbles: true }));
  requestAnimationFrame(() => (el.scrollTop = el.scrollHeight));
};
const carrying = (...files: File[]) => {
  const data = new DataTransfer();
  files.forEach((file) => data.items.add(file));
  return data;
};
const chatPasted = (data: DataTransfer) => chatEditor()?.dispatchEvent(new ClipboardEvent("paste", { clipboardData: data, bubbles: true, cancelable: true }));
/* A screenshot's worth of pixels: a window with a sidebar and some lines. */
const screenshot = () =>
  new Promise<File>((done) => {
    const canvas = Object.assign(document.createElement("canvas"), { width: 1440, height: 900 });
    const pen = canvas.getContext("2d")!;
    pen.fillStyle = "#0a100d";
    pen.fillRect(0, 0, 1440, 900);
    pen.fillStyle = "#121a16";
    pen.fillRect(0, 0, 360, 900);
    for (let row = 0; row < 14; row++) {
      pen.fillStyle = row % 4 === 1 ? "#34d399" : "#889a90";
      pen.fillRect(420, 70 + row * 56, 300 + ((row * 173) % 520), 16);
      pen.fillStyle = row === 5 ? "#e8875a" : "#afbfb6";
      pen.fillRect(40, 70 + row * 56, 120 + ((row * 97) % 160), 14);
    }
    canvas.toBlob((blob) => done(new File([blob!], "Screenshot.png", { type: "image/png" })), "image/png");
  });

// The end-to-end journeys (e2e/agents-journeys.e2e.ts): their own daemon, replaying what &scenario= and &transcript= name.
const journey = scene.startsWith("journey-");
const daemon = new FakeDaemon(journey ? journeyData() : structuredClone(data));
if (journey) await startJourney(daemon, { scenario: params.get("scenario"), transcript: params.get("transcript") });
if (scene === "settings-usage") {
  daemon.data.usage = usageScenario("normal");
  const agy = daemon.data.usage.providers.find((q) => q.provider === "antigravity")!;
  const now = Date.now() / 1000;
  Object.assign(agy, {
    known: true,
    updated_at: now - 35,
    windows: [
      { name: "Gemini Pro 5h", short: "Gemini Pro 5h", minutes: 300, used: 42, resets_at: now + 7200 },
      { name: "Gemini Flash wk", short: "Gemini Flash wk", minutes: 10080, used: 67, resets_at: now + 172800 },
    ],
  });
}
// Keep the common sidebar shots representative of full requests and descriptive session names.
if (scene === "session" || scene === "new") {
  const longGoal = "Update the desktop sidebar so a detailed goal stays readable beside the active session, even when the request describes several milestones, review requirements, project constraints, and the final checks needed before shipping the finished work.";
  daemon.data.sessions[0].goal = longGoal;
  daemon.data.sessions[1].name = "Investigate terminal rendering and preserve shell state across project switches and application restarts";
  daemon.data.sessions[3].name = "Prepare comprehensive release notes covering desktop improvements, command line changes, and migration guidance";
  if (daemon.data.goal) {
    daemon.data.goal.goal = longGoal;
    daemon.data.goal.note = "The latest audit found that the implementation covers the primary desktop workflow, but several details still need review: project navigation, session recovery, provider status, keyboard shortcuts, and the final checks for each milestone. Keep the full audit available while leaving enough room to see completed work and the active session tree.";
  }
}
if (scene === "new-conflict") daemon.data.sessions[0].name = "Desktop polish";
if (scene === "session-failed") failSession(daemon.data.sessions);
/* The foot and the session header's usage reading: calm (Claude's week at 41%), busy (its 5-hour window at
   98%), limit (Claude refusing work until that window resets), two (Antigravity at its limit beside it),
   unavailable (the usage read fails) and paused (calm, notifications paused). */
if (scene.startsWith("sidebar-foot-")) {
  const state = scene.slice("sidebar-foot-".length);
  const calm = state === "calm" || state === "paused";
  daemon.data.usage = usageScenario(calm ? "normal" : "several");
  const claude = daemon.data.usage.providers.find((p) => p.provider === "claude")!;
  claude.windows.find((w) => w.minutes === 10080)!.used = calm ? 41 : 88;
  if (state === "limit") Object.assign(claude, { limited: true, limited_until: claude.windows.find((w) => w.minutes === 300)!.resets_at });
  daemon.data.providers = freshProviders({ claude: { path: "/bin/claude", version: "2" }, ...(state === "two" && { antigravity: { path: "/bin/agy", version: "1" } }) });
  if (state === "unavailable") {
    const served = daemon.fetch;
    daemon.fetch = (input, init) => (new URL(String(input)).pathname.endsWith("/usage") ? Promise.resolve(new Response("{}", { status: 500 })) : served(input, init));
  }
  if (state === "paused") {
    Object.assign(daemon.data, teamChatScene());
    daemon.data.chat.state.me = { ...daemon.data.chat.state.me, pause_until: Date.now() / 1000 + 3600 };
  }
}
if (scene === "plan-versions") {
  // Others must approve it, so each step is its own press (a draft has no gate): asked for
  // approval, approved, built, then a new draft holds it.
  const at = Math.floor(Date.now() / 1000);
  const summary = "Presets per org, read at login.";
  daemon.visualRows.push({ id: "v_versions", session: "sup-42", title: "Org presets", by: "supervisor", kind: "plan", rev: 1, kept: false, unread: false, created_at: at });
  daemon.seedLive("v_versions", { summary }, { me: "person", author: "person", plan: {
    id: "v_versions", session: "sup-42", title: "Org presets", rev: 1, state: "open", markdown: "", lede: "", queued: 1, created_at: at, split: [], decisions: [], threads: [],
    sections: [{ id: "summary", title: "Summary", markdown: summary }],
    phase: "draft", version: null, versions: [{ version: null, rev: 1, state: "draft", draft: true }], needs_approvers: true,
  } });
}
if (scene === "library-kept" || scene === "library-kept-history") {
  const at = Date.now() / 1000;
  const day = 86400;
  daemon.keptVisualRows = [{ id: "k_1", title: "Release flow", from_session_name: "Ship it", repo: REPO, answer: null, kept_at: at }];
  const flow = (heading: string, steps: string[]) => `<style>
    body{background:#191b20;color:#eee;font:16px/1.6 system-ui;margin:8% auto;padding:0 8%;max-width:640px}
    small{color:#a1cbb5;letter-spacing:.12em}h1{font:36px Georgia}li{padding:16px 8px;border-top:1px solid #41454c}
    </style><small>DESKTOP RELEASE</small><h1>${heading}</h1><ol>${steps.map(step => `<li>${step}</li>`).join("")}</ol>`;
  // With a history the browser shows inert pages, which don't zoom; "library-kept" shows the frame.
  if (scene === "library-kept-history") daemon.keptVisualPages.k_1 = [
    { rev: 6, at, by: "supervisor", html: flow("Gate the release on CI", ["Build and test the release candidate.", "Tag the passing commit.", "Publish the signed installers."]) },
    { rev: 5, at: at - 5 * day, by: "Dana", html: flow("Gate the release on CI", ["Build and test the release candidate.", "Publish the signed installers."]) },
    { rev: 4, at: at - 9 * day, by: "Alex", html: null },
    { rev: 3, at: at - 11 * day, by: "Alex", html: flow("Tag the candidate first", ["Tag the release commit.", "Run CI against the tag.", "Publish when all checks pass."]) },
    { rev: 2, at: at - 13 * day, by: "supervisor", html: flow("Tag the candidate first", ["Tag the release commit.", "Publish when all checks pass."]) },
    { rev: 1, at: at - 20 * day, by: "Dana", html: flow("Manual release", ["Build the installers locally.", "Upload the release."]) },
  ];
}
if (scene === "knowledge-map") {
  // The reported 0.5.12 account has no hosted docs in any of its scopes.
  daemon.data.docScopes = [
    { kind: "user", id: "personal", name: "Personal" },
    { kind: "group", id: "t_cc0acb7c5cfb368c", name: "Founding Team" },
    { kind: "org", id: "org_6e83ecddb131dfc35d43d5a8", name: "PawDelta" },
  ];
  daemon.data.knowledgeMap = { nodes: [], edges: [] };
  daemon.data.kbDocuments = [
    { id: "local:kb:1", kind: "doc", title: "State architecture", local_path: `${REPO}/docs/architecture.md`, paths: ["docs/architecture.md"], topics: ["state"], updated_at: 1793610000 },
    { id: "local:kb:2", kind: "doc", title: "Terminal streaming", local_path: `${REPO}/docs/terminals.md`, paths: ["docs/terminals.md"], topics: ["terminals", "state"], updated_at: 1793610000 },
    { id: "local:kb:3", kind: "doc", title: "Credential storage", local_path: "/home/sam/Notes/pawdelta-design/storage.md", paths: ["/home/sam/Notes/pawdelta-design/storage.md"], topics: ["secrets"], updated_at: 1793610000 },
  ];
  daemon.data.decisions.push({ ...daemon.data.decisions[0], id: "daemon-reads", topic: "Read-only daemon access", scope: ["docs/**", "src/brindle/daemon/**"] });
}
// Resize coverage: a goal with enough rows to exercise both sidebar scrollers.
if (scene === "sidebar-resize" && daemon.data.goal?.milestones) {
  const goal = daemon.data.goal;
  const milestones = goal.milestones!;
  goal.summary = "Make the desktop sidebar work at every window size";
  goal.milestones = Array.from({ length: 15 }, (_, i) => ({
    ...milestones[i % 5],
    id: i + 1,
    position: i + 1,
    title: `Milestone ${i + 1}: verify the sidebar layout with several sessions`,
    status: i < 9 ? "passed" : i === 9 ? "running" : "pending",
    state: i < 9 ? "passed" : "not_done",
  }));
}
// First run: no project yet.
if (scene === "new-first" || scene === "new-first-clone") daemon.data.repos = [];
if (scene === "practice" || scene === "practice-done") daemon.data.repos = daemon.data.repos.map((r) => (r.repo_root === REPO ? { ...r, demo: true } : r));
if (scene === "practice-done") daemon.completeGoal("sup-42");
// Only Codex on this Mac: Claude Code neither installed nor signed in.
if (scene === "new-codex-only") daemon.data.providers = freshProviders({ codex: { path: "/opt/homebrew/bin/codex", version: "0.48.0" } });
// Where a session's lead runs: an Anthropic key only (its models In brindle), a Claude subscription plus
// that key (Claude Code stays picked), or nothing set up yet (Finish setting up). Each picked last time.
if (scene.startsWith("new-runs-on-")) {
  const who = scene.slice("new-runs-on-".length);
  daemon.data.providers = freshProviders(who === "sub" ? { claude: { path: "/opt/homebrew/bin/claude", version: "2.1.47" } } : {});
  daemon.data.nativeLeads = who === "none" ? [] : [
    { model: "anthropic/claude-opus-5-5", label: "Claude Opus 5.5", pays: "Anthropic key", profile: null },
    { model: "anthropic/claude-sonnet-5-5", label: "Claude Sonnet 5.5", pays: "Anthropic key", profile: null },
    { model: "anthropic/claude-haiku-5-5", label: "Claude Haiku 5.5", pays: "Anthropic key", profile: null },
  ];
  daemon.data.nativeLeadDefault = "anthropic/claude-sonnet-5-5";
  localStorage.setItem("brindle.supervisorCli", who === "sub" ? "claude" : "native::anthropic/claude-sonnet-5-5");
  // As the approved renders: a person early on, one project ("ledger"), no goal and nothing in the
  // Inbox; two idle sessions led on Sonnet 5.5 (none: no sessions yet).
  const ledger = "/home/sam/Projects/ledger";
  const lead = daemon.data.workspaces.find((w) => w.id === "pawdelta")!.agents![0];
  const sessions = who === "none" ? [] : [["sup-1", "Fix the failing rollup test in the monthly report"], ["sup-2", "Bump pydantic to 3.1"]];
  daemon.data.repos = [{ repo_root: ledger, name: "ledger" }];
  daemon.data.goal = null;
  daemon.data.inbox = [];
  daemon.data.sessions = sessions.map(([id, name], i) => ({
    id, workspace_id: "ledger", profile: "supervisor", status: "idle", mode: "interactive",
    created_at: Date.now() / 1000 - 3600 * (i + 1), goal: name, name,
  }));
  daemon.data.workspaces = [{
    id: "ledger", name: "ledger", branch: "main", base_branch: null, path: ledger, ahead: 0, behind: 0, dirty: 0,
    agents: sessions.map(([id]) => ({
      ...lead, id, window: `brindle:${id}`, tokens: undefined, status_since: Date.now() / 1000 - 600,
      ...(who === "key" ? { provider: "native", model: "anthropic/claude-sonnet-5-5" } : { provider: "claude", model: "claude-sonnet-5-5" }),
      model_display: "Claude Sonnet 5.5",
    })),
    review: null, review_state: null, autopilot: false, asking: null,
  }];
}
// The first-run walk-through: no project yet, only Codex on this Mac, and the folder the picker returns isn't a git repository.
if (scene === "flow") {
  daemon.data.repos = [];
  daemon.data.providers = freshProviders({ codex: { path: "/opt/homebrew/bin/codex", version: "0.48.0" } });
  daemon.notGitFolders = ["/home/sam/Notes/runbooks"];
  // As the engine's preflight answers (brindle/preflight.py): Claude Code not on PATH; Antigravity installed, not signed in.
  daemon.data.preflight = {
    claude: [{ id: "claude.install", kind: "setup" as never, label: "Install Claude Code", detail: "Claude Code (`claude`) isn't on PATH. Install: curl -fsSL https://claude.ai/install.sh | bash", done: false }],
    antigravity: [{ id: "antigravity.signin", kind: "signin", label: "Sign in to Antigravity", detail: "Antigravity isn't signed in on this Mac.", done: false }],
  };
}
if (scene === "session-review" || scene.startsWith("session-review-diff")) {
  daemon.data.sessionReview["sup-42"] = { ready: true, reasons: [], branch: "desktop/ux-revamp", base: "main", diff: "" };
  daemon.data.sessionBase["sup-42"] = { "src/session.ts": "export const ready = false;\n" };
  daemon.data.sessionFiles["sup-42"] = { "src/session.ts": "export const ready = true;\n", "src/review.ts": "export const review = 'PR';\n" };
  if (scene.startsWith("session-review-diff")) {
    // A realistic diff (shots/wideDiff.ts): the plain two-file one hides layout overlaps.
    delete daemon.data.sessionBase["sup-42"];
    daemon.data.sessionReview["sup-42"].diff = wideDiff();
    daemon.data.sessionFiles["sup-42"] = wideCheckout();
  }
  if (daemon.data.goal) {
    daemon.data.goal.goal_phase = "ready_for_pr";
    daemon.data.goal.milestones?.forEach((m) => { m.status = "passed"; m.state = "passed"; });
  }
}
if (scene === "settings-login" || scene === "settings-signin") {
  daemon.data.providers = freshProviders({
    claude: { path: "/home/u/.local/bin/claude", version: "2.1.47" },
    codex: { path: "/opt/homebrew/bin/codex", version: "0.48.0", signed_in: false },
  });
}
// Media's scenes: its switch is on in the engine and the app has remembered it.
if (scene.startsWith("media-")) {
  daemon.mediaOn = true;
  localStorage.setItem("brindle.media.on", "1");
}
// The a6 demo pause lives in the fixtures only: the live engine starts with none.
if (scene === "media-pause" || scene === "media-accounts") daemon.mediaPauses = { a6: PAUSES.a6 };
// The Library's Team rules with two undecided suggestions: one for a repository, one for the whole team.
if (scene === "knowledge-suggested") {
  Object.assign(daemon.data, teamChatScene());
  daemon.data.chat!.rules = { rules: [{ name: "team/check-inputs", text: "Validate every input at the edge of the service.", scope: { kind: "org" } }], version: 1 };
  daemon.chatSuggestions = [
    { suggestion: "sg_timeout", text: "Set a timeout on every HTTP call.", repo: "github.com/acme/search", branches: 3, people: ["Maya Chen", "Sam Ortiz"], at: Date.now() / 1000 - 3600 },
    { suggestion: "sg_names", text: "Name test files after the module they cover.", repo: null, branches: 0, people: ["Maya Chen"], at: Date.now() / 1000 - 7200 },
  ];
}

// A repo with no knowledge yet: the empty state that says how it gets there.
if (scene === "knowledge-empty") {
  daemon.data.decisions = [];
  daemon.data.kbSources = [];
}
// The free tier: signed out, with cost reports locked by the engine.
if (scene === "account-signed-out") {
  daemon.data.account = { signed_in: false };
  daemon.data.costEntitled = false;
}
// Signed in on the free plan: no entitlement to speak of, cost reports locked by the engine.
if (scene === "account-free") {
  daemon.data.account = { signed_in: true, name: "sam@example.com", plan: "free", org_id: "org_7f3a9c2e", status: "active", features: [], seats: 1, role: "owner", in_grace: false, grace_until: null, learning: false, learning_note: null };
  daemon.data.costEntitled = false;
}
// Under the team org: its plan, its seats, the orgs listed with it current.
if (scene === "account-team") {
  daemon.data.account = { ...daemon.data.account, plan: "team", org_id: "org_acme", role: "member", seats: 12, features: ["ci", "team", "federation", "org_budgets", "cost", "learning", "services", "multi_repo", "coordinator", "settings_sync", "ci_fix"], orgs: ORGS.map((o) => ({ ...o, current: o.id === "org_acme" })) };
}
// An Enterprise admin: nothing for sale at all.
if (scene === "account-enterprise") {
  daemon.data.account = { ...daemon.data.account, name: "cto@sovereign.example", plan: "enterprise", org_id: "org_sov", role: "admin", seats: 400, features: ["airgap", "audit", "managed_rollout", "cost_centers", "ci", "team", "federation", "org_budgets", "cost", "learning", "services", "multi_repo", "coordinator", "settings_sync", "ci_fix"], orgs: [{ id: "org_sov", name: "Sovereign Systems", role: "admin", plan: "enterprise", personal: false, current: true }] };
}
// The session's goal reached: Done, with its close in the sidebar and the goal panel.
if (scene === "session-done") daemon.completeGoal("sup-42");
// The message box shows only on an engine that says it takes its messages.
if (scene.startsWith("chat-")) daemon.data.meta = { ...daemon.data.meta, chat: true };
// Claude at work with two messages waiting behind it: a short one, and the long one on its one line.
if (scene === "chat-queued") {
  Object.assign(daemon.data.workspaces.flatMap((w) => w.agents ?? []).find((a) => a.id === "sup-42")!, {
    status: "processing",
    chat_queue: [
      { id: "q1", text: "When docs/readme merges, check the sidebar at 280px wide before you start milestone 4.", attachments: [] },
      { id: "q2", text: LONG_MESSAGE, attachments: [] },
    ],
  });
}
// The supervisor on a hosted model through brindle's own runner, drawn rather than in a pane.
if (scene.startsWith("session-native-")) {
  const sup = daemon.data.workspaces.flatMap((w) => w.agents ?? []).find((a) => a.id === "sup-42")!;
  Object.assign(sup, { provider: "native", surface: "native", model_display: scene === "session-native-demo" ? "Claude Sonnet 5.5" : "Claude Sonnet 4.5", route: "Bedrock us-west-2", tokens_total: 0 });
}
// The demo's worker arrives mid-run: its workspace is out of the snapshot until window.demo.startWorker().
const demoWorker = scene === "session-native-demo" ? daemon.data.workspaces.find((w) => w.id === "pawdelta/desktop-ux-revamp")! : null;
if (demoWorker) daemon.data.workspaces = daemon.data.workspaces.filter((w) => w !== demoWorker);
// The lead's events socket (the follow's WebSocket) is fed by window.demo.feed a step at a time.
const demoSockets = new Set<{ push(events: NativeEvent[], deltas: NativeDelta[]): void }>();
let demoFed = 0;
if (scene === "session-native-demo") {
  class DemoSocket {
    onopen: ((ev: unknown) => void) | null = null;
    onmessage: ((ev: { data: unknown }) => void) | null = null;
    onclose: ((ev: { code: number }) => void) | null = null;
    onerror: ((ev: unknown) => void) | null = null;
    constructor(readonly url: string) {
      demoSockets.add(this);
      queueMicrotask(() => this.onopen?.({}));
    }
    send() {
      this.push(DEMO.slice(0, demoFed), []);
    }
    push(events: NativeEvent[], deltas: NativeDelta[]) {
      this.onmessage?.({ data: JSON.stringify({ type: "agent_events", agent_id: "sup-42", events, deltas }) });
    }
    close() {
      demoSockets.delete(this);
    }
  }
  (window as unknown as { WebSocket: unknown }).WebSocket = DemoSocket;
}
// Every pane through the fake daemon's pty views: its screen, as a tmux client draws it.
let views: PtyViews | null = daemon.ptyViews();
// A browser tab: no pty view, so the raw pane can't be shown and its card says so.
if (scene === "session-native-raw") views = null;
// The worker's pane through a real tmux client on a pty, as in the app, but
// over the e2e tests' bridge (src-tauri/examples/pty_ws.rs, the same Rust
// as the shell's pty_view commands) to a private tmux server they started:
//   &bridge=ws://127.0.0.1:<port>&bridgeToken=<hex>&server=<tmux -L name or socket path>&target=<session:window>[&shell=<session:window>]
// What tmux copies lands in `window.copied`. e2e/pty.e2e.ts drives it.
// `&probe=1`: the terminal and the bridge's socket timed (probe.ts), and
// `swipe` and `swipeDeltas` on the page, for its smooth-scroll test.
if (scene === "pty") {
  const worker = daemon.data.workspaces.flatMap((w) => w.agents ?? []).find((a) => a.id === "a7aaa807")!;
  worker.window = params.get("target");
  worker.tmux_server = params.get("server");
  // The app's clipboard, as the shell holds it (pty_view_copy, pty_view_paste): `window.clipboard`, what a view's ⌘V
  // pastes, and set by each copy.
  const copied: string[] = [];
  Object.assign(window, { copied, clipboard: "" });
  const held = window as unknown as { clipboard: string };
  const probed = params.get("probe") === "1" ? probeSocket(installProbe()) : undefined;
  if (probed) Object.assign(window, { swipe, swipeDeltas });
  views = {
    status: { kind: "ready", tmux: "e2e" },
    open: wsPtyView(params.get("bridge") ?? "", params.get("bridgeToken") ?? "", probed),
    copy: async (text) => {
      held.clipboard = text;
      copied.push(text);
    },
    paste: () => Promise.resolve(held.clipboard),
    recheck() {},
  };
  // &shell=<session:window>: a shell on the same server, what the Terminal's POST /terminals/shell starts (e2e/terminal.e2e.ts).
  const shell = params.get("shell");
  if (shell) daemon.shellPanes.push({ server: params.get("server"), target: shell });
  // &chat=1: the message box under the pane, Claude Code's own prompt box cropped from it (ChatPane), as in a
  // session whose engine takes messages.
  if (params.get("chat") === "1") daemon.data.meta = { ...daemon.data.meta, chat: true };
}
// The fake daemon on the page, for e2e/flows.e2e.ts: what a view wrote to its pane (`views`), and `print` into one.
Object.assign(window, { fake: daemon });
const store = createAppStore();
/* The update scenes: the shell's app updates as a release build sees one on offer (updates.rs), its
   Update now downloading and never done, Later setting it aside. */
let appUpdates: AppUpdates | undefined;
if (scene.startsWith("update-") || scene === "sidebar-foot-busy") {
  const offered: AppUpdateStatus = {
    version: "0.2.10",
    automatic: true,
    pending: null,
    available: { version: "0.2.11", notes: "## Fixes\n- Fixes slowdowns that showed os error 35 under load.\n- Adds wait-for-room for forced starts." },
    later: scene === "update-later" || scene === "sidebar-foot-busy",
    updated: null,
    last_checked: Math.floor(Date.now() / 1000) - 120,
    checking: false,
  };
  store.dispatch({ type: "app_update", status: offered });
  appUpdates = {
    status: () => Promise.resolve(offered),
    check: () => Promise.resolve(offered),
    updateNow: (progress) => {
      progress({ kind: "downloading", downloaded: 23_400_000, total: 37_800_000 });
      return new Promise(() => {});
    },
    later: () => Promise.resolve(store.dispatch({ type: "app_update", status: { ...offered, later: true } })),
    restart: () => Promise.resolve(),
    dismiss: () => Promise.resolve(),
    watch: () => Promise.resolve(() => {}),
  };
}
// The Library's designs (shots/library.ts), two waiting on the person; the board scene opens on Board.
const libraryScene = scene === "library" || scene === "library-board" || scene === "library-plan" || scene === "doc-link" || scene === "plan-link";
if (libraryScene) {
  daemon.data.inbox = [...libraryInbox, ...daemon.data.inbox];
  localStorage.setItem("brindle.library.view", scene === "library-board" ? "board" : "list");
}
// The Inbox's frames (shots/inbox.ts): the queue, news only, all clear, loading, many items.
const inboxScene = scene.startsWith("inbox");
const setAsideScene = scene.startsWith("inbox-set-aside");
if (inboxScene) {
  if (scene === "inbox-empty" || scene === "inbox-clear") daemon.data.inbox = [];
  else if (inboxDesignSteps[scene]) prepareInboxDesign(daemon, setAsideScene, scene === "inbox-set-aside-message");
  else daemon.data.inbox = scene === "inbox-news" ? inboxNews : scene === "inbox-many" ? inboxMany : inboxMain;
  if (scene === "inbox-quiet") {
    prepareInboxDesign(daemon, false, false);
    localStorage.removeItem("brindle.inbox.chatHintDismissed");
    daemon.data.inbox = [inboxMain[0]!, { ...inboxMain[2]!, kind: "proposed_checks", reason: "Proposed checks", agent_id: "sup-0", root_id: "sup-0", detail: "Proposed checks for acme-api" } as never, ...inboxNews.slice(2)];
  }
  if (scene === "inbox-empty" && daemon.data.account?.signed_in) {
    daemon.data.account = { ...daemon.data.account, orgs: [] };
  }
  if (scene === "inbox" || scene === "inbox-quiet" || scene === "inbox-clear" || scene === "inbox-thread") seedDoneToday();
  else localStorage.removeItem("brindle.inbox.triage");
}
// Team chat (shots/teamChat.ts; app/e2e/chat.e2e.ts): a mention in #general, listed in the Inbox.
if (scene === "chat" || scene.startsWith("chat-doc-finder")) Object.assign(daemon.data, teamChatScene());
if (scene.startsWith("chat-doc-finder")) {
  const now = Date.now() / 1000;
  daemon.data.libraryDocs = [
    { doc_id: "warmup", title: "Cold-start cache warm-up", kind: "plan", summary: "A cold start spends ninety seconds filling the cache before the first request is served. This plan warms the three hottest key ranges first and lets the rest fill in the background.\n\nGoal: first request under thirty seconds, with no change to steady-state memory.", created_by: "u_maya", updated_at: now - 7200 },
    { doc_id: "release", title: "Release 0.9 checklist", kind: "plan", created_by: "u_jon", updated_at: now - 86400 },
    { doc_id: "v_budget", title: "Warm-up budget per region", kind: "design", draft: { repo: REPO, session: "sup-42" }, summary: "How many seconds of warm-up each region can spend before it starts taking traffic.", created_by: "u_david", updated_at: now - 90000 },
    { doc_id: "index", title: "Index rebuild moves to nightly", kind: "decision", created_by: "u_jon", updated_at: now - 4 * 86400 },
    { doc_id: "notes", title: "First-run screens", kind: "design", created_by: "u_maya", updated_at: now - 5 * 86400 },
  ];
  daemon.data.chat!.channelPlans = { c_general: [
    { id: "warmup", title: "Cold-start cache warm-up", stage: "in_review", can_open: true },
    { id: "release", title: "Release 0.9 checklist", stage: "approved", can_open: true },
  ] };
  daemon.data.chat!.members.c_general = [
    { sub: "u_david", name: "David", can_open_plan: true }, { sub: "u_maya", name: "Maya", can_open_plan: true },
    { sub: "u_jon", name: "Jon", can_open_plan: true },
  ];
}
// A plan's parts shared out between people (shots/planParts.ts), on the Board and in a channel's Plans panel.
if (planPartsScene(scene)) preparePlanParts(daemon.data);
// UC-92: the same organization with Team chat switched off; the daemon's cache was deleted with it.
if (scene === "chat-off") daemon.data.chat = { ...teamChatScene().chat, state: { on: false, why_off: "chat_off", link: "offline", org: "o_acme" } };
// Settings › Library (shots/libraryUx.ts): the person's Library switches, which the fake daemon doesn't serve.
if (libraryUxScene(scene)) prepareLibraryUx(daemon, scene);
const client = daemon.client();
if (scene.startsWith("chat-doc-finder")) {
  const readDoc = client.doc.bind(client);
  client.doc = async (id, ...args) => {
    const doc = await readDoc(id, ...args);
    return id === "warmup" ? { ...doc, design: { rev: 1, reviewers: [{ sub: "u_maya" }, { sub: "u_jon" }], sign_offs: [{ sub: "u_maya", rev: 1 }] } } : doc;
  };
}
if (scene === "chat-shared-plan") {
  sharedPlanScene(daemon, client);
  if (daemon.data.account?.signed_in) daemon.data.account = { ...daemon.data.account, name: "David Rivera" };
}
// The @brindle journey (shots/teamBrindle.ts; app/e2e/team-chat-brindle.e2e.ts), as David or as Sam.
if (scene === "team-brindle" || scene === "team-brindle-sam") teamBrindleScene(daemon, client, scene === "team-brindle" ? "david" : "sam");
if (libraryUxScene(scene)) installLibraryUx(client, scene);
if (libraryScene) installLibrary(client);
if (planPartsScene(scene)) installPlanParts(client, scene);
if (inboxScene) installThreads(client);
if ((inboxDesignSteps[scene] || scene === "inbox-quiet") && scene !== "inbox-empty" && !setAsideScene) installInboxThreads(client);
// Loading: the first inbox never arrives.
if (scene === "inbox-loading") Object.assign(client, { inbox: () => new Promise(() => {}) });
const sync = startSync({ client, store, connect: daemon.connect });
if (scene === "session-native-demo") {
  const setStatus = (status: string) => {
    const lead = daemon.data.workspaces.flatMap((w) => w.agents ?? []).find((a) => a.id === "sup-42")!;
    lead.status = status as typeof lead.status;
    daemon.publish("agent.status", { agent_id: "sup-42", root_id: "sup-42", payload: { status } });
  };
  Object.assign(window, {
    demo: {
      count: DEMO.length,
      events: DEMO.map((e) => ({ type: e.type, seq: e.seq })),
      workerAfter: WORKER_AFTER,
      texts: { ask: ASK },
      replyLength: (n: number) => { const e = DEMO[n - 1]; return e?.type === "assistant" ? (e.content ?? "").length : 0; },
      /* The first n events, then the first `upTo` characters of event n+1's reply streamed after them. */
      feed(n: number, upTo = 0) {
        const events = DEMO.slice(demoFed, n);
        demoFed = Math.max(demoFed, n);
        const next = DEMO[n];
        const text = upTo > 0 && next?.type === "assistant" ? next.content ?? "" : "";
        for (const s of demoSockets) s.push(events, text ? stream(text, DEMO[n - 1].seq, upTo) : []);
        const last = DEMO[demoFed - 1];
        setStatus(last && last.type !== "turn_end" ? "processing" : "idle");
        // The token count climbs with the run (about 650 a step, and a little more for each streamed reply).
        const lead = daemon.data.workspaces.flatMap((w) => w.agents ?? []).find((a) => a.id === "sup-42")!;
        lead.tokens_total = demoFed * 650 + Math.round(upTo * 1.4);
        void sync.refresh();
      },
      /* The worker's workspace joins the snapshot, as the lead's assign does. */
      async startWorker() {
        if (demoWorker && !daemon.data.workspaces.includes(demoWorker)) daemon.data.workspaces.push(demoWorker);
        await sync.refresh();
      },
    },
  });
}

// No StrictMode here: its second mount trips an xterm.js timer on the disposed
// first terminal (harmless, dev only), which the overlay above would show.
// The native folder picker, as the shell's would answer it.
const pickFolder = () => Promise.resolve("/home/sam/Notes/runbooks");
createRoot(document.getElementById("root")!).render(
  <PtyViewsProvider value={views}>
    {scene.startsWith("chat-pane")
      ? <ChatPaneScene scene={scene} theme={theme} />
      : <App store={store} client={client} refresh={sync.refresh} initialRoute={SCENES[scene] ?? SCENES.new} pickFolder={pickFolder} appUpdates={appUpdates} />}
  </PtyViewsProvider>,
);

/* Some scenes show a flow mid-way: once the screen is up, press the button
   that opens it (an inbox row's sheet, a sign-in's terminal), named by its
   text or, from "css:", a selector. */
const OPENS: Record<string, string> = {
  "agents-make": "New agent",
  "new-composer": "Options ▾",
  "new-first-clone": "Clone a repository…",
  "new-projects": 'css:button[aria-label^="Project:"]',
  "new-cli": 'css:button[aria-label^="Session runs on:"]',
  "new-runs-on-key": 'css:button[aria-label^="Session runs on:"]',
  "new-runs-on-sub": 'css:button[aria-label^="Session runs on:"]',
  "new-conflict": 'css:button[aria-label="Other ways to start"]',
  "new-codex-only": "Options ▾",
  "library-plan": 'css:li[data-doc="d_cloud"] button',
  "library-kept-history": 'css:[data-testid="kept-k_1"]',
  "session-review-diff": "Review changes →",
  "session-review-diff-split": "Review changes →",
  "update-downloading": 'css:[data-testid="app-update-now"]',
  terminal: 'css:[data-testid="terminal-toggle"]',
  "session-native-raw": 'css:[data-testid="native-header"] button[aria-label="More actions"]',
};

/* Some scenes show the flow a step further: the custom agent builder opened from Medium's list. */
/* What the terminal scene's shell prints: git, ls and a test run in the 16 ANSI colours, faint text and a 256-colour grey. */
const E = "\x1b[";
const SHELL_OUTPUT = [
  `${E}1;32m~/Projects/pawdelta${E}0m on ${E}1;35mdesktop/ux-revamp${E}0m % git status --short`,
  ` ${E}31mM${E}0m desktop/src/components/Sidebar.tsx`,
  `${E}32mA${E}0m  desktop/src/components/Sidebar.test.tsx`,
  `${E}31m??${E}0m desktop/notes.md`,
  `% git diff --stat`,
  ` desktop/src/components/Sidebar.tsx | 3 ${E}32m++${E}0m${E}31m-${E}0m`,
  `% ls`,
  `${E}1;34mdesktop${E}0m  ${E}1;34mdocs${E}0m  ${E}1;32mmake.sh${E}0m  package.json  ${E}36mlink -> docs${E}0m  ${E}33mREADME.md${E}0m`,
  `% npm test`,
  ` ${E}32m✓${E}0m src/store/overview.test.tsx ${E}90m(13 tests) 41ms${E}0m`,
  ` ${E}31m✗${E}0m src/components/Sidebar.test.tsx ${E}2m(1 failed)${E}22m`,
  ` ${E}93mwarn${E}0m ${E}38;5;244mdeprecated option --run-in-band${E}0m  ${E}95mnote${E}0m ${E}96minfo${E}0m ${E}94mhint${E}0m`,
  `% `,
].join("\r\n");

/* A goal typed into New session's box, as the person would; the menu as a mouse opened it: the press
   above is a scripted click, which the browser shows as keyboard focus (a ring on the picked row). */
const typeGoal = () => {
  const box = document.querySelector<HTMLTextAreaElement>('textarea[aria-label="What should brindle work on?"]');
  if (!box) return;
  Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set?.call(box, "Add CSV export to the invoice list. Keep the column order the PDF uses, and add a test for an empty month.");
  box.dispatchEvent(new Event("input", { bubbles: true }));
  (document.activeElement as HTMLElement | null)?.blur();
};

const THEN: Record<string, () => void> = {
  "library-kept-history": () => {
    document.querySelector<HTMLButtonElement>('[data-testid="kept-reader"] button[aria-pressed]')?.click();
    // The panel is drawn by the next frame.
    requestAnimationFrame(() => document.querySelector<HTMLButtonElement>('[data-revision="3"] button')?.click());
  },
  "new-runs-on-key": typeGoal,
  "new-runs-on-sub": typeGoal,
  terminal: () => {
    // The shell's screen, for a view that opens from now on, and printed into one already open.
    const shell = daemon.actions.filter((a) => a.kind === "shell").at(-1);
    if (!shell) return;
    daemon.data.terminals[shell.id] = { live: true, screen: SHELL_OUTPUT, cursor: [2, 12] };
    daemon.print(shell.id, `${E}2J${E}H${SHELL_OUTPUT}`);
  },
  // Its runner stops on a sign-in failure: the snapshot has it paused at once, and the sessions list is
  // read in the moment between its runner exiting and its session pausing, so it is in neither list.
  "session-native-paused": () => {
    daemon.data.workspaces.flatMap((w) => w.agents ?? []).find((a) => a.id === "sup-42")!.status = "paused";
    daemon.data.sessions = daemon.data.sessions.filter((s) => s.id !== "sup-42");
    daemon.publish("agent.status", { agent_id: "sup-42", root_id: "sup-42", payload: { status: "paused" } });
  },
  "session-native-raw": () => need([...document.querySelectorAll<HTMLElement>('[role="menuitemcheckbox"]')].find((b) => b.textContent?.trim() === "Show raw"), "menu item Show raw").click(),
  "chat-empty": () => chatEditor()?.focus(),
  "chat-queued": () => chatEditor()?.focus(),
  "chat-long": () => chatTyped(LONG_MESSAGE),
  // Two files and a screenshot from the clipboard, then two lines typed.
  "chat-typing": () =>
    void screenshot().then((shot) => {
      chatPasted(carrying(new File(["export function Sidebar() {}\n"], "Sidebar.tsx"), new File(["it('fits', () => {});\n"], "Sidebar.test.tsx"), shot));
      chatTyped("The sidebar's Changes row overlaps the milestone list at narrow widths (see the screenshot).\nKeep the row on one line and let the list scroll instead; the test file shows the widths we support.");
    }),
  // A 412-line test log pasted: over the limit, so a chip, opened to check it.
  "chat-paste": () => {
    const log = ["$ npm run test -- --run", "", "> desktop@0.6.3 test", "> vitest --run --reporter=verbose", "", " RUN  v2.1.8 ~/Projects/pawdelta/desktop", "", " ✓ src/store/overview.test.tsx (13)"];
    for (let i = log.length; i < 412; i++) log.push(`   ✓ overview > case ${i - 7} keeps its order on refresh ${5 + ((i * 7) % 19)}ms`);
    const data = new DataTransfer();
    data.setData("text/plain", log.join("\n"));
    chatPasted(data);
    chatTyped("This is the log from the run that failed on desktop/sessions. The first error is near line 180: what broke?");
    // Once the chip is drawn.
    requestAnimationFrame(() => requestAnimationFrame(() => document.querySelector<HTMLButtonElement>('[data-testid="paste-chip"] button')?.click()));
  },
  // A screenshot's thumbnail dragged over the session, not yet let go.
  "chat-drop": () =>
    void screenshot().then((shot) =>
      document.querySelector('[data-testid="terminal-surface"]')?.dispatchEvent(new DragEvent("dragenter", { dataTransfer: carrying(shot), bubbles: true, cancelable: true }))),
  // The Inbox with the comment thread open: read it and reply without leaving.
  "inbox-thread": () => {
    press("css:.iq-team-toggle");
    need(document.querySelector<HTMLElement>('[data-testid="inbox-row"][data-kind="shared_doc_comment"] [data-testid="row-summary"]'), "the comment row's summary").click();
  },
  // The PR diff in its Split layout.
  "session-review-diff-split": () => press("Split"),
};

// Ready once the first snapshot is in and the terminal has drawn its pane. A scene's setup is its entry in
// sceneSteps.ts (the page-only scenes) or in OPENS and THEN above; sceneReady.ts runs it and marks the page ready
// only once the scene's screen shows what it is named after.
void sync.idle().then(() => {
  const step = scene.startsWith("chat-doc-finder") ? {
    open: "css:[aria-label='Add to message']",
    then: () => {
      press("css:[aria-label='Link a Library document']");
      requestAnimationFrame(() => {
        const input = need(document.querySelector<HTMLInputElement>('[aria-label="Library document to link"]'), "document search");
        const search = scene === "chat-doc-finder-search" || scene === "chat-doc-finder-local" ? "warm" : scene === "chat-doc-finder-empty" ? "wram-up" : "";
        if (search) {
          Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set?.call(input, search);
          input.dispatchEvent(new Event("input", { bubbles: true }));
        }
        requestAnimationFrame(() => {
          if (scene === "chat-doc-finder-local") {
            const row = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find((el) => el.textContent?.includes("Warm-up budget"));
            need(row, "local plan row").dispatchEvent(new MouseEvent("mouseover", { bubbles: true }));
          }
          if (scene === "chat-doc-finder-picked") {
            const row = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find((el) => el.textContent?.includes("Cold-start"));
            need(row, "plan row").click();
            requestAnimationFrame(() => {
              const box = need(document.querySelector<HTMLTextAreaElement>('[data-testid="composer"] textarea'), "message box");
              Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set?.call(box, "Draft is up for the warm-up. Thoughts before Thursday?");
              box.dispatchEvent(new Event("input", { bubbles: true }));
            });
          }
        });
      });
    },
    shows: () => {
      need(document.querySelector(scene === "chat-doc-finder-picked" ? '[data-testid="library-linked"]' : '[aria-label="Find a Library document"]'), "document finder state");
      if (scene === "chat-doc-finder-picked" && !document.querySelector<HTMLTextAreaElement>('[data-testid="composer"] textarea')?.value) throw new Error("message draft was not applied");
      if (scene === "chat-doc-finder-local") need(document.querySelector('[role="option"][data-doc="v_budget"][aria-selected="true"]'), "local plan preview");
      if (scene === "chat-doc-finder-search" || scene === "chat-doc-finder-empty") {
        const input = need(document.querySelector<HTMLInputElement>('[aria-label="Library document to link"]'), "document search");
        if (input.value !== (scene === "chat-doc-finder-search" ? "warm" : "wram-up")) throw new Error("document search was not applied");
      }
    },
  } : inboxDesignSteps[scene] ?? planPartsSteps[scene] ?? STEPS[scene] ?? {};
  runScene(
    scene,
    {
      open: OPENS[scene] ?? step.open,
      then: () => {
        // What the press opened is on screen by now; what THEN asks the daemon for (a search) too, after its debounce.
        (THEN[scene] ?? step.then)?.();
        if (libraryUxScene(scene)) playLibraryUx(scene);
      },
      shows: step.shows,
    },
    document.documentElement,
    setupFailed,
    (run, ms) => void setTimeout(run, ms),
  );
});
