import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { runScene } from "../shots/sceneReady";
import { STEPS } from "../shots/sceneSteps";

/* The settings-key scene's own entry (the one preview.tsx runs), over a page whose Claude Code row has a Replace
   button: a working one opens the key box, an inert one (disabled, or its handler gone) opens nothing. */
function pageWith(replace: "opens" | "inert") {
  document.body.innerHTML = '<div data-testid="provider-claude"><button>Replace</button></div>';
  const row = document.querySelector('[data-testid="provider-claude"]')!;
  if (replace === "opens") row.querySelector("button")!.addEventListener("click", () => row.appendChild(document.createElement("input")));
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

  it("stays unready after a page error even when the screen looks right", () => {
    pageWith("opens");
    document.documentElement.dataset.setupError = "TypeError: x is not a function";
    runScene("settings-key", STEPS["settings-key"], document.documentElement, fail);
    expect(document.documentElement.dataset.ready).toBeUndefined();
  });
});
