import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { LoroDoc } from "loro-crdt";
import { sharedDesign } from "./libraryView";
import { CSRF_HEADER, webReaderClient } from "./webClient";
import { WebReader } from "./WebReader";
import type { LiveDocState } from "../api/client";

afterEach(cleanup);

const API = "/brindle/account/api";
const DOC = "doc_1";
const ME = "u_me";

/* A Library design view (docs/shared-designs-api.md), written by `author`, reviewed by Kai. */
const view = (author: string, extra: Record<string, unknown> = {}) => ({
  rev: 2, title: "Cloud workers", lede: "Why workers move.", decisions: [], threads: [], policy_reviewers: [], sign_offs: [], draft: null,
  sections: [{ id: "context", title: "Context", markdown: "Workers run on your machine." }],
  revisions: [{ rev: 1, author, source: "proposal", at: 1 }, { rev: 2, author, source: "edit", at: 2 }],
  reviewers: [{ sub: "u_kai", required: true }], can_edit: true, can_comment: true, can_suggest: true, can_sign_off: true,
  ...extra,
});

/* The website's server: answers by method and path from `at` (which a test changes, as another
   window would), and keeps every request it was sent. `draftFails`: that many draft reads fail first. */
function server(at: { design: Record<string, unknown>; draft?: Record<string, unknown>; draftFails?: number; revisions?: Record<number, Record<string, unknown>> }) {
  const sent: { method: string; url: string; init: RequestInit }[] = [];
  const fetch = async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const url = String(input), method = init.method ?? "GET";
    sent.push({ method, url, init });
    const path = url.slice(API.length).split("?")[0];
    if (path.endsWith("/design/draft") && (at.draftFails ?? 0) > 0) {
      at.draftFails!--;
      return new Response(JSON.stringify({ error: "upstream" }), { status: 502 });
    }
    if (method === "POST" && path === `/analysis-docs/${DOC}/design/revisions`) {
      const { rev, lede, sections, decisions, split, ask } = JSON.parse(String(init.body));
      if (rev !== at.design.rev) return new Response(JSON.stringify({ error: "stale" }), { status: 409 });
      at.design = { ...at.design, rev: rev + 1, lede, sections, decisions, split, ask };
      return new Response(JSON.stringify(at.design));
    }
    if (method === "POST" && path === `/analysis-docs/${DOC}/design/restore`) {
      // Into the open draft: the earlier revision's content becomes the next revision; the draft stays.
      const { rev, from_rev } = JSON.parse(String(init.body));
      if (rev !== at.design.rev) return new Response(JSON.stringify({ error: "stale", rev: at.design.rev }), { status: 409 });
      const { lede, sections, decisions, split, ask } = at.revisions![from_rev];
      at.design = { ...at.design, rev: rev + 1, lede, sections, decisions, split, ask };
      return new Response(JSON.stringify(at.design));
    }
    const revision = /\/design\/revisions\/(\d+)$/.exec(path);
    const answer = revision ? at.revisions?.[Number(revision[1])] : path.endsWith("/design/draft") ? at.draft ?? null : method !== "GET" || path === `/analysis-docs/${DOC}/design` ? at.design
      : path.endsWith("/people") ? { people: [{ id: "u_kai", display_name: "Kai", email: "kai@x.io", teams: [{ id: "platform", name: "Platform" }] }] }
        : path.endsWith("/members") ? { members: [] }
        : path.endsWith("/design/share-link") ? { link: { url: "https://plans.pawdelta.com/b/dsl_one", access: "anyone", permission: "comment" } }
        : path === `/analysis-docs/${DOC}` ? { scope: { kind: "user", id: "u_sam" }, scopes: [{ kind: "group", id: "platform", access: "comment" }, { kind: "user", id: "u_kai" }] } : null;
    return new Response(JSON.stringify(answer ?? { error: "not_found" }), { status: answer ? 200 : 404 });
  };
  return { sent, fetch: fetch as typeof globalThis.fetch };
}

it("sends a review write to its Library route with the sign-in cookie and the site's CSRF token", async () => {
  const site = server({ design: view("u_sam") });
  const client = webReaderClient({ api: API, csrf: "tok_1", me: ME, org: "org_1", fetch: site.fetch }, DOC);

  const shown = await client.writeSharedDesign(DOC, "comments", { rev: 2, anchor: { kind: "section", section: "context" }, text: "Why here?", client_id: "c1", repo: "/r" });

  const write = site.sent.find((r) => r.method === "POST")!;
  expect(write.url).toBe(`${API}/analysis-docs/${DOC}/design/comments`);
  expect(write.init.credentials).toBe("include");
  expect((write.init.headers as Record<string, string>)[CSRF_HEADER]).toBe("tok_1");
  // The reader's delivery id is the Library's idempotency key; nothing local goes up.
  expect(JSON.parse(write.init.body as string)).toEqual({ rev: 2, anchor: { kind: "section", section: "context" }, text: "Why here?", idempotency_key: "c1" });
  expect(shown.rev).toBe(2);
});

