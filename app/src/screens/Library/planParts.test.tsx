/* A plan's parts in the two places people open a plan: the Board's task window and the Plans panel.
   The daemon is mocked at the client boundary and holds the plan, as the Library does. Asserts state and
   roles, never wording. */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { AnalysisDocDetail, DaemonClient, SharedDesign } from "../../api/client";
import { DaemonError } from "../../api/errors";
import type { PlanOwnershipDTO, PlanPartDTO, PlanPartsDTO } from "../../api/schema";
import { libraryChanged, PLAN_EVENTS_SETTLE_MS } from "../../store/libraryReader";
import { createAppStore } from "../../store/store";
import { FakeDaemon } from "../../test/fakeDaemon";
import { inTestStore } from "../../test/harness";
import { PlansPanel } from "../Chat/PlansPanel";
import { DocsView } from "../Knowledge/DocsView";

const DOC = "ad_search";
const plan = { id: DOC, title: "Rebuild search", kind: "plan", scope: { kind: "org", id: "acme" }, can_edit: true };
const channel = { conv: "c_search", type: "channel", name: "search" };
const ME = { id: "me", name: "Priya" }, SAM = { id: "sam", name: "Sam" };

const part = (id: string, more: Partial<PlanPartDTO> = {}): PlanPartDTO =>
  ({ id, title: `The ${id}`, after: [], state: "free", ready: true, waits_on: [], can: {}, ...more });
/* Sam builds the schema, which the free index waits on; the page is this person's. */
const SPLIT = [
  part("schema", { holder: SAM, since: 10, state: "working", ready: false }),
  part("index", { after: ["schema"], ready: false, waits_on: [{ id: "schema", holder: SAM }], can: { take: true } }),
  part("page", { holder: ME, since: 20, state: "working", ready: false, can: { put_back: true, offer: true } }),
];

beforeEach(() => localStorage.setItem("brindle.library.view", "board"));
afterEach(() => {
  cleanup();
  localStorage.clear();
});

function library({ items = SPLIT, features = ["plan_parts"], parts = {}, apiVersion = "1.1", planParts = true, canBuild = false, shipped = false }: { items?: PlanPartDTO[]; features?: string[]; parts?: Partial<PlanPartsDTO> | null; apiVersion?: string; planParts?: boolean; canBuild?: boolean; shipped?: boolean } = {}) {
  const server = { items };
  const block = (): PlanOwnershipDTO => ({
    author: SAM, owner: SAM, can: { build: canBuild }, moved: shipped ? { stage: "shipped", by: SAM, at: 40 } : null,
    build: { by: SAM, at: 5, rev: 4, state: "building", total: 3, merged: 0 },
    ...(parts && { parts: { rev: 4, items: server.items, can: { build: true }, ...parts } }),
  } as PlanOwnershipDTO);
  const state = { on: true, org: "acme", me: { sub: "me" }, conversations: [channel] };
  const client = new FakeDaemon({ chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [] } }).client();
  const meta = client.meta.bind(client);
  vi.spyOn(client, "meta").mockImplementation(async () => ({ ...await meta(), api_version: apiVersion, plan_parts: planParts }));
  vi.spyOn(client, "account").mockResolvedValue({ signed_in: true, subject: "me", org_id: "acme" } as Awaited<ReturnType<DaemonClient["account"]>>);
  vi.spyOn(client, "docs").mockImplementation(async () => ({ docs: [{ ...plan }] }));
  vi.spyOn(client, "doc").mockImplementation(async (): Promise<AnalysisDocDetail> => ({
    ...plan, files: [], mentions: [], shared_with: [], design: { rev: 4, features, ownership: block() },
  }));
  vi.spyOn(client, "sharedDesign").mockImplementation(async () => ({ id: DOC, title: plan.title, rev: 4, lede: "", threads: [],
    split: SPLIT.map(({ id, title }) => ({ id, title })) } as unknown as SharedDesign));
  vi.spyOn(client, "chatMembers").mockResolvedValue({ members: [{ sub: "sam", name: "Sam", can_take_part: true }] });
  const change = (id: string, more: Partial<PlanPartDTO>) => {
    server.items = server.items.map((item) => item.id === id ? { ...item, ...more } : item);
    return { ownership: block() };
  };
  const takeParts = vi.spyOn(client, "takeParts").mockImplementation(async (_doc, rev, ids) => {
    if (rev !== 4) throw new DaemonError("conflict", "a newer version", 409);
    for (const { id, holder } of server.items) if (ids ? ids.includes(id) : !holder) change(id, { holder: ME, since: 30, state: "queued", can: { put_back: true } });
    return { ownership: block() };
  });
  const buildFromBoard = vi.spyOn(client, "buildFromBoard").mockResolvedValue({ ownership: block() });
  const putBackParts = vi.spyOn(client, "putBackParts").mockImplementation(async (_doc, [id], stop) => {
    if (!stop) throw new DaemonError("task_running", "running", 409);
    return change(id, { holder: null, since: null, state: "free", can: { take: true } });
  });
  const offerParts = vi.spyOn(client, "offerParts").mockImplementation(async (_doc, [id]) => ({
    ...change(id, { state: "queued" }), client_id: "request-1", conv: channel.conv, state: "waiting",
  }));
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state });
  return { client, store, change, takeParts, putBackParts, offerParts, buildFromBoard, column: shipped ? "shipped" : "building" };
}

