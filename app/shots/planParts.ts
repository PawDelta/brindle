/* A plan three people build together, over Team chat's scene (teamChat.ts): on the Board, its task window
   open ("plan-parts-board"), and a teammate being asked to take a part ("plan-parts-ask"); in #general's
   Plans panel ("plan-parts-panel"); and with nothing broken up yet ("plan-parts-none"). */

import type { AnalysisDocDetail, DaemonClient } from "../src/api/client";
import type { PlanOwnershipDTO, PlanPartDTO } from "../src/api/schema";
import type { Route } from "../src/routes";
import type { FakeDaemon } from "../src/test/fakeDaemon";
import { need, type Step } from "./sceneReady";
import { teamChatScene } from "./teamChat";

const now = Math.round(Date.now() / 1000);
const DOC = "d_search";
const JON = { id: "u_jon", name: "Jon" }, MAYA = { id: "u_maya", name: "Maya" }, DAVID = { id: "u_david", name: "David" };

const parts: PlanPartDTO[] = [
  { id: "w1", title: "Store the index in segments", state: "merged", holder: MAYA, since: now - 90_000 },
  { id: "w2", title: "Rebuild one segment at a time", state: "working", holder: JON, since: now - 7200 },
  { id: "w3", title: "Show how far a rebuild is", state: "working", holder: DAVID, since: now - 3600, can: { put_back: true, offer: true } },
  { id: "w4", title: "Warm the cache from the new index", state: "queued", holder: DAVID, since: now - 3600, after: ["w2"],
    waits_on: [{ id: "w2", holder: JON }], can: { put_back: true, offer: true } },
  { id: "w5", title: "Time a cold start in CI", state: "free", ready: true, can: { take: true } },
];

export const planPartsRoutes: Record<string, Route> = {
  "plan-parts-board": { screen: "knowledge", view: "docs", card: DOC, part: "w5" },
  "plan-parts-panel": { screen: "chat", conv: "c_general" },
  "plan-parts-ask": { screen: "knowledge", view: "docs", card: DOC, part: "w3" },
  "plan-parts-none": { screen: "knowledge", view: "docs", card: DOC, part: "none" },
};
export const planPartsScene = (scene: string) => scene in planPartsRoutes;

const shows = () => void need(document.querySelector('[data-testid="plan-parts"]'), "the plan's parts");
export const planPartsSteps: Record<string, Step> = {
  "plan-parts-board": { shows },
  "plan-parts-panel": {
    open: "Plans",
    then: () => need([...document.querySelectorAll<HTMLElement>('[data-testid="plans-panel"] button')]
      .find((button) => button.textContent?.includes("Faster cold starts")), "the plan in the Plans panel").click(),
    shows,
  },
  "plan-parts-ask": {
    open: 'css:[data-part="w3"] [data-action="ask-teammate"]',
    then: () => {
      const where = need(document.querySelector<HTMLSelectElement>('select[aria-label="Conversation to ask in"]'), "the conversation to ask in");
      where.value = "c_general";
      where.dispatchEvent(new Event("change", { bubbles: true }));
    },
    shows: () => void need(document.querySelector('[data-part="w3"] input[type="radio"]'), "the teammates to ask"),
  },
  "plan-parts-none": { shows },
};

export function preparePlanParts(data: FakeDaemon["data"]): void {
  const scene = teamChatScene();
  scene.chat.channelPlans = { c_general: [{ id: DOC, title: "Faster cold starts", stage: "building", can_open: true }] };
  Object.assign(data, scene);
}

export function installPlanParts(client: DaemonClient, scene: string): void {
  const items = scene === "plan-parts-none" ? [] : parts;
  const meta = client.meta.bind(client);
  const plan = { id: DOC, title: "Faster cold starts", kind: "plan", scope: { kind: "org", id: "o_acme", name: "Acme" }, updated_at: now - 1800,
    summary: "Rebuild the search index in pieces, so a cold start takes seconds instead of a minute and a half.", can_edit: true };
  const ownership = {
    author: MAYA, owner: MAYA, assigned: null, last_release: null, can: {},
    build: items.length ? { by: MAYA, at: now - 70_000, rev: 2, state: "building", total: 5, merged: 1 } : null,
    parts: { rev: 2, items, can: { build: items.length > 0 } },
  } as unknown as PlanOwnershipDTO;
  Object.assign(client, {
    meta: async () => ({ ...await meta(), api_version: "1.1", plan_parts: true }),
    account: async () => ({ signed_in: true, subject: DAVID.id, org_id: "o_acme", email: "david@example.com" }),
    docs: async () => ({ docs: [plan] }),
    doc: async (): Promise<AnalysisDocDetail> => ({ ...plan, files: [], mentions: [], shared_with: [],
      design: { rev: 2, ready: true, features: ["plan_parts"], reviewers: [{ sub: JON.id }], sign_offs: [{ sub: JON.id, rev: 2 }], ownership } }),
    docScopes: async () => ({ scopes: [plan.scope] }),
    sharedDesign: async () => ({ id: DOC, title: plan.title, rev: 2, me: DAVID.id, lede: plan.summary, markdown: "", state: "approved", can_comment: true,
      created_at: now - 90_000, queued: 0, session: "", sections: [], decisions: [], threads: [], split: items.map(({ id, title }) => ({ id, title })) }),
    chatMembers: async () => ({ members: [JON, MAYA].map(({ id, name }) => ({ sub: id, name, can_take_plan: true })) }),
    sharedDesignHistory: async () => ({ events: [] }),
    libraryFolders: async () => ({ scopes: [] }),
  });
}
