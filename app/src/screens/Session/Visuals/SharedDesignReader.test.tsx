import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { LoroDoc } from "loro-crdt";
import { DaemonError, toBase64, type DesignShareLink, type LiveChannel, type LiveHandlers, type SharedDesign } from "../../../api/client";
import { FakeDaemon } from "../../../test/fakeDaemon";
import { REPO } from "../../../test/fixtures";
import { connectDaemon, inTestContext } from "../../../test/harness";
import { AccountPanel } from "../../Account";
import { InboxDesign } from "../../Inbox/InboxDesign";
import type { ShareLinkClient, SharedDesignClient } from "./client";
import { SharedDesignReader } from "./SharedDesignReader";
import { AccessRequest } from "./AccessRequest";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const design: SharedDesign = {
  id: "doc_1", session: "", title: "Cloud workers", rev: 1, state: "open", markdown: "Why.", lede: "Why.", sections: [{ id: "s", title: "Summary", markdown: "Workers run here." }, { id: "fig", title: "Flow", kind: "mermaid", markdown: "graph TD; A-->B" }],
  decisions: [], split: [], queued: 0, created_at: 1, me: "u_me", author: "u_author", can_comment: true, can_suggest: true, can_sign_off: true, signed_off: false,
  gate: { state: "waiting", required: 1, signed: 0, waiting_on: ["u_me"], reviewers: [{ sub: "u_me", required: true, status: "waiting", you: true }] },
};

it.each([
  ["reader", "before"],
  ["inbox", "after"],
  ["reader", "before-switch"],
])("switches from the %s error across Account read ordering (%s)", async (surface, staleResponse) => {
  const team = { id: "org_acme", name: "Acme Robotics", plan: "enterprise", personal: false, current: false, role: "admin" };
  const account = { signed_in: true, org_id: "org_personal", orgs: [team], role: "member" };
  const daemon = new FakeDaemon({
    account,
    repos: staleResponse === "before-switch" ? [{ repo_root: REPO, name: "proj" }] : [],
    orgs: { [team.id]: { account: { ...account, org_id: team.id, role: team.role, orgs: [{ ...team, current: true }] }, costEntitled: true } },
    libraryDocs: [{ doc_id: design.id, title: design.title }],
  });
  const client = daemon.client();
  const switchOrg = client.switchOrg.bind(client);
  let finishSwitch!: () => void;
  const switching = new Promise<void>(resolve => { finishSwitch = resolve; });
  client.switchOrg = async (org) => { await switching; return switchOrg(org); };
  const requireTeam = () => {
    if (!daemon.orgSwitches.includes(team.id)) throw new DaemonError("not_entitled", "Library unavailable", 403);
  };
  const readDoc = client.doc.bind(client);
  client.doc = async (...args) => {
    requireTeam();
    return readDoc(...args);
  };
  client.sharedDesign = async () => {
    requireTeam();
    return design;
  };
  client.inbox = async () => daemon.orgSwitches.includes(team.id)
    ? [{ kind: "review_requested", doc: design.id, reason: "Review requested" }]
    : [];
  const harness = connectDaemon(daemon, client);
  harness.store.dispatch({ type: "account", account });
  const onBack = vi.fn();
  if (surface === "inbox") {
    render(inTestContext(<InboxDesign client={client} docId={design.id} onBack={onBack} refresh={harness.sync.refresh} />,
      harness, { sessions: true }));
  } else {
    render(inTestContext(<SharedDesignReader client={client} docId={design.id} onBack={onBack} refresh={harness.sync.refresh} />, harness));
  }

  const prompt = await screen.findByTestId("org-switch-prompt");
  // The page that couldn't open the plan goes back on Esc, as its button says.
  fireEvent.keyDown(document.body, { key: "Escape" });
  expect(onBack).toHaveBeenCalledOnce();
  expect(harness.store.getState().inbox).toEqual([]);
  const button = within(prompt).getByRole("button");
  const label = button.textContent;
  fireEvent.click(button);
  expect(button).toHaveProperty("disabled", true);
  expect(button.textContent).toBe(label);
  expect(within(prompt).getByRole("status")).toBeTruthy();

  const readAccount = client.account.bind(client);
  const learningNote = "Kept settings for this repo";
  let finishSettingsRead: (() => void) | undefined;
  let finishSwitchedRead: (() => void) | undefined;
  client.account = async (...args) => {
    const next = await readAccount(...args);
    if (staleResponse === "before-switch") {
      if (next.org_id === team.id && args[0] === REPO) return { ...next, learning: true, learning_note: learningNote };
      if (next.org_id === account.org_id && !args[0]) return next;
    }
    if (next.org_id === team.id && finishSwitchedRead) return next;
    await new Promise<void>(resolve => {
      if (next.org_id === team.id) finishSwitchedRead = resolve;
      else finishSettingsRead = resolve;
    });
    return next;
  };
  render(inTestContext(<AccountPanel client={client} openUrl={async () => {}} />, harness, { sessions: true }));
  await waitFor(() => expect(finishSettingsRead).toBeDefined());
  if (staleResponse === "before-switch") {
    await act(async () => finishSettingsRead!());
    expect(await screen.findByTestId("spend-locked")).toBeTruthy();
    expect(within(screen.getByTestId("entitlement")).getByText(account.org_id)).toBeTruthy();
  }
  await act(async () => finishSwitch());
  await waitFor(() => expect(finishSwitchedRead).toBeDefined());
  if (staleResponse === "before") await act(async () => finishSettingsRead!());
  await act(async () => finishSwitchedRead!());
  if (staleResponse === "after") await act(async () => finishSettingsRead!());

  expect(daemon.orgSwitches).toEqual([team.id]);
  expect(await screen.findByRole("tab", { selected: true })).toBeTruthy();
  await waitFor(() => expect(harness.store.getState().account).toMatchObject({ signed_in: true, org_id: team.id, role: "admin" }));
  expect(within(screen.getByTestId("entitlement")).getByText(team.id)).toBeTruthy();
  if (staleResponse === "before-switch") {
    expect(await screen.findByTestId("spend-total")).toBeTruthy();
    expect(within(screen.getByTestId("learning")).getByText(learningNote)).toBeTruthy();
  }
  await waitFor(() => expect(harness.store.getState().inbox.map(item => item.doc)).toEqual([design.id]));
  expect(screen.queryByTestId("org-switch-prompt")).toBeNull();
});