const found = (find: () => ParentNode, selector: string) => waitFor(() => {
  const element = find().querySelector<HTMLElement>(selector);
  if (!element) throw new Error(`no ${selector}`);
  return element;
});

type Library = ReturnType<typeof library>;
const places = {
  async board({ client, store, column }: Library) {
    render(inTestStore(<DocsView client={client} />, store));
    // Where its record puts the card: a click before that is on one about to be replaced.
    fireEvent.click(await found(() => document, `[data-column="${column}"] button[data-doc="${DOC}"]`));
    return screen.getByRole("dialog");
  },
  async panel({ client, store }: Library) {
    render(inTestStore(<PlansPanel client={client} channel={channel} messages={[{ seq: 1, library: [{ doc: DOC, access: true }] }]}
      folded={false} onClose={() => {}} navigate={() => {}} />, store));
    const panel = screen.getByTestId("plans-panel");
    fireEvent.click(await within(panel).findByRole("button", { name: new RegExp(plan.title) }));
    return panel;
  },
};
const row = (id: string) => screen.getByTestId("plan-parts").querySelector<HTMLElement>(`[data-part="${id}"]`)!;
const actions = (id: string) => [...row(id).querySelectorAll("[data-action]")].map((control) => control.getAttribute("data-action"));
const press = (id: string, action: string) => fireEvent.click(row(id).querySelector(`[data-action="${action}"]`)!);
const both = ["board", "panel"] as const;

function sendNotices({ store }: Library, ...ids: number[]) {
  act(() => {
    for (const id of ids) store.dispatch({ type: "stream", message: {
      type: "event", kind: "chat.changed", id, ts: id, repo_root: null, root_id: null,
      agent_id: null, workspace_id: null, task_id: null,
      payload: { org: "acme", what: "plan", conv: channel.conv, doc: DOC },
    } });
  });
}

const settleNotices = () => act(async () => vi.advanceTimersByTimeAsync(PLAN_EVENTS_SETTLE_MS));