it("shows the approval number and a reviewer's post-approval request in the website history", async () => {
  const signedThenAsked = view("u_sam", {
    revisions: [{ rev: 1, author: "u_sam", source: "proposal", at: 1 }, { rev: 2, author: "u_sam", source: "freeze", at: 2 }],
    sign_offs: [{ sub: "u_kai", rev: 2, at: 10 }],
    threads: [
      { id: 7, kind: "comment", status: "open", author: "u_kai", text: "Not yet", at: 20, rev: 2, anchor: { kind: "section", section: "lede" } },
      { id: 8, kind: "comment", status: "open", author: "u_other", text: "A comment", at: 21, rev: 2, anchor: { kind: "section", section: "lede" } },
    ],
  });

  const gate = sharedDesign(DOC, signedThenAsked, ME).gate!;

  expect(gate.state).toBe("changes_requested");
  expect(gate.reviewers?.find((r) => r.sub === "u_kai")?.status).toBe("changes_requested");
  const next = { ...signedThenAsked, rev: 3, revisions: [
    ...signedThenAsked.revisions, { rev: 3, author: "u_sam", source: "freeze", at: 30 },
  ] };
  const reopened = sharedDesign(DOC, next, ME);
  expect(reopened.gate).toMatchObject({ state: "waiting", signed: 0, waiting_on: ["u_kai"] });
  expect(reopened.threads).toContainEqual(expect.objectContaining({ id: 7, rev: 2, status: "open" }));
  const feedback = { id: 9, kind: "comment", status: "open", author: "u_kai", at: 40, anchor: { kind: "section", section: "lede" } };
  const updated = { ...next, threads: [...next.threads, { ...feedback, rev: 3 }] };
  expect(sharedDesign(DOC, updated, ME).gate?.state).toBe("changes_requested");
  // Older Library views can omit the thread revision.
  expect(sharedDesign(DOC, { ...next, threads: [feedback] }, ME).gate?.state).toBe("changes_requested");

  const sections = Array.from({ length: 18 }, (_, i) => ({ id: `section-${i}`, title: `Section ${i}`, markdown: `Text ${i}` }));
  const site = server({ design: {
    ...next, rev: 7, sections, reviewers: [], draft: { frozen: 7 }, latest_version: 6,
    change_requests: [{ thread: 7, rev: 2, by: "u_kai", at: 20 }],
    revisions: [...signedThenAsked.revisions, { rev: 7, author: "u_sam", source: "freeze", at: 30 }],
    versions: [{ version: 1, rev: 2, state: "withdrawn" }, { version: 5, rev: 7, state: "withdrawn" },
      { version: 6, rev: 7, state: "asking" }],
  }, draft: frozenDraft(7, sections[0].markdown) });
  const client = webReaderClient({ api: API, csrf: "tok_1", me: ME, fetch: site.fetch }, DOC);
  const { events } = await client.sharedDesignHistory(DOC);
  expect(events.filter((e) => e.kind === "changes" || e.kind === "freeze")).toMatchObject([
    { kind: "freeze", actor: "u_sam", at: 30, rev: 7, version: 6 },
    { kind: "changes", actor: "u_kai", at: 20, rev: 2 },
    { kind: "freeze", actor: "u_sam", at: 2, rev: 2, version: 1 },
  ]);
  const states: LiveDocState[] = [];
  const review = client.liveReview(DOC, { onState: (state) => states.push(state) });
  try {
    await waitFor(() => expect(states.at(-1)?.version).toMatchObject({ id: 7, approvalNumber: 6 }));
  } finally {
    review.close();
  }
});