it.each([
  [false, false, "You can view"], [false, true, "You can comment"], [true, true, "You can edit"],
])("shows actual access for edit=%s comment=%s", async (can_edit, can_comment, line) => {
  const client: SharedDesignClient = {
    sharedDesign: async () => ({ ...design, can_edit, can_comment, can_suggest: false, can_sign_off: false }),
    writeSharedDesign: async () => design, libraryPeople: async () => ({ people: [] }),
  };
  await act(async () => { render(<SharedDesignReader client={client} docId="doc_1" onBack={() => {}} />); });
  expect(screen.getAllByText(line).length).toBeGreaterThanOrEqual(2);
  if (!can_comment) expect(screen.queryByRole("button", { name: "Comment" })).toBeNull();
});

it("lets a reviewer approve without picking every decision: decisions are the author's to make", async () => {
  const decision = { id: "skip", title: "When should the cleanup skip a night?", section: "proposed-design", mine: "a",
    options: [{ id: "a", label: "A · Skip on weekends" }, { id: "b", label: "B · Never skip" }], answers: [], votes: {} };
  const client: SharedDesignClient = {
    sharedDesign: async () => ({ ...design, decisions: [decision] }),
    writeSharedDesign: async () => design, libraryPeople: async () => ({ people: [] }),
  };
  await act(async () => { render(<SharedDesignReader client={client} docId="doc_1" onBack={() => {}} />); });
  expect(screen.getByTestId("plan-sign-off").hasAttribute("disabled")).toBe(false);
});

