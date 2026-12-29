/* The scenes whose setup only touches the page (no daemon data), each with what it presses, what it does
   once that is open, and the screen it must then show (shots/sceneReady.ts runs them; preview.tsx's own
   OPENS and THEN hold the rest). Settings is tabs and the Library views, routed in preview.tsx's SCENES. */

import { need, type Step } from "./sceneReady";

/* Types into a React-controlled field and tells it. */
export const typeInto = (el: HTMLInputElement | HTMLTextAreaElement, value: string) => {
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(proto, "value")?.set?.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
};

export const STEPS: Record<string, Step> = {
  "chat-shared-plan": {
    shows: () => {
      for (const [doc, state] of [["d_warm", "open"], ["d_release_notes", "open"], ["d_uploads", "open"],
        ["d_secret", "closed"], ["d_rollout", "unknown"]]) {
        need(document.querySelector(`[data-testid="chat-library-card"][data-doc="${doc}"][data-access="${state}"]`), `the ${doc} plan card`);
      }
    },
  },
  // Claude Code's row, a new key being pasted (write-only): Replace where one is stored, else Add a key.
  "settings-key": {
    open: 'css:[data-testid="provider-claude"] button[aria-controls][aria-label$=" Claude Code"]',
    then: () => {
      const row = need(document.querySelector('[data-testid="provider-claude"]'), "the Claude Code provider row");
      need([...row.querySelectorAll("button")].find((b) => /^(Add( a)? key|Replace( key)?)$/.test(b.textContent?.trim() ?? "")), "the Add a key / Replace button").click();
      row.scrollIntoView({ block: "center" });
    },
    shows: () => {
      if (!need(document.querySelector('[data-testid="provider-claude"]'), "the Claude Code provider row").querySelector("input")) throw new Error("no key box opened in the Claude Code row");
    },
  },
  // The sign-in card, up in its provider's row, brought into view.
  "settings-signin": {
    open: 'css:[data-testid="provider-codex"] button[aria-controls][aria-label$=" Codex"]',
    then: () => {
      const row = need(document.querySelector('[data-testid="provider-codex"]'), "the Codex provider row");
      need([...row.querySelectorAll("button")].find((b) => b.textContent?.trim() === "Sign in to Codex"), "Sign in to Codex").click();
      row.scrollIntoView({ block: "center" });
    },
    shows: () => void need(document.querySelector('[data-testid="provider-codex"] [data-testid="sign-in-flow"]'), "the Codex sign-in card"),
  },
  // About's engine section with Details open: the health list.
  "settings-health": {
    then: () => {
      need([...document.querySelectorAll<HTMLButtonElement>('[data-testid="engine"] button')].find((b) => b.textContent?.trim().startsWith("Details")), "the engine's Details button").click();
      need(document.getElementById("engine"), "the engine section").scrollIntoView({ block: "end" });
    },
    shows: () => void need(document.querySelector('[data-testid="engine-details"]'), "the opened health list"),
  },
  // The settings with an edit pending: the checks gained a line, workers at once went up.
  "settings-edit": {
    // A row's id is setting-<key>-<useId>, so match by its prefix.
    then: () => {
      typeInto(need(document.querySelector<HTMLTextAreaElement>('[id^="setting-checks-"]'), "the Checks box"), "npm --prefix desktop test -- --run\nnpm --prefix desktop run build\nbash desktop/scripts/smoke_bundle.sh");
      typeInto(need(document.querySelector<HTMLInputElement>('[id^="setting-max_agents-"]'), "the Workers at once field"), "6");
    },
    shows: () => {
      if (!need(document.querySelector<HTMLTextAreaElement>('[id^="setting-checks-"]'), "the Checks box").value.includes("smoke_bundle")) throw new Error("the Checks edit did not take");
      if (need(document.querySelector<HTMLInputElement>('[id^="setting-max_agents-"]'), "the Workers at once field").value !== "6") throw new Error("the Workers at once edit did not take");
      need([...document.querySelectorAll("span")].find((s) => /^2 changes/.test(s.textContent?.trim() ?? "")), "the save bar for 2 changes");
    },
  },
  // A session whose supervisor failed: the card names the failure, not a worker's stopped sign-in.
  "session-failed": {
    shows: () => {
      const card = need(document.querySelector('[data-testid="terminal-surface"]'), "the session's state card").textContent ?? "";
      if (!card.includes("Its supervisor stopped with an error")) throw new Error("the session's card does not say its supervisor failed");
    },
  },
  "knowledge-record": {
    open: "Record a decision",
    shows: () => void need(document.querySelector('[data-testid="record-form"]'), "the record form"),
  },
  // A search that finds a decision and the documents' chunks alike.
  "knowledge-search": {
    then: () => typeInto(need(document.querySelector<HTMLInputElement>('input[aria-label="Search the Library"]'), "the Library search box"), "tmux"),
    shows: () => {
      const hits = need(document.querySelector('[data-testid="hits"]'), "the document hits");
      if (hits.querySelectorAll("li").length === 0) throw new Error("the search found no document passage");
    },
  },
  "knowledge-add": {
    open: "Add folder",
    shows: () => void need(document.querySelector('form[aria-label="Add a folder"], [aria-label="Add a folder"]'), "the add-folder form"),
  },
};
