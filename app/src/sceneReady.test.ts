import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { runScene } from "../shots/sceneReady";
import { STEPS } from "../shots/sceneSteps";
import { failSession, failedRoutes } from "../shots/failedScenes";
import { REPO, data } from "../shots/fixtures";
import { surfaceCard } from "./screens/Session/ProviderSurface";

/* The settings-key scene's own entry (the one preview.tsx runs), over a page whose Claude Code row has a Replace
   button: a working one opens the key box, an inert one (disabled, or its handler gone) opens nothing. */
function pageWith(replace: "opens" | "inert") {
  document.body.innerHTML = '<div data-testid="provider-claude"><button aria-controls="d" aria-label="Change Claude Code"></button><button>Replace</button></div>';
  const row = document.querySelector('[data-testid="provider-claude"]')!;
  if (replace === "opens") row.querySelectorAll("button")[1].addEventListener("click", () => row.appendChild(document.createElement("input")));
}

describe("a screenshot scene's readiness", () => {
  const failures: string[] = [];
  const fail = (scene: string, e: unknown) => failures.push(`${scene}: ${(e as Error).message}`);
  beforeEach(() => {
    failures.length = 0;
    Element.prototype.scrollIntoView = () => {};
  });
  afterEach(() => {
    document.documentElement.removeAttribute("data-ready");
    document.documentElement.removeAttribute("data-setup-error");
  });

  it("settings-key stays unready when its Replace button exists but opens nothing, and is ready when the key box opens", () => {
    pageWith("inert");
    runScene("settings-key", STEPS["settings-key"], document.documentElement, fail);
    expect(document.documentElement.dataset.ready).toBeUndefined();
    expect(failures).toEqual(["settings-key: no key box opened in the Claude Code row"]);

    pageWith("opens");
    runScene("settings-key", STEPS["settings-key"], document.documentElement, fail);
    expect(document.documentElement.dataset.ready).toBe("1");
    expect(failures).toHaveLength(1);
  });

  it("session-failed is ready only on the card of a failed supervisor, not on a stopped worker's", () => {
    const card = (text: string) => (document.body.innerHTML = `<div data-testid="terminal-surface"><h2>${text}</h2></div>`);
    card("Claude Code stopped Its credentials need attention: claude auth login");
    runScene("session-failed", STEPS["session-failed"], document.documentElement, fail);
    expect(document.documentElement.dataset.ready).toBeUndefined();
    expect(failures).toHaveLength(1);

    card("The session failed Its supervisor stopped with an error.");
    runScene("session-failed", STEPS["session-failed"], document.documentElement, fail);
    expect(document.documentElement.dataset.ready).toBe("1");
    expect(failures).toHaveLength(1);
  });

  /* The scenes' own routes and fixture state (shots/failedScenes.ts, what preview.tsx runs), through the card the
     session view draws for them: session-failed is a dead supervisor, agent-failed a worker stopped on its sign-in. */
  it.each(["session-failed", "agent-failed"] as const)("%s's route and fixture draw their own failed card", (scene) => {
    const state = structuredClone(data);
    if (scene === "session-failed") failSession(state.sessions!);
    const route = failedRoutes(REPO)[scene];
    if (route.screen !== "session") throw new Error("a session route");
    const agent = route.agent ? (state.workspaces ?? []).flatMap((w) => w.agents ?? []).find((a) => a.id === route.agent) ?? null : null;
    const status = state.sessions!.find((s) => s.id === route.root)?.status;
    expect(surfaceCard(agent, undefined, status, null, null)).toMatchObject({ kind: "failed" });
    expect(status === "failed").toBe(scene === "session-failed");
    expect(Boolean(agent)).toBe(scene === "agent-failed");
  });

  it("stays unready after a page error even when the screen looks right", () => {
    pageWith("opens");
    document.documentElement.dataset.setupError = "TypeError: x is not a function";
    runScene("settings-key", STEPS["settings-key"], document.documentElement, fail);
    expect(document.documentElement.dataset.ready).toBeUndefined();
  });
});