it("keeps a waiting reviewer's Approve open when the live text has no Library draft behind it", async () => {
  // The daemon serves this machine's live text (no relay, so no live state): the Library holds no
  // draft, so the head revision's sign-offs are the review, not frozen versions.
  const text = new LoroDoc();
  text.getText("s").insert(0, "Workers run here.");
  text.commit();
  const client = {
    visualLive: (_visual: string, handlers: LiveHandlers): LiveChannel => {
      handlers.onUpdate(text.export({ mode: "snapshot" }));
      return { sendUpdate() {}, sendAwareness() {}, freeze() {}, reopen() {}, refresh() {}, close() {} };
    },
    sharedDesign: async () => design,
    writeSharedDesign: async () => design,
    libraryPeople: async () => ({ people: [] }),
  };
  await act(async () => { render(<SharedDesignReader client={client} docId={design.id} onBack={() => {}} />); });
  expect(screen.getByTestId("plan-sign-off").hasAttribute("disabled")).toBe(false);
  fireEvent.click(screen.getByRole("tab", { name: /Decisions/ }));
  expect(within(screen.getByTestId("plan-signoffs")).getByTestId("signoff-u_me").dataset.state).toBe("waiting");
});

it("shows a commenter's optional sign-off beside the required reviewer's", async () => {
  let doc: SharedDesign = {
    ...design, can_edit: false, can_suggest: false, sign_off: "optional",
    gate: { ...design.gate!, waiting_on: ["u_required"], reviewers: [{ sub: "u_required", required: true, status: "waiting" }] },
  };
  const client: SharedDesignClient = {
    sharedDesign: async () => doc,
    writeSharedDesign: async () => (doc = {
      ...doc, can_sign_off: false, signed_off: true, sign_off: null,
      sign_offs: [{ sub: "u_me", rev: 1, at: 1, optional: true }],
    }),
    libraryPeople: async () => ({ people: [] }),
  };
  await act(async () => { render(<SharedDesignReader client={client} docId="doc_1" onBack={() => {}} />); });
  expect(screen.getByTestId("plan-sign-off").hasAttribute("disabled")).toBe(false);
  fireEvent.click(screen.getByRole("tab", { name: /Decisions/ }));
  const sheet = within(screen.getByTestId("plan-signoffs"));
  expect(sheet.getByTestId("signoff-u_me").dataset.signOff).toBe("optional");
  expect(sheet.getByTestId("signoff-u_required").dataset.signOff).toBe("required");

  await act(async () => fireEvent.click(screen.getByTestId("plan-sign-off")));
  expect(sheet.getByTestId("signoff-u_me").dataset.state).toBe("signed");
  expect(sheet.getByTestId("signoff-u_me").dataset.signOff).toBe("optional");
  expect(sheet.getByTestId("signoff-u_required").dataset.state).toBe("waiting");
  expect(screen.queryByTestId("plan-sign-off")).toBeNull();
});

it("uses live optional sign-offs when the HTTP snapshot is stale for the same revision", async () => {
  const doc: SharedDesign = {
    ...design, sign_off: "optional", signed_off: true,
    sign_offs: [{ sub: "u_me", rev: 1, at: 1, optional: true }],
    gate: { ...design.gate!, waiting_on: ["u_required"], reviewers: [{ sub: "u_required", required: true, status: "waiting" }] },
  };
  const daemon = new FakeDaemon();
  const live = daemon.client();
  const text = daemon.seedLive(doc.id, { s: "Workers run here." }, { author: "u_author", me: doc.me });
  const version = { id: doc.rev, writers: [], signOffs: ["u_me"], snapshot: toBase64(text.export({ mode: "snapshot" })) };
  daemon.setLiveState(doc.id, { lock: "sign_off", version });
  const client = {
    visualLive: live.visualLive.bind(live),
    sharedDesign: async () => doc,
    writeSharedDesign: async () => doc,
    libraryPeople: async () => ({ people: [] }),
  };
  await act(async () => { render(<SharedDesignReader client={client} docId={doc.id} onBack={() => {}} />); });
  fireEvent.click(screen.getByRole("tab", { name: /Decisions/ }));
  const sheet = within(screen.getByTestId("plan-signoffs"));
  const ownRow = () => sheet.getByTestId("signoff-u_me");
  expect(ownRow().dataset.state).toBe("signed");

  await act(async () => daemon.setLiveState(doc.id, { version: { ...version, signOffs: [] } }));
  expect(ownRow().dataset.state).toBe("waiting");

  await act(async () => daemon.setLiveState(doc.id, {
    version: { ...version, signOffs: ["u_new"], optionalSignOffs: ["u_new"] },
  }));
  expect(ownRow().dataset.state).toBe("waiting");
  const newRow = sheet.getByTestId("signoff-u_new");
  expect(newRow.dataset.state).toBe("signed");
  expect(newRow.dataset.signOff).toBe("optional");
});