it("uses the Library's action order for change requests and sign-offs made in the same second", () => {
  const sameSecond = view(ME, {
    reviewers: [{ sub: "u_kai", required: false }],
    sign_offs: [{ sub: "u_kai", rev: 2, at: 20 }],
    threads: [{ id: 7, kind: "comment", request: true, status: "open", author: "u_kai", text: "Cover rollback.",
      at: 20, rev: 2, anchor: { kind: "section", section: "lede" } }],
  });

  const requestAfterSignOff = sharedDesign(DOC, { ...sameSecond, active_change_requests: [7] }, ME);
  const signOffAfterRequest = sharedDesign(DOC, { ...sameSecond, active_change_requests: [] }, ME);
  expect(requestAfterSignOff.gate?.change_request_threads).toEqual([7]);
  expect(signOffAfterRequest.gate?.change_request_threads).toEqual([]);
  expect(sharedDesign(DOC, sameSecond, ME).gate?.change_request_threads).toEqual([7]);
});

it("lists a change request in the website history from the Library's durable events after it was resolved and approved over", async () => {
  const resolved = view("u_sam", {
    reviewers: [{ sub: "u_kai", required: true }],
    sign_offs: [{ sub: "u_kai", rev: 2, at: 30 }],
    threads: [{ id: 7, kind: "comment", status: "resolved", author: "u_kai", text: "Not yet", at: 20, rev: 1, anchor: { kind: "section", section: "lede" } }],
    change_requests: [{ rev: 1, by: "u_kai", at: 20, thread: 7 }],
  });
  const site = server({ design: resolved });
  const client = webReaderClient({ api: API, csrf: "tok_1", me: ME, fetch: site.fetch }, DOC);
  const { events } = await client.sharedDesignHistory(DOC);
  expect(sharedDesign(DOC, resolved, ME).gate!.state).toBe("ready");
  expect(events.filter((e) => e.kind === "changes")).toMatchObject([{ id: "changes:7", actor: "u_kai", at: 20, rev: 1 }]);
});

it("returns comparison offsets that select the changed word after a non-BMP character", async () => {
  const old = view("u_sam", { sections: [{ id: "context", title: "Context", markdown: "🦊 Use direct delivery." }] });
  const current = view("u_sam", { sections: [{ id: "context", title: "Context", markdown: "🦊 Use queued delivery." }] });
  const site = server({ design: current, revisions: { 1: old, 2: current } });
  const client = webReaderClient({ api: API, csrf: "tok_1", me: ME, fetch: site.fetch }, DOC);
  const comparison = await client.sharedDesignRevisionChanges(DOC, 2);
  const passage = comparison.changes.find((change) => change.section === "context")!;
  const [span] = passage.spans;
  expect(Array.from(passage.before!.markdown).slice(span.before_start, span.before_end).join("")).toBe("direct");
  expect(Array.from(passage.after!.markdown).slice(span.start, span.end).join("")).toBe("queued");
});

it("compares with the revision asked for, and refuses one it can't use as the daemon does", async () => {
  // The same revisions and answers as tests/test_shared_reader.py: the Library kept no revision 3.
  const texts: Record<number, string> = { 1: "First passage.", 2: "Second passage.", 4: "Fourth passage." };
  const revisions = Object.fromEntries(Object.entries(texts).map(([rev, markdown]) =>
    [rev, view("u_sam", { rev: Number(rev), sections: [{ id: "context", title: "Context", markdown }] })]));
  const design = { ...revisions[4], revisions: Object.keys(texts).map((rev) => ({ rev: Number(rev), author: "u_sam", source: "edit", at: Number(rev) })) };
  const site = server({ design, revisions });
  const client = webReaderClient({ api: API, csrf: "tok_1", me: ME, fetch: site.fetch }, DOC);

  const before = await client.sharedDesignRevisionChanges(DOC, 4);
  expect(before.previous?.rev).toBe(2);
  expect(await client.sharedDesignRevisionChanges(DOC, 4, undefined, 2)).toEqual(before);
  const chosen = await client.sharedDesignRevisionChanges(DOC, 4, undefined, 1);
  expect([chosen.revision.rev, chosen.previous?.rev]).toEqual([4, 1]);
  expect(chosen.changes[0].before?.markdown).toBe("First passage.");

  site.sent.length = 0;
  for (const [against, status] of [[null, 400], [NaN, 400], [0, 400], [1.5, 400], [2 ** 53, 400], [2, 400], [4, 400],
    [3, 404], [999, 404], [Number.MAX_SAFE_INTEGER, 404]] as [number, number][]) {
    await expect(client.sharedDesignRevisionChanges(DOC, 2, undefined, against), String(against)).rejects.toMatchObject({ status });
  }
  await expect(client.sharedDesignRevisionChanges(DOC, 3, undefined, 4)).rejects.toMatchObject({ status: 404 });
  expect(site.sent.some(({ url }) => url.includes("/design/revisions/"))).toBe(false);      // refused from the list alone
  await expect(client.sharedDesignRevisionChanges(DOC, 3, undefined, 1)).rejects.toMatchObject({ status: 404 });
});