it("keeps an open plan through a rate-limited read and updates it on the next change", async () => {
  const got = library();
  await places.panel(got);
  await waitFor(() => expect(actions("index")).toContain("take-part"));
  const page = row("page");
  vi.useFakeTimers();
  try {
    // A listing can finish after a new notice but before the next batch settles.
    let finish!: () => void;
    const pending = new Promise<void>((resolve) => { finish = resolve; });
    vi.mocked(got.client.docs).mockImplementationOnce(async () => {
      await pending;
      return { docs: [plan] };
    });
    await act(async () => libraryChanged());
    got.change("index", { holder: ME, state: "queued", can: {} });
    sendNotices(got, 1);
    await act(async () => finish());
    expect(row("index").dataset.holder).toBe("me");
    vi.mocked(got.client.doc).mockRejectedValueOnce(new DaemonError("rate_limited", "busy", 429));
    await settleNotices();
    expect(row("page")).toBe(page);
    expect(row("index").dataset.holder).toBe("me");
    got.change("index", { holder: SAM, since: 25, state: "queued", can: {} });
    sendNotices(got, 2);
    await settleNotices();
    expect(row("index").dataset.holder).toBe("sam");
    vi.mocked(got.client.doc).mockRejectedValueOnce(new DaemonError("forbidden", "denied", 403));
    sendNotices(got, 3);
    await settleNotices();
    expect(screen.queryByTestId("plan-parts")).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

it("refreshes an open part once for a burst of teammate changes and again after a replay gap", async () => {
  const got = library();
  await places.panel(got);
  await waitFor(() => expect(actions("index")).toContain("take-part"));
  const reads = vi.mocked(got.client.doc).mock.calls.length;
  const page = row("page");
  vi.useFakeTimers();
  try {
    got.change("index", { holder: SAM, since: 25, state: "queued", can: {} });
    sendNotices(got, 1, 2);
    await settleNotices();
    expect(row("index").dataset.holder).toBe("sam");
    expect(row("page")).toBe(page);
    expect(got.client.doc).toHaveBeenCalledTimes(reads + 1);
    got.change("index", { holder: null, state: "free", can: { take: true } });
    act(() => {
      got.store.dispatch({ type: "connection", state: "open" });
      got.store.dispatch({ type: "stream", message: { type: "resnapshot", reason: "events_lost" } });
    });
    await settleNotices();
    expect(actions("index")).toContain("take-part");
    expect(got.client.doc).toHaveBeenCalledTimes(reads + 2);
  } finally {
    vi.useRealTimers();
  }
});

it.each(both)("on the %s, shows who has each part and what it waits on, and Take it moves the part as the Library answers", async (place) => {
  const got = library();
  await places[place](got);
  await waitFor(() => expect(actions("index")).toEqual(["take-part"]));
  expect(actions("schema")).toEqual([]);
  expect(actions("page")).toEqual(["put-back", "ask-teammate"]);
  expect([row("schema").dataset.holder, row("index").dataset.holder, row("page").dataset.holder]).toEqual(["sam", undefined, "me"]);
  expect(row("index").querySelector<HTMLElement>("[data-waits-on]")!.dataset).toMatchObject({ waitsOn: "schema", waitsHolder: "sam" });
  expect(row("index").querySelector('[data-action="take-part"]')?.getAttribute("aria-describedby")).toBe("part-title-index");

  press("index", "take-part");
  await waitFor(() => expect(row("index").dataset.holder).toBe("me"));
  expect(got.takeParts).toHaveBeenCalledWith(DOC, 4, ["index"]);
  expect(actions("index")).toEqual(["put-back"]);
});

it("keeps the whole-plan Build action when the engine lacks part routes", async () => {
  const got = library({ planParts: false, canBuild: true });
  await places.panel(got);
  fireEvent.click(await found(() => screen.getByTestId("plans-panel"), '[data-action="build"]'));
  await waitFor(() => expect(got.buildFromBoard).toHaveBeenCalled());
  expect(got.takeParts).not.toHaveBeenCalled();
  expect(screen.queryByTestId("plan-parts")?.querySelector("[data-action]")).toBeNull();
});

it("says who has a part when another person took it first, beside the list as it now is", async () => {
  const got = library();
  await places.board(got);
  await waitFor(() => expect(actions("index")).toEqual(["take-part"]));
  got.takeParts.mockImplementationOnce(async () => {
    got.change("index", { holder: SAM, since: 25, state: "queued", can: {} });
    throw Object.assign(new DaemonError("part_taken", "taken", 409), { holder: SAM });
  });
  press("index", "take-part");
  await waitFor(() => expect(row("index").dataset.holder).toBe("sam"));
  const alert = within(row("index")).getByRole("alert");
  expect(alert.dataset.code).toBe("part_taken");
  expect(alert.textContent).toContain("Sam");
});

it("puts a part being worked on back only once the person says to stop its worker", async () => {
  const got = library();
  await places.board(got);
  await waitFor(() => expect(actions("page")).toContain("put-back"));
  press("page", "put-back");
  await waitFor(() => expect(actions("page")).toContain("put-back-stop"));
  expect(row("page").dataset.holder).toBe("me");
  press("page", "put-back-stop");
  await waitFor(() => expect(row("page").dataset.state).toBe("free"));
  expect(got.putBackParts).toHaveBeenLastCalledWith(DOC, ["page"], true);
});

it("offers one part to a teammate from the panel, and keeps it when the offer is refused", async () => {
  const got = library();
  vi.mocked(got.client.chatMembers).mockResolvedValue({ members: [
    { sub: "sam", name: "Sam", can_take_plan: false, can_take_part: true },
    { sub: "lee", name: "Lee", can_take_plan: true },
  ] });
  await places.panel(got);
  await waitFor(() => expect(actions("page")).toContain("ask-teammate"));
  got.offerParts.mockRejectedValueOnce(new DaemonError("unpushed", "no remote", 409));
  press("page", "ask-teammate");
  const recipients = await within(row("page")).findAllByRole("radio");
  expect(recipients.map((radio) => (radio as HTMLInputElement).value)).toEqual(["sam"]);
  fireEvent.click(recipients[0]);
  press("page", "ask-teammate-send");
  await waitFor(() => expect(within(row("page")).getByRole("alert").dataset.code).toBe("unpushed"));
  press("page", "ask-teammate-send");
  await waitFor(() => expect(row("page").dataset.state).toBe("queued"));
  expect(got.offerParts).toHaveBeenLastCalledWith(DOC, ["page"], "sam", channel.conv);
  expect(within(row("page")).queryByRole("group")).toBeNull();
});

it("keeps a part merged when the answer to an earlier offer arrives after the list showed it", async () => {
  const got = library();
  await places.panel(got);
  await waitFor(() => expect(actions("page")).toContain("ask-teammate"));
  let answer = () => {};
  got.offerParts.mockImplementationOnce((_doc, [id]) => {
    const reply = { ...got.change(id, { state: "queued" }), client_id: "request-2", conv: channel.conv, state: "waiting" as const };
    return new Promise((resolve) => { answer = () => resolve(reply); });
  });
  press("page", "ask-teammate");
  fireEvent.click(await within(row("page")).findByRole("radio"));
  press("page", "ask-teammate-send");
  await waitFor(() => expect(got.offerParts).toHaveBeenCalled());
  got.change("schema", { state: "merged" });
  act(() => libraryChanged());
  await waitFor(() => expect(row("schema").dataset.state).toBe("merged"));

  // No later read puts the list right.
  vi.spyOn(got.client, "doc").mockImplementation(() => new Promise(() => {}));
  await act(async () => answer());
  await waitFor(() => expect(row("page").querySelector<HTMLButtonElement>('[data-action="put-back"]')!.disabled).toBe(false));
  expect(row("schema").dataset.state).toBe("merged");
});

it("marks a part nobody has as ready only when the Library says it is", async () => {
  await places.board(library({ items: [part("now"), part("later", { ready: false })] }));
  await found(() => document, '[data-part="now"]');
  expect(row("now").querySelector('[data-field="part-state"]')).not.toBeNull();
  expect(row("later").querySelector('[data-field="part-state"]')).toBeNull();
});

it.each(both)("on the %s, Build takes every part nobody has", async (place) => {
  const got = library();
  const surface = await places[place](got);
  fireEvent.click(await found(() => surface, '[data-action="build"]'));
  await waitFor(() => expect(row("index").dataset.holder).toBe("me"));
  expect(got.takeParts).toHaveBeenCalledWith(DOC, 4);
  expect(row("schema").dataset.holder).toBe("sam");
});

it.each(["card", "task window"])("on the %s, Build on a shipped plan takes the parts of its newest approved version", async (where) => {
  const got = library({ shipped: true, parts: { rev: 3 }, canBuild: true, items: [part("schema", { holder: SAM, state: "merged" }), part("index")] });
  const opened = await places.board(got);
  const surface = where === "card" ? document.querySelector<HTMLElement>(`article:has([data-doc="${DOC}"])`)! : opened;
  fireEvent.click(await found(() => surface, '[data-action="build"]'));
  await waitFor(() => expect(row("index").dataset.holder).toBe("me"));
});

it.each([
  ["the plan has no parts block", { parts: null }],
  ["the Library doesn't offer parts", { features: [] }],
])("keeps today's steps when %s", async (_why, without) => {
  const dialog = await places.board(library(without));
  expect(await within(dialog).findByRole("region", { name: "Steps" })).toBeTruthy();
  expect(screen.queryByTestId("plan-parts")).toBeNull();
  expect(dialog.querySelector('[data-action="build"]')).toBeNull();
});

it("points a plan with no parts yet to where it is edited", async () => {
  const got = library({ items: [] });
  await places.board(got);
  const none = await found(() => screen.getByTestId("plan-parts"), '[data-state="no-parts"]');
  fireEvent.click(within(none).getByRole("button"));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(await screen.findByRole("button", { name: /Library/ })).toBeTruthy();
});

it("opens the plan at the part a notice is about, and leaves it closed once closed", async () => {
  const { client, store } = library();
  render(inTestStore(<DocsView client={client} card={DOC} part="index" />, store));
  await waitFor(() => expect(row("index").dataset.focused).toBe("true"));
  expect(row("schema").dataset.focused).toBeUndefined();
  fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Close task window" }));
  expect(screen.queryByRole("dialog")).toBeNull();
});