it.each(["s", "context"])("asks the author for access and keeps a sent request disabled in section %s", async (section) => {
  const requests: string[] = [];
  const client: SharedDesignClient = {
    sharedDesign: async () => ({ ...design, sections: [{ id: section, title: "Context", markdown: "Context." }], can_comment: false, can_suggest: false, can_sign_off: false }),
    writeSharedDesign: async (_id, _tail, body) => { requests.push(String(body.role)); return { ...design, can_comment: false, access_request: { role: "comment", status: "pending" } }; },
    libraryPeople: async () => ({ people: [] }),
  };
  await act(async () => { render(<SharedDesignReader client={client} docId="doc_1" onBack={() => {}} />); });
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Ask to comment" })));
  expect(requests).toEqual(["comment"]);
  expect(screen.getByRole("button", { name: "Comment access requested" }).hasAttribute("disabled")).toBe(true);
});

it("reconciles a sent access request with a later decline without remounting", async () => {
  const viewer = { ...design, can_comment: false };
  const client: SharedDesignClient = {
    sharedDesign: async () => viewer,
    writeSharedDesign: async () => ({ ...viewer, access_request: { role: "comment", status: "pending" } }),
    libraryPeople: async () => ({ people: [] }),
  };
  const { rerender } = render(<AccessRequest client={client} doc={viewer} />);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Ask to comment" })));
  expect(screen.getByRole("button", { name: "Comment access requested" }).hasAttribute("disabled")).toBe(true);
  rerender(<AccessRequest client={client} doc={{ ...viewer, access_request: { role: "comment", status: "pending" } }} />);
  expect(screen.getByRole("button", { name: "Comment access requested" }).hasAttribute("disabled")).toBe(true);
  rerender(<AccessRequest client={client} doc={{ ...viewer, access_request: { role: "comment", status: "declined" } }} />);
  expect(screen.getByRole("button", { name: "Ask to comment" }).hasAttribute("disabled")).toBe(false);
});

it("keeps a successful access request pending when the teammate directory arrives", async () => {
  let resolvePeople!: (people: { people: [] }) => void;
  const people = new Promise<{ people: [] }>((resolve) => { resolvePeople = resolve; });
  const viewer: SharedDesign = { ...design, can_comment: false, can_suggest: false, can_sign_off: false };
  const client: SharedDesignClient = {
    sharedDesign: async () => viewer,
    writeSharedDesign: async () => ({ ...viewer, access_request: { role: "comment", status: "pending" } }),
    libraryPeople: () => people,
  };
  await act(async () => { render(<SharedDesignReader client={client} docId="doc_1" onBack={() => {}} />); });
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Ask to comment" })));
  expect(screen.getByRole("button", { name: "Comment access requested" }).hasAttribute("disabled")).toBe(true);
  await act(async () => resolvePeople({ people: [] }));
  expect(screen.getByRole("button", { name: "Comment access requested" }).hasAttribute("disabled")).toBe(true);
});