it("asks for the revision and the baseline named for it at the same time", async () => {
  const site = server({ design: view("u_sam"), revisions: { 1: view("u_sam", { rev: 1 }), 2: view("u_sam") } });
  const asked: string[] = [];
  let answer!: () => void;
  const held = new Promise<void>((resolve) => { answer = resolve; });
  const fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const revision = /\/design\/revisions\/(\d+)$/.exec(String(input));
    if (revision) { asked.push(revision[1]); await held; }
    return site.fetch(input, init);
  }) as typeof globalThis.fetch;
  const client = webReaderClient({ api: API, csrf: "tok_1", me: ME, fetch }, DOC);

  const comparing = client.sharedDesignRevisionChanges(DOC, 2, undefined, 1);
  await waitFor(() => expect([...asked].sort()).toEqual(["1", "2"]));      // neither has been answered
  answer();
  const { revision, previous } = await comparing;
  expect([revision.rev, previous?.rev]).toEqual([2, 1]);
});

it("restores immutable Library content as a new revision and rejects a viewer, a draft or a stale head", async () => {
  const split = [{ id: "work", title: "Delivery", files: ["src/deliver.py"] }];
  const old = view("u_sam", { lede: "  The earlier proposal.  ", split });
  const at = { design: view("u_sam"), revisions: { 1: old } };
  const site = server(at);
  const client = webReaderClient({ api: API, csrf: "tok_1", me: ME, fetch: site.fetch }, DOC);

  for (const [fields, code] of [
    [{ can_edit: false }, "forbidden"],
    [{ draft: { base_rev: 2, frozen: 2 } }, "frozen"],
    [{ draft: { base_rev: 2, frozen: null } }, "live_draft"],
    [{ rev: 3 }, "stale"],
  ] as const) {
    at.design = view("u_sam", fields);
    await expect(client.restoreSharedDesign(DOC, 2, 1)).rejects.toMatchObject({ code });
  }
  expect(site.sent.some(({ method }) => method === "POST")).toBe(false);

  at.design = view("u_sam");
  const restored = await client.restoreSharedDesign(DOC, 2, 1);
  expect(restored.rev).toBe(3);
  expect(at.design).toMatchObject({ lede: old.lede, sections: old.sections, split });
});

it("restores into an open live draft through POST /restore only when the Library offers live_restore", async () => {
  const old = view("u_sam", { lede: "The earlier proposal." });
  const draft = { base_rev: 2, frozen: null };
  const at = { design: view("u_sam", { draft }), revisions: { 1: old } };
  const site = server(at);
  const client = webReaderClient({ api: API, csrf: "tok_1", me: ME, fetch: site.fetch }, DOC);
  const restores = () => site.sent.filter(({ method, url }) => method === "POST" && url.endsWith("/design/restore"));

  // An older Library has a draft and no live_restore: refused, nothing sent.
  await expect(client.restoreSharedDesign(DOC, 2, 1)).rejects.toMatchObject({ code: "live_draft" });
  expect(site.sent.some(({ method }) => method === "POST")).toBe(false);
  // A frozen version stays refused even when it is offered.
  at.design = view("u_sam", { draft: { base_rev: 2, frozen: 2 }, features: ["live_restore"] });
  await expect(client.restoreSharedDesign(DOC, 2, 1)).rejects.toMatchObject({ code: "frozen" });

  at.design = view("u_sam", { draft, features: ["live_restore"] });
  const restored = await client.restoreSharedDesign(DOC, 2, 1);
  expect(restored.rev).toBe(3);
  expect(JSON.parse(String(restores()[0].init.body))).toEqual({ rev: 2, from_rev: 1 });
  expect(site.sent.some(({ method, url }) => method === "POST" && url.endsWith("/design/revisions"))).toBe(false);
  expect(at.design).toMatchObject({ lede: old.lede, draft });
});

