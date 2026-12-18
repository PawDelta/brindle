import { afterEach, describe, expect, it } from "vitest";
import { markReady, need } from "../shots/sceneReady";


/* A scene's setup presses a button; the page it should reach has the key box that button opens. */
const page = (opens: boolean) => {
  document.body.innerHTML = '<div data-testid="row"><button>Replace</button></div>';
  const row = document.querySelector('[data-testid="row"]')!;
  // An inert button (disabled, or its handler gone) is found and clicked, and nothing opens.
  if (opens) row.querySelector("button")!.addEventListener("click", () => row.appendChild(document.createElement("input")));
  need(row.querySelector("button"), "the Replace button").click();
  return () => void need(row.querySelector("input"), "the key box");
};

describe("a scene's readiness", () => {
  afterEach(() => {
    document.documentElement.removeAttribute("data-ready");
    document.documentElement.removeAttribute("data-setup-error");
  });

  it("stays unset when the target exists but its press did nothing, and is set when it opened what the scene names", () => {
    const failures: string[] = [];
    const fail = (scene: string, e: unknown) => failures.push(`${scene}: ${(e as Error).message}`);

    markReady("settings-key", page(false), document.documentElement, fail);
    expect(document.documentElement.dataset.ready).toBeUndefined();
    expect(failures).toEqual(["settings-key: the key box not found"]);

    markReady("settings-key", page(true), document.documentElement, fail);
    expect(document.documentElement.dataset.ready).toBe("1");
    expect(failures).toHaveLength(1);
  });

  it("stays unset after a page error even when the screen looks right", () => {
    document.documentElement.dataset.setupError = "TypeError: x is not a function";
    markReady("session", undefined, document.documentElement, () => {});
    expect(document.documentElement.dataset.ready).toBeUndefined();
  });
});