it("a teammate signs off through the Library, keeps a draft across a stale write, and loses the doc with their access", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  const nextRead = () => act(async () => { vi.advanceTimersByTime(30_000); });
  let doc: SharedDesign = { ...design, teammate_names: { u_david: "A teammate", u_reply: "A teammate" }, threads: [{ id: 71, kind: "comment", rev: 1, author: "u_david", author_name: "A teammate", text: "Clarify this.", at: 1, status: "open", anchor: { kind: "section", section: "s" },
    replies: [{ id: 72, author: "u_reply", author_name: "A teammate", text: "Agreed.", at: 2 }] }] };
  let reading: () => Promise<SharedDesign> = async () => doc;
  const sent: [string, Record<string, unknown>][] = [];
  let answer: (tail: string) => Promise<SharedDesign> = async () => doc;
  const client: SharedDesignClient = {
    sharedDesign: () => reading(),
    writeSharedDesign: (_doc, tail, body) => { sent.push([tail, body]); return answer(tail); },
    libraryPeople: async () => ({ people: [{ sub: "u_david", display_name: "David Chen", email: "david@example.test" }, { sub: "u_reply", email: "reply@example.test" }] }),
  };
  await act(async () => { render(<SharedDesignReader client={client} docId="doc_1" onBack={() => {}} />); });
  expect(screen.getByText("Workers run here.")).toBeTruthy();
  expect(screen.getAllByText("David Chen").length).toBeGreaterThan(0);
  expect(screen.getAllByText("reply@example.test").length).toBeGreaterThan(0);
  expect((screen.getByRole("radio", { name: "Editing" }) as HTMLButtonElement).disabled).toBe(true);

  // A comment that meets a moved revision: read again, and what was written is still there.
  await act(async () => fireEvent.click(within(screen.getByTestId("plan-doc")).getByRole("button", { name: "Comment" })));
  const box = () => screen.getByRole("textbox", { name: "Comment" });
  fireEvent.change(box(), { target: { value: "Which VM?" } });
  answer = async () => { doc = { ...design, rev: 2 }; throw new DaemonError("stale", "stale", 409); };
  await act(async () => fireEvent.click(within(screen.getByTestId("thread-draft")).getByRole("button", { name: "Comment" })));
  expect(screen.getByRole("alert")).toBeTruthy();
  expect((box() as HTMLTextAreaElement).value).toBe("Which VM?");
  expect(screen.getByTestId("plan-doc").dataset.revision).toBe("2");

  answer = async () => (doc = { ...doc, signed_off: true });
  await act(async () => fireEvent.click(screen.getByTestId("plan-sign-off")));
  expect(sent.at(-1)).toMatchObject(["sign-offs", { rev: 2 }]);
  expect(screen.queryByTestId("plan-sign-off")).toBeNull();

  // An outage says nothing about access: what was on screen stays.
  reading = async () => { throw new DaemonError("upstream", "offline", 502); };
  await nextRead();
  expect(screen.getByText("Workers run here.")).toBeTruthy();

  // A write goes out, then a read is refused: the doc leaves, and the write's late reply can't
  // bring it back while the read after it is still out. Only that read can.
  let reply!: (d: SharedDesign) => void;
  answer = () => new Promise<SharedDesign>((resolve) => { reply = resolve; });
  await act(async () => fireEvent.click(within(screen.getByTestId("thread-draft")).getByRole("button", { name: "Comment" })));
  reading = async () => {
    const lost = new DaemonError("forbidden", "no access", 403);
    lost.refusedChanges = [{ client_id: "comment", tail: "/comments", rev: 2 }];
    lost.unconfirmedChanges = [{ client_id: "reply", tail: "/comments", rev: 1 }];
    throw lost;
  };
  await nextRead();
  expect(screen.queryByText("Workers run here.")).toBeNull();
  expect(screen.getByRole("alert")).toBeTruthy();
  expect(screen.getByText("Not sent").closest('[data-state="refused"]')).toBeTruthy();
  expect(screen.getByTestId("shared-design-reader").querySelector('[data-state="unconfirmed"]')?.textContent).toContain("Revision 1");

  let granted!: (d: SharedDesign) => void;
  reading = () => new Promise<SharedDesign>((resolve) => { granted = resolve; });
  await act(async () => reply(doc));
  expect(screen.queryByText("Workers run here.")).toBeNull();
  await act(async () => granted(doc));
  expect(screen.getByText("Workers run here.")).toBeTruthy();
});