it("reads a 409 stale from POST /restore as a stale error, and a second restore on the reread head goes through", async () => {
  const at = { design: view("u_sam", { draft: { base_rev: 2, frozen: null }, features: ["live_restore"] }), revisions: { 1: view("u_sam") } };
  const site = server(at);
  // Another window moves the head after this one read it: the restore call itself answers stale.
  let first = true;
  const moving = (async (input: RequestInfo | URL, init?: RequestInit) => {
    if (first && String(input).endsWith("/design/restore")) { first = false; at.design = { ...at.design, rev: 3 }; }
    return site.fetch(input, init);
  }) as typeof globalThis.fetch;
  const client = webReaderClient({ api: API, csrf: "tok_1", me: ME, fetch: moving }, DOC);
  await expect(client.restoreSharedDesign(DOC, 2, 1)).rejects.toMatchObject({ code: "stale", status: 409 });
  // Read again (rev 3), the person tries once more.
  expect((await client.restoreSharedDesign(DOC, 3, 1)).rev).toBe(4);
});

it("offers the author's app-only action as a brindle://doc link, in the bar and in the Viewing menu", async () => {
  const site = server({ design: view(ME) });
  const opened: string[] = [];
  render(<WebReader doc={DOC} org="org_1" me={ME} api={API} csrf="tok_1" back="/brindle/account/docs" fetch={site.fetch} open={(url) => opened.push(url)} />);

  // Build is the app's: in its place, the doc opens in brindle.
  fireEvent.click(await screen.findByTestId("plan-open-in-app"));
  expect(screen.queryByTestId("plan-build")).toBeNull();
  // The reader's Viewing menu opens it there too.
  fireEvent.click(screen.getByRole("button", { name: /Viewing/ }));
  fireEvent.click(await screen.findByTestId("doc-open-in-app"));
  expect(opened).toEqual([`brindle://doc/${DOC}?org=org_1`, `brindle://doc/${DOC}?org=org_1`]);
  await act(async () => {});
});

it("keeps website mentions and review writes between people and opens the app to ask brindle", async () => {
  const site = server({ design: view(ME, {
    threads: [{ id: 7, kind: "comment", status: "open", author: "u_kai", text: "Check rollback.",
      at: 20, rev: 2, anchor: { kind: "section", section: "lede" } }],
  }) });
  const opened: string[] = [];
  render(<WebReader doc={DOC} org="org_1" me={ME} api={API} csrf="tok_1" back="/brindle/account/docs" fetch={site.fetch} open={(url) => opened.push(url)} />);

  const passage = (await screen.findByText("Workers run on your machine.")).firstChild!;
  const range = document.createRange();
  range.setStart(passage, 0);
  range.setEnd(passage, 7);
  const selection = window.getSelection()!;
  selection.removeAllRanges();
  selection.addRange(range);
  fireEvent.mouseUp(screen.getByTestId("plan-doc"));
  fireEvent.click(screen.getByRole("toolbar").querySelector<HTMLElement>('[data-action="comment"]')!);
  const draft = screen.getByTestId("thread-draft");
  const box = within(draft).getByRole("textbox");
  fireEvent.change(box, { target: { value: "@" } });
  const mentions = within(screen.getByTestId("mention-list")).getAllByRole("option");
  expect(mentions.map((row) => row.dataset.key)).toEqual(["u_kai"]);

  const comment = "@brindle where do the workers run?";
  fireEvent.change(box, { target: { value: comment } });
  fireEvent.click(within(draft).getByTestId("open-in-app-to-ask"));
  expect(opened).toEqual([`brindle://doc/${DOC}?org=org_1`]);
  await act(async () => fireEvent.submit(draft));

  const thread = screen.getByTestId("thread-7");
  fireEvent.click(within(thread).getByRole("button", { name: "Reply" }));
  const replyBox = within(thread).getByRole("textbox");
  fireEvent.change(replyBox, { target: { value: "@" } });
  expect(screen.queryByTestId("mention-list")?.querySelector('[data-mention="brindle"]')).toBeFalsy();
  const reply = "@brindle what about rollback?";
  fireEvent.change(replyBox, { target: { value: reply } });
  await act(async () => fireEvent.submit(replyBox.closest("form")!));
  const notes = site.sent.filter(({ method, url }) => method === "POST" && url.endsWith("/design/comments"))
    .map(({ init }) => JSON.parse(String(init.body)));
  expect(notes).toMatchObject([{ text: comment }, { text: reply, parent: 7 }]);
  expect(notes.every((note) => !("question" in note))).toBe(true);
});

/* The version frozen for sign-off, as GET /design/draft sends it: its text as a Loro snapshot. */
function frozenDraft(rev: number, text: string) {
  const doc = new LoroDoc();
  doc.getText("context").insert(0, text);
  return { base_rev: rev, rev, frozen: rev, seq: 1, version: rev, writers: [{ sub: "u_sam", supervisor: false }], snapshot: Buffer.from(doc.export({ mode: "snapshot" })).toString("base64") };
}
const reviewing = (extra: Record<string, unknown>) => view("u_sam", { reviewers: [{ sub: ME, required: true }], ...extra });
/* The reader reads the design again as it comes back into view (SharedDesignReader). */
const readAgain = () => act(async () => { document.dispatchEvent(new Event("visibilitychange")); });

it("follows the author's Freeze and Reopen in another window at the reader's next read", async () => {
  const at = {
    design: reviewing({ draft: { base_rev: 2, frozen: null } }),
    draft: { base_rev: 2, rev: 2, frozen: null, writers: [] } as Record<string, unknown>,
    revisions: { 1: view("u_sam"), 2: view("u_sam") },
  };
  const site = server(at);
  render(<WebReader doc={DOC} me={ME} api={API} csrf="tok_1" back="/docs" fetch={site.fetch} />);
  // The text is live and nothing is frozen: there is no version to approve yet.
  await expect.poll(() => (screen.queryByTestId("plan-sign-off") as HTMLButtonElement | null)?.disabled).toBe(true);

  at.design = reviewing({ draft: { base_rev: 2, frozen: 2 } });
  at.draft = frozenDraft(2, "The words frozen for sign-off.");
  await readAgain();
  await expect.poll(() => (screen.getByTestId("plan-sign-off") as HTMLButtonElement).disabled).toBe(false);
  expect(screen.queryAllByText(/The words frozen for sign-off/).length).toBeGreaterThan(0);
  fireEvent.click(screen.getByTestId("plan-rev").closest("button")!);
  const history = screen.getByRole("region", { name: "History" });
  await within(history).findByRole("list");
  await act(async () => fireEvent.click(history.querySelector<HTMLButtonElement>('[data-revision="1"] button')!));
  const restore = await screen.findByRole("button", { name: "Restore" });
  expect(restore).toHaveProperty("disabled", true);
  expect(history.contains(document.getElementById(restore.getAttribute("aria-describedby")!))).toBe(true);
  fireEvent.click(screen.getByTestId("plan-rev"));

  at.design = reviewing({ draft: { base_rev: 2, frozen: null } });
  at.draft = { base_rev: 2, rev: 2, frozen: null, writers: [] };
  await readAgain();
  await expect.poll(() => screen.queryAllByText(/The words frozen for sign-off/).length).toBe(0);
  expect((screen.getByTestId("plan-sign-off") as HTMLButtonElement).disabled).toBe(true);
});

it("keeps the review open through a doc with no draft yet and a failed draft read, then approves the frozen version", async () => {
  const at: Parameters<typeof server>[0] = { design: reviewing({ rev: 3, draft: null }) };
  const site = server(at);
  render(<WebReader doc={DOC} me={ME} api={API} csrf="tok_1" back="/docs" fetch={site.fetch} />);
  await screen.findByTestId("plan-sign-off");

  at.design = reviewing({ rev: 3, draft: { base_rev: 2, frozen: 2 } });
  at.draft = frozenDraft(2, "Frozen at two.");
  at.draftFails = 1;
  await readAgain();
  await readAgain();
  await expect.poll(() => screen.queryAllByText(/Frozen at two/).length).toBeGreaterThan(0);

  fireEvent.click(screen.getByTestId("plan-sign-off"));
  await expect.poll(() => site.sent.find((r) => r.url.endsWith("/design/sign-offs"))).toBeTruthy();
  expect(JSON.parse(site.sent.find((r) => r.url.endsWith("/design/sign-offs"))!.init.body as string).rev).toBe(2);
});