it("an editor on Pro copies the design's link, revokes it, and sees an org policy's refusal; Free gets no link", async () => {
  const url = "https://pawdelta.com/api/brindle/v1/share-links/dsl_x";
  let current: DesignShareLink = { available: true, link: null };
  const copied: string[] = [];
  Object.assign(navigator, { clipboard: { writeText: async (text: string) => { copied.push(text); } } });
  let copy: () => Promise<DesignShareLink> = async () => (current = { available: true, link: { url, created_at: 1, access: "anyone" } });
  const revoke = vi.fn(async () => (current = { available: true, link: null }));
  const client: SharedDesignClient & ShareLinkClient = {
    sharedDesign: async () => ({ ...design, can_edit: true }),
    writeSharedDesign: async () => design,
    libraryPeople: async () => ({ people: [] }),
    designShareLink: async () => current,
    copyDesignShareLink: () => copy(),
    revokeDesignShareLink: revoke,
  };
  const { unmount } = render(<SharedDesignReader client={client} docId="doc_1" onBack={() => {}} />);
  await act(async () => {});
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Share" })));
  const panel = () => within(screen.getByTestId("share-link"));
  await act(async () => fireEvent.click(panel().getByRole("button", { name: "Copy link" })));
  expect(copied).toEqual([url]);
  expect((panel().getByRole("textbox") as HTMLInputElement).value).toBe(url);

  await act(async () => fireEvent.click(panel().getByRole("button", { name: "Revoke link" })));
  expect(revoke).toHaveBeenCalledWith("doc_1", undefined);
  expect(panel().queryByRole("textbox")).toBeNull();

  copy = async () => { throw new DaemonError("share_links_off", "an organization that holds this design does not allow share links", 403); };
  await act(async () => fireEvent.click(panel().getByRole("button", { name: "Copy link" })));
  expect(panel().getByRole("alert").textContent).toContain("does not allow share links");
  unmount();

  current = { available: false, link: null };
  render(<SharedDesignReader client={client} docId="doc_1" onBack={() => {}} />);
  await act(async () => {});
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Share" })));   // its review is shared: reviewers only
  expect(screen.queryByTestId("share-link")).toBeNull();
});

it("a teammate adds an own answer beside the author's, and the card counts it as their pick", async () => {
  const theirs = { id: "own-author1", text: "only on federal holidays", author: "u_author", at: 1, locked: false };
  const decision = { id: "skip", title: "When should the cleanup skip a night?", section: "proposed-design", mine: "a",
    options: [{ id: "a", label: "A · Skip on weekends" }, { id: "b", label: "B · Never skip" }], answers: [theirs], votes: { "own-author1": ["u_author"] } };
  let doc: SharedDesign = { ...design, teammate_names: { u_author: "David" }, decisions: [decision],
    sections: [{ id: "context", title: "Context", markdown: "Nightly cleanup." }, { id: "proposed-design", title: "Proposed design", markdown: "It prunes worktrees." }] };
  const sent: [string, Record<string, unknown>][] = [];
  const client: SharedDesignClient = {
    sharedDesign: async () => doc,
    writeSharedDesign: async (_doc, tail, body) => {
      sent.push([tail, body]);
      const mine = { id: "own-me1", text: String(body.text), author: "person", at: 2, locked: false };
      doc = { ...doc, decisions: [{ ...decision, answers: [theirs, mine], votes: { ...decision.votes, "own-me1": ["person"] }, confirmed: "own-me1" }] };
      return doc;
    },
    libraryPeople: async () => ({ people: [] }),
  };
  await act(async () => { render(<SharedDesignReader client={client} docId="doc_1" onBack={() => {}} />); });
  expect(screen.getAllByTestId("plan-answer").map((a) => a.dataset.answer)).toEqual(["own-author1"]);

  await act(async () => fireEvent.click(screen.getByTestId("plan-add-answer")));
  fireEvent.change(screen.getByRole("textbox", { name: "Your own answer" }), { target: { value: "  when the repo is idle " } });
  await act(async () => fireEvent.submit(screen.getByTestId("plan-answer-field")));

  expect(sent).toEqual([["answers", { rev: 1, decision: "skip", text: "when the repo is idle" }]]);
  expect(screen.queryByTestId("plan-answer-field")).toBeNull();
  const rows = screen.getAllByTestId("plan-answer");
  expect(rows.map((a) => [a.dataset.answer, a.dataset.author, !!a.dataset.chosen])).toEqual([["own-author1", "u_author", false], ["own-me1", "person", true]]);
  expect(screen.getByTestId("plan-decision").dataset.state).toBe("decided");
  expect(within(rows[0]).queryByRole("button", { name: "Edit" })).toBeNull();     // only an author rewords their own
  expect(within(rows[1]).getByRole("button", { name: "Edit" })).toBeTruthy();
});