it("shows an approval of the frozen version once the Library has it: this account's own, and an optional reviewer's", async () => {
  // Kai approved version 2 as an optional reviewer before this account (a required one) opened it.
  const signed = (sign_offs: unknown[]) => reviewing({
    reviewers: [{ sub: ME, required: true }, { sub: "u_kai", required: false }], draft: { base_rev: 2, frozen: 2 }, sign_offs,
  });
  const kai = { sub: "u_kai", rev: 2, at: 10, optional: true };
  const at: Parameters<typeof server>[0] = { design: signed([kai]), draft: frozenDraft(2, "Frozen.") };
  const site = server(at);
  // The Library records the approval, and answers with the view as it now is.
  const fetch = (async (input: RequestInfo | URL, init: RequestInit = {}) => {
    if (init.method === "POST" && String(input).endsWith("/design/sign-offs")) at.design = signed([kai, { sub: ME, rev: 2, at: 20, optional: false }]);
    return site.fetch(input, init);
  }) as typeof globalThis.fetch;
  render(<WebReader doc={DOC} me={ME} api={API} csrf="tok_1" back="/docs" fetch={fetch} />);
  await expect.poll(() => (screen.queryByTestId("plan-sign-off") as HTMLButtonElement | null)?.disabled).toBe(false);

  await act(async () => fireEvent.click(screen.getByTestId("plan-sign-off")));
  await expect.poll(() => screen.getByTestId(`signoff-${ME}`).dataset.state).toBe("signed");
  expect((screen.getByTestId("plan-sign-off") as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByTestId("signoff-u_kai").dataset.state).toBe("signed");
});

it("masks secrets in what it shows, the frozen version's own text included, as the daemon does", async () => {
  const token = ["gh", "p_", "Q".repeat(12), "7".repeat(12), "z".repeat(12)].join("");
  const design = reviewing({
    sections: [{ id: "context", title: "Context", markdown: `Deploy with ${token}.` }],
    threads: [{ id: 7, kind: "comment", status: "open", author: "u_kai", text: `use ${token}`, at: 20, rev: 2, anchor: { kind: "section", section: "context" } }],
    draft: { base_rev: 2, frozen: 2 },
  });
  expect(JSON.stringify(sharedDesign(DOC, design, ME))).not.toContain(token);

  const site = server({ design, draft: frozenDraft(2, `Frozen deploy with ${token}.`) });
  render(<WebReader doc={DOC} me={ME} api={API} csrf="tok_1" back="/docs" fetch={site.fetch} />);
  await expect.poll(() => screen.queryAllByText(/Frozen deploy with/).length).toBeGreaterThan(0);
  expect(document.body.textContent).not.toContain(token);
});

it("takes a write's late answer as no newer than a read that started after it", async () => {
  let release = () => {};
  const held = new Promise<void>((done) => { release = done; });
  const at = { design: reviewing({ draft: { base_rev: 2, frozen: 2 } }), draft: frozenDraft(2, "Frozen.") };
  const site = server(at);
  // The comment lands in the Library now; its answer (the view as of then) comes back late.
  const fetch = (async (input: RequestInfo | URL, init: RequestInit = {}) => {
    if (init.method !== "POST") return site.fetch(input, init);
    const answer = await site.fetch(input, init);
    await held;
    return answer;
  }) as typeof globalThis.fetch;
  const client = webReaderClient({ api: API, csrf: "tok_1", me: ME, fetch }, DOC);
  const states: LiveDocState[] = [];
  const review = client.liveReview(DOC, { onState: (s) => states.push(s) });
  await expect.poll(() => states.length).toBe(1);

  const writing = client.writeSharedDesign(DOC, "comments", { rev: 2, anchor: { kind: "section", section: "context" }, text: "Hm." });
  // Then Kai approves the frozen version, and the reader reads it.
  at.design = reviewing({ draft: { base_rev: 2, frozen: 2 }, sign_offs: [{ sub: "u_kai", rev: 2, at: 30 }] });
  await client.sharedDesign(DOC);
  await expect.poll(() => states.at(-1)?.version?.signOffs).toEqual(["u_kai"]);

  release();
  await writing;
  await expect.poll(() => site.sent.filter((r) => r.url.endsWith("/design/draft")).length).toBeGreaterThanOrEqual(3);
  await act(async () => {});
  expect(states.at(-1)?.version?.signOffs).toEqual(["u_kai"]);
  review.close();
});


it("gives the author on the web the author's bar and Share panel, with Build's place opening brindle", async () => {
  const site = server({ design: view(ME, { permissions: { u_zed: { can_comment: true } } }) });
  render(<WebReader doc={DOC} org="org_1" me={ME} api={API} csrf="tok_1" back="/docs" fetch={site.fetch} />);

  // Send back stays; Build's slot is Open in brindle; the reviewer's Approve is not offered.
  await screen.findByTestId("plan-open-in-app");
  expect(screen.getByTestId("plan-send-back")).toBeTruthy();
  expect(screen.queryByTestId("plan-sign-off")).toBeNull();
  expect(screen.queryByTestId("plan-build")).toBeNull();

  // Share lists the author's own row, the team by name, and Stop sharing.
  fireEvent.click(screen.getByRole("button", { name: "Share" }));
  await screen.findByTestId("share-owner");
  expect(await screen.findByText("Platform")).toBeTruthy();
  expect(screen.getByTestId("share-scope-group-platform").dataset.access).toBe("comment");
  await screen.findByRole("textbox", { name: "Share link" });
  expect((screen.getByRole("combobox", { name: "Link access" }) as HTMLSelectElement).value).toBe("comment");
  fireEvent.click(await screen.findByTestId("share-stop-all"));
  fireEvent.click(within(await screen.findByTestId("share-stop-confirm")).getByRole("button", { name: "Stop sharing" }));
  await expect.poll(() => site.sent.filter((r) => r.method === "DELETE").map((r) => r.url.slice(API.length))).toContain(`/analysis-docs/${DOC}/design/share-link`);
  await act(async () => {});
});

it("keeps a reviewer's bar and Share panel as they were", async () => {
  const site = server({ design: view("u_sam", { can_edit: true, reviewers: [{ sub: ME, required: true }] }) });
  render(<WebReader doc={DOC} org="org_1" me={ME} api={API} csrf="tok_1" back="/docs" fetch={site.fetch} />);

  await screen.findByTestId("plan-sign-off");
  expect(screen.queryByTestId("plan-send-back")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Share" }));
  await screen.findByText("Who has access");
  expect(screen.queryByTestId("share-owner")).toBeNull();
  expect(screen.queryByTestId("share-stop-all")).toBeNull();
  await act(async () => {});
});


/* A Library that keeps who has the design, as the real one does: revoking changes it. `refuse`: a path whose DELETE is refused. */
function library(refuse = "") {
  const state = {
    link: { url: "https://pawdelta.com/brindle/s/x", access: "anyone" } as Record<string, unknown> | null,
    scopes: [{ kind: "group", id: "platform" }], grants: { u_perm: { can_comment: true } } as Record<string, unknown>, reviewers: [{ sub: "u_rev", required: true }],
  };
  const fetch = (async (input: RequestInfo | URL, init: RequestInit = {}) => {
    const path = String(input).slice(API.length), method = init.method ?? "GET";
    const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
    if (method === "DELETE") {
      if (path.includes(refuse) && refuse) return reply({ error: "forbidden" }, 402);
      if (path.endsWith("/share-link")) state.link = null;
      const m = /\/share\/(\w+)\/([^/]+)$/.exec(path);
      if (m?.[1] === "group") state.scopes = state.scopes.filter((s) => s.id !== m[2]);
      if (m?.[1] === "user") { delete state.grants[m[2]]; state.reviewers = state.reviewers.filter((r) => r.sub !== m[2]); }
      return reply({});
    }
    if (path === `/analysis-docs/${DOC}`) return reply({ scope: { kind: "user", id: ME }, scopes: state.scopes });
    return reply(view(ME, { permissions: state.grants, reviewers: state.reviewers }));
  }) as typeof globalThis.fetch;
  return { state, fetch };
}

it("stops sharing by revoking the link and every person but the owner, reviewer-only and permission-only included", async () => {
  const lib = library();
  const client = webReaderClient({ api: API, csrf: "t", me: ME, fetch: lib.fetch }, DOC);
  const after = await client.unshareDesign(DOC);

  expect(lib.state.link).toBeNull();
  expect(lib.state.scopes).toEqual([]);
  expect(lib.state.grants).toEqual({});
  expect(lib.state.reviewers).toEqual([]);
  // The owner still reads it.
  expect(after.author).toBe("person");
});

it("says so when the Library refuses to revoke, instead of reporting the plan unshared", async () => {
  const lib = library("/share/user/u_rev");
  const client = webReaderClient({ api: API, csrf: "t", me: ME, fetch: lib.fetch }, DOC);
  await expect(client.unshareDesign(DOC)).rejects.toMatchObject({ status: 402 });
  expect(lib.state.reviewers.length).toBe(1);

  const linkRefused = library("/share-link");
  await expect(webReaderClient({ api: API, csrf: "t", me: ME, fetch: linkRefused.fetch }, DOC).unshareDesign(DOC)).rejects.toMatchObject({ status: 402 });
  expect(linkRefused.state.link).not.toBeNull();
});

it("asks an approver nothing on a version updated to match the code", () => {
  const built = sharedDesign(DOC, view("u_sam", { as_built: true, can_sign_off: true, can_comment: true,
    reviewers: [{ sub: ME, required: true }, { sub: "u_kai", required: true }], pending_policies: [],
    policy_reviewers: [{ org_id: "o1", policy: "p1", approvals: 1, on_list: [], met_by: [], status: "not_required", waiver: null }] }), ME);
  expect(built.gate).toMatchObject({ state: "closed", required: 0, waiting_on: [] });
  expect([built.can_sign_off, built.can_comment]).toEqual([false, true]);
});
