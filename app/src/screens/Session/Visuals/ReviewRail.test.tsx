import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { EditorView } from "@codemirror/view";
import { toBase64, type Plan, type SharedDesign, type TrackerLink, type VisualDTO } from "../../../api/client";
import { FakeDaemon } from "../../../test/fakeDaemon";
import { PlanReader } from "./PlanReader";
import { SharedDesignReader } from "./SharedDesignReader";
import { LibraryDesign } from "./LibraryDesign";
import type { Work } from "./WorkPanel";
import { atPhase } from "../../../test/planSteps";

afterEach(cleanup);
const visual: VisualDTO = { id: "plan", kind: "plan", session: "boss", by: "supervisor", title: "Delivery", rev: 1, created_at: 1, unread: false, kept: false };
function read(extra: Partial<Plan> = {}, reviewer = false, hold?: Promise<void>, work?: Work) {
  // The latest version is out for approval (frozen: the live version in sign-off), and others must
  // approve it, so Approve stays its own press.
  const plan: Plan = atPhase({ ...visual, state: "open", markdown: "# Delivery", lede: "", queued: 0, sections: [{ id: "context", title: "Context", markdown: "Notes" }], decisions: [], split: [], threads: [], needs_approvers: true, ...extra }, "asking");
  const daemon = new FakeDaemon();
  const doc = daemon.seedLive(plan.id, { context: "Notes" }, { plan, author: "sam", me: reviewer ? "alice" : "sam" });
  const signOffs = plan.gate?.reviewers?.flatMap(r => r.sub && r.status === "signed_off" ? [r.sub] : []) ?? [];
  daemon.setLiveState(plan.id, { lock: "sign_off", version: { id: plan.rev, approvalNumber: plan.version?.version, snapshot: toBase64(doc.export({ mode: "snapshot" })), writers: [], signOffs } });
  const client = daemon.client();
  if (hold) {
    const approve = client.approvePlanVersion.bind(client);
    vi.spyOn(client, "approvePlanVersion").mockImplementation(async (...args) => { await hold; return approve(...args); });
  }
  if (reviewer) return render(<SharedDesignReader docId={plan.id} client={client} onBack={() => {}} work={work} />);
  return render(<PlanReader client={client} visual={visual} onBack={() => {}} onChanged={() => {}} />);
}

const gate: Plan["gate"] = { state: "waiting", required: 1, signed: 0, waiting_on: ["alice"], reviewers: [
  { sub: "alice", required: true, status: "waiting" }, { sub: "bob", required: false, status: "waiting" },
] };

const decision: Plan["decisions"][number] = { id: "transport", title: "Transport", confirmed: "http", options: [{ id: "http", label: "HTTP", pros: [], cons: [] }] };
const pick: NonNullable<Plan["outbox"]>[number] = { client_id: "pick", tail: "/votes", state: "waiting", body: { rev: 1, decision: "transport", option: "http" } };

it("puts the author's approvals at the foot of the left column, ending in who the build waits on, and Build in the bar", async () => {
  // An org rule still outstanding counts: it has no person behind it.
  const ruled = read({ gate: { state: "waiting", required: 2, signed: 1, waiting_on: ["security"], reviewers: [
    { sub: "alice", required: true, status: "signed_off" }, { sub: null, name: "security", required: true, status: "waiting" },
  ] } });
  const ruledSummary = await screen.findByTestId("approvals-summary");
  await waitFor(() => expect(within(screen.getByTestId("plan-left")).getByTestId("signoff-alice").dataset.state).toBe("signed"));
  expect(ruledSummary.querySelector<HTMLElement>("[data-waiting]")?.dataset.waiting).toBe("1");
  ruled.unmount();
  read({ gate, decisions: [decision] });
  const left = await screen.findByTestId("plan-left");
  expect(screen.queryByTestId("plan-outline")).toBeNull();
  expect(screen.queryByTestId("review-rail")).toBeNull();
  const summary = within(left).getByTestId("approvals-summary");
  expect(left.lastElementChild).toBe(summary);
  expect(summary.previousElementSibling).toBe(within(left).getByTestId("plan-signoffs"));
  expect(summary.querySelector<HTMLElement>("[data-waiting]")?.dataset.waiting).toBe("1");
  expect(within(left).getByTestId("signoff-alice").closest("[data-group]")?.getAttribute("data-group")).toBe("required");
  expect(within(left).getByTestId("signoff-bob").closest("[data-group]")?.getAttribute("data-group")).toBe("optional");
  const bar = within(screen.getByTestId("plan-bar"));
  expect(bar.getByTestId("plan-next")).toBeTruthy();
  expect(bar.getByTestId("plan-send-back")).toBeTruthy();
  expect(bar.getByTestId("plan-approve")).toHaveProperty("disabled", true);
});

it("gives a reviewer the sign-off action in the bar and their row in the left column", async () => {
  read({ gate }, true);
  const bar = within(await screen.findByTestId("plan-bar"));
  const left = within(screen.getByTestId("plan-left"));
  expect(bar.getByTestId("plan-request-changes")).toBeTruthy();
  expect(left.getByTestId("approvals-summary").querySelector<HTMLElement>("[data-waiting]")?.dataset.waiting).toBe("1");
  await waitFor(() => expect(bar.getByTestId("plan-sign-off")).toHaveProperty("disabled", false));
  fireEvent.click(bar.getByTestId("plan-sign-off"));
  await waitFor(() => expect(left.getByTestId("signoff-alice").dataset.state).toBe("signed"));
  expect(left.getByTestId("approvals-summary").querySelector<HTMLElement>("[data-waiting]")?.dataset.waiting).toBe("0");
});

it("requests changes against open feedback including the saved draft only while the review is current", async () => {
  let plan: SharedDesign = { ...visual, id: "drafted", state: "open", markdown: "", lede: "Summary", decisions: [decision], sections: [{ id: "context", title: "Context", markdown: "Notes" }], split: [], queued: 0,
    gate, me: "alice", author: "sam", can_comment: true, can_sign_off: true, signed_off: false };
  const sent: string[] = [];
  const requests: number[] = [];
  let hold: Promise<void> | null = null;
  let holdRequest: Promise<void> | null = null;
  const client = { libraryPeople: async () => ({ people: [] }), sharedDesign: async () => plan,
    writeSharedDesign: async (_id: string, tail: string, body: Record<string, unknown>) => {
      sent.push(`${tail}:${String(body.text)}`);
      await hold;
      const id = (plan.threads?.length ?? 0) + 1;
      if (body.request_changes) {
        requests.push(id);
        await holdRequest;
      }
      plan = { ...plan, gate: { ...gate!, change_request_threads: body.request_changes ? [id] : [] },
        threads: [...(plan.threads ?? []), { id, at: 2, rev: Number(body.rev), author: "person", kind: "comment", status: "open",
        question: false, text: String(body.text), anchor: body.anchor as { kind: "decision"; decision: string } }] };
      return plan;
    } };
  render(<SharedDesignReader client={client} docId={plan.id} onBack={() => {}} />);
  const card = await screen.findByTestId("plan-decision");
  fireEvent.click(within(card).getByRole("button", { name: "Comment" }));
  fireEvent.change(within(screen.getByTestId("thread-draft")).getByRole("textbox"), { target: { value: "Why HTTP?" } });
  const request = screen.getByTestId("plan-request-changes");
  expect(request).toHaveProperty("disabled", false);
  // Edited while it is being sent: the newer text stays the draft, and no note opens over it.
  let release!: () => void;
  hold = new Promise<void>(resolve => { release = resolve; });
  await act(async () => fireEvent.click(request));
  fireEvent.change(within(screen.getByTestId("thread-draft")).getByRole("textbox"), { target: { value: "Why HTTP, not gRPC?" } });
  hold = null;
  await act(async () => release());
  expect(screen.queryByTestId("request-changes-panel")).toBeNull();
  expect(within(screen.getByTestId("thread-draft")).getByRole("textbox")).toHaveProperty("value", "Why HTTP, not gRPC?");
  // A newer revision read in while it is being sent: the comment goes, the note doesn't open on it.
  hold = new Promise<void>(resolve => { release = resolve; });
  await act(async () => fireEvent.click(request));
  plan = { ...plan, rev: 2 };
  await act(async () => window.dispatchEvent(new Event("online")));
  hold = null;
  await act(async () => release());
  expect(sent).toEqual(["comments:Why HTTP?", "comments:Why HTTP, not gRPC?"]);
  expect(screen.queryByTestId("thread-draft")).toBeNull();
  expect(screen.queryByTestId("request-changes-panel")).toBeNull();
  // An earlier round's open comments cannot stand in for a new review.
  await act(async () => fireEvent.click(request));
  const panel = within(screen.getByTestId("request-changes-panel"));
  fireEvent.click(panel.getByRole("button", { name: "Cancel" }));
  // The returned plan includes the new comment before the reader has rendered it.
  fireEvent.click(within(screen.getByTestId("plan-decision")).getByRole("button", { name: "Comment" }));
  fireEvent.change(within(screen.getByTestId("thread-draft")).getByRole("textbox"), { target: { value: "Cover rollback." } });
  let releaseRequest!: () => void;
  holdRequest = new Promise<void>(resolve => { releaseRequest = resolve; });
  hold = new Promise<void>(resolve => { release = resolve; });
  await act(async () => fireEvent.click(request));
  expect(requests).toEqual([]);
  hold = null;
  await act(async () => release());
  expect(requests).toEqual([4]);
  // The comment has saved, and the request write is still outstanding.
  await act(async () => fireEvent.click(request));
  await act(async () => releaseRequest());
  expect(requests).toEqual([4]);
  expect(plan.gate?.change_request_threads).toEqual([4]);
  expect(plan.threads).toHaveLength(4);
  expect(plan.threads![3].text).not.toMatch(/#\d+/);
  expect(plan.threads![3].text).not.toContain("Cover rollback.");
  expect(screen.queryByTestId("request-changes-panel")).toBeNull();
  expect(request).toHaveProperty("disabled", true);
});

it.each(["without a receipt", "with a sent receipt missing its thread"])("requests changes after a lost comment response is replayed %s", async (delivery) => {
  let plan: SharedDesign = { ...visual, id: "replayed", state: "open", markdown: "", lede: "Summary", decisions: [decision],
    sections: [{ id: "context", title: "Context", markdown: "Notes" }], split: [], queued: 0,
    gate, me: "alice", author: "sam", can_comment: true, can_sign_off: true, signed_off: false };
  let savedKey: unknown;
  const client = { libraryPeople: async () => ({ people: [] }), sharedDesign: async () => plan,
    writeSharedDesign: async (_id: string, tail: string, body: Record<string, unknown>) => {
      const id = (plan.threads?.length ?? 0) + 1;
      if (!body.request_changes && body.client_id === savedKey && savedKey !== undefined) {
        if (delivery === "with a sent receipt missing its thread") {
          plan = { ...plan, outbox: [{ client_id: String(savedKey), tail: `/${tail}`, state: "sent", body }] };
        }
        return plan;
      }
      plan = { ...plan, threads: [...(plan.threads ?? []), { id, at: 2, rev: plan.rev, author: "person", kind: "comment", status: "open",
        text: String(body.text), anchor: body.anchor as { kind: "decision"; decision: string } }] };
      if (!body.request_changes) {
        savedKey = body.client_id;
        throw new Error("Lost response");
      }
      plan = { ...plan, gate: { ...gate!, change_request_threads: [id] } };
      return plan;
    } };
  render(<SharedDesignReader client={client} docId={plan.id} onBack={() => {}} />);
  fireEvent.click(within(await screen.findByTestId("plan-decision")).getByRole("button", { name: "Comment" }));
  fireEvent.change(within(screen.getByTestId("thread-draft")).getByRole("textbox"), { target: { value: "Check failover." } });
  const request = screen.getByTestId("plan-request-changes");
  await act(async () => fireEvent.click(request));
  expect(within(screen.getByTestId("thread-draft")).getByRole("textbox")).toHaveProperty("value", "Check failover.");
  await act(async () => window.dispatchEvent(new Event("online")));
  expect(within(screen.getByTestId("thread-1")).getByText("Check failover.")).toBeTruthy();

  await act(async () => fireEvent.click(request));
  expect(plan.gate?.change_request_threads).toEqual([2]);
  expect(plan.threads).toHaveLength(2);
  expect(screen.queryByTestId("thread-draft")).toBeNull();
});

it.each(["refused", "waiting"] as const)("explains why a %s draft stops the request, and distinguishes a queued request from a sent one", async (state) => {
  const plan: SharedDesign = { ...visual, id: "delivery", state: "open", markdown: "", lede: "Summary", decisions: [decision],
    sections: [{ id: "context", title: "Context", markdown: "Notes" }], split: [], queued: 0,
    gate, me: "alice", author: "sam", can_comment: true, can_sign_off: true, signed_off: false,
    threads: [{ id: 1, at: 1, rev: 1, author: "person", status: "open", kind: "comment", text: "Older feedback", anchor: { kind: "section", section: "lede" } }] };
  const outbox: NonNullable<Plan["outbox"]> = [];
  const client = { libraryPeople: async () => ({ people: [] }), sharedDesign: async () => ({ ...plan, outbox: [...outbox] }),
    writeSharedDesign: async (_id: string, tail: string, body: Record<string, unknown>) => {
      outbox.push({ client_id: String(body.client_id), tail: "/" + tail, state: body.request_changes ? "waiting" : state, body });
      return { id: plan.id, me: plan.me, outbox: [...outbox] } as SharedDesign;
    } };
  render(<SharedDesignReader client={client} docId={plan.id} onBack={() => {}} />);
  fireEvent.click(within(await screen.findByTestId("plan-decision")).getByRole("button", { name: "Comment" }));
  fireEvent.change(within(screen.getByTestId("thread-draft")).getByRole("textbox"), { target: { value: "New feedback" } });
  const request = screen.getByTestId("plan-request-changes");
  await act(async () => fireEvent.click(request));
  expect(outbox.map(item => item.state)).toEqual([state]);
  expect(screen.getByTestId("shared-design-reader").querySelector(`[data-state="${state}"]`)).toBeTruthy();
  expect(screen.queryByTestId("request-changes-panel")).toBeNull();
  const verdict = within(screen.getByTestId("plan-verdict"));
  expect(verdict.getByRole("alert")).toBeTruthy();
  if (state === "waiting") {
    outbox[0] = { ...outbox[0], state: "sent" };
    await act(async () => window.dispatchEvent(new Event("online")));
    expect(verdict.queryByRole("alert")).toBeNull();
    expect(outbox).toHaveLength(1);
  }
  await act(async () => fireEvent.click(request));
  expect(outbox.map(item => item.state)).toEqual([state === "waiting" ? "sent" : state, "waiting"]);
  expect(screen.getByTestId("plan-next").dataset.state).toBe("pending");
  expect(request).toHaveProperty("disabled", true);
});

it("keeps a replacement-only suggestion ahead of the verdict even with older feedback", async () => {
  const plan: SharedDesign = { ...visual, id: "replacement", state: "open", markdown: "", lede: "Summary", decisions: [],
    sections: [{ id: "context", title: "Context", markdown: "Notes" }], split: [], queued: 0,
    gate, me: "alice", author: "sam", can_comment: true, can_suggest: true, can_sign_off: true, signed_off: false,
    threads: [{ id: 1, at: 1, rev: 1, author: "person", status: "open", kind: "comment", text: "Older feedback", anchor: { kind: "section", section: "lede" } }] };
  const client = { libraryPeople: async () => ({ people: [] }), sharedDesign: async () => plan,
    writeSharedDesign: async (_id: string, tail: string, body: Record<string, unknown>) => {
      plan.threads = [...plan.threads!, { id: plan.threads!.length + 1, at: 2, rev: 1, author: "person", status: "open",
        kind: tail === "suggestions" ? "suggestion" : "comment", text: String(body.text), after: body.after as string,
        anchor: { kind: "section", section: "context" } }];
      return { ...plan };
    } };
  render(<SharedDesignReader client={client} docId={plan.id} onBack={() => {}} />);
  const doc = await screen.findByTestId("plan-doc");
  const range = document.createRange();
  range.selectNodeContents(doc.querySelector("#plan-context [data-o]")!.firstChild!);
  window.getSelection()!.removeAllRanges();
  window.getSelection()!.addRange(range);
  fireEvent.mouseUp(doc);
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Suggest edit" }));
    await import("./DocEditor");
  });
  const editor = EditorView.findFromDOM(screen.getByLabelText("Suggestion to Context").closest<HTMLElement>(".cm-editor")!)!;
  await act(async () => editor.dispatch(editor.state.replaceSelection("Overview")));
  expect(screen.queryByTestId("plan-request-changes")).toBeNull();
  await act(async () => fireEvent.click(within(screen.getByTestId("plan-verdict")).getByRole("button", { name: "Send 1 suggestion" })));
  expect(plan.threads![1]).toMatchObject({ kind: "suggestion", after: "Overview" });
  await act(async () => fireEvent.click(screen.getByTestId("plan-request-changes")));
  expect(plan.threads![2].text).not.toMatch(/#\d+/);
});

it("limits the author footer to two buttons", async () => {
  read({ gate });
  const footer = within(await screen.findByTestId("plan-verdict"));
  expect(footer.getAllByRole("button")).toHaveLength(2);
  expect(footer.getByTestId("plan-send-back")).toHaveProperty("disabled", false);
});

it("limits the reviewer footer to two buttons, including while requesting changes", async () => {
  read({ gate }, true);
  const footer = within(await screen.findByTestId("plan-verdict"));
  expect(footer.getAllByRole("button")).toHaveLength(2);
  fireEvent.click(footer.getByRole("button", { name: "Request changes" }));
  expect(within(screen.getByTestId("request-changes-panel")).getByTestId("thread-draft")).toBeTruthy();
  expect(footer.getAllByRole("button")).toHaveLength(2);
  fireEvent.click(within(screen.getByTestId("request-changes-panel")).getByRole("button", { name: "Cancel" }));
  expect(screen.queryByTestId("request-changes-panel")).toBeNull();
});

it("records a required change note against the whole plan on a frozen revision", async () => {
  const daemon = new FakeDaemon();
  const live = daemon.client();
  const doc = daemon.seedLive(visual.id, { lede: "Summary" });
  daemon.setLiveState(visual.id, { lock: "sign_off", version: { id: 1, snapshot: toBase64(doc.export({ mode: "snapshot" })), writers: [], signOffs: ["alice"] } });
  let plan: SharedDesign = { ...visual, state: "open", markdown: "", lede: "Summary", decisions: [], sections: [{ id: "context", title: "Context", markdown: "Notes" }], split: [], queued: 0,
    gate, me: "alice", author: "sam", can_comment: true, can_sign_off: true, signed_off: true };
  const client = { visualLive: live.visualLive.bind(live), libraryPeople: async () => ({ people: [] }), sharedDesign: async () => plan,
    writeSharedDesign: async (_id: string, tail: string, body: Record<string, unknown>) => {
      const anchor = body.anchor as { kind?: string; section?: string } | undefined;
      if (tail !== "comments" || body.request_changes !== true || body.parent || typeof body.text !== "string" || anchor?.kind !== "section" || !anchor.section) {
        throw new Error("Expected a plan-level review comment");
      }
      const id = (plan.threads?.length ?? 0) + 1;
      plan = { ...plan, threads: [...(plan.threads ?? []), { id, at: 2, rev: plan.rev, author: "person", kind: "comment", status: "open",
        question: !!body.question, text: body.text, anchor: { kind: anchor.kind, section: anchor.section } }],
        outbox: [{ client_id: "request", tail: "/comments", state: "sent", body: { rev: plan.rev, request_changes: true, thread_item: id } }],
        gate: { ...gate!, state: "changes_requested", change_request_threads: [id], reviewers: gate!.reviewers!.map(r =>
        r.sub === plan.me ? { ...r, status: "changes_requested" } : r) } };
      return plan;
    } };
  render(<SharedDesignReader client={client} docId={plan.id} onBack={() => {}} />);
  const footer = within(await screen.findByTestId("plan-verdict"));
  await waitFor(() => expect(screen.getByTestId("signoff-alice").dataset.state).toBe("signed"));
  fireEvent.click(footer.getByRole("button", { name: "Request changes" }));
  const panel = within(screen.getByTestId("request-changes-panel"));
  const submit = panel.getByRole("button", { name: "Request changes" });
  expect(submit).toHaveProperty("disabled", true);
  fireEvent.change(panel.getByRole("textbox"), { target: { value: "Cover rollback." } });
  const text = panel.getByRole("textbox");
  await act(async () => {
    fireEvent.click(submit);
    // Keep the newer draft while the request that was just submitted is saved.
    fireEvent.change(text, { target: { value: "Also check the migration." } });
  });
  expect(submit).toHaveProperty("disabled", true);
  expect(panel.getByRole("alert")).toBeTruthy();
  expect(text).toHaveProperty("value", "Also check the migration.");
  fireEvent.click(panel.getByRole("button", { name: "Cancel" }));
  expect(plan.threads).toMatchObject([{ status: "open", kind: "comment", question: false, anchor: { kind: "section", section: "lede" } }]);
  expect(within(screen.getByTestId("thread-1")).getByText("Cover rollback.")).toBeTruthy();
  expect(screen.getByTestId("signoff-alice").dataset.state).toBe("changes");
  expect(footer.getByTestId("plan-next").dataset.state).toBe("changes_requested");
  expect(footer.getByTestId("plan-sign-off")).toHaveProperty("disabled", false);

  // The author resolves the request on the same revision. A receipt for the write may still be visible.
  plan = { ...plan, gate, threads: plan.threads!.map(t => ({ ...t, status: "resolved" })) };
  await act(async () => window.dispatchEvent(new Event("online")));
  expect(screen.getByTestId("plan-status").querySelector('[data-stage="changes-requested"]')).toBeNull();
  expect(footer.getByTestId("plan-next").dataset.state).toBe("signed");

  const comment = { ...plan.threads![0], status: "open" as const, text: "Check the migration." };
  const reply = { id: 8, at: 3, author: "person", text: "Include a dry run." };
  plan = { ...plan, threads: [...plan.threads!, { ...comment, id: 2, author: "bob" }, { ...comment, id: 3, question: true },
    { ...comment, id: 4 }, { ...comment, id: 5, author: "bob", replies: [reply] }] };
  await act(async () => window.dispatchEvent(new Event("online")));
  await act(async () => fireEvent.click(footer.getByTestId("plan-request-changes")));
  expect(plan.gate?.change_request_threads).toEqual([6]);
  expect(plan.threads![5].text).not.toMatch(/#\d+/);
  expect(screen.queryByTestId("request-changes-panel")).toBeNull();
});

it("opens the Inbox reviewer in the full-width reader and returns through its back target", async () => {
  const daemon = new FakeDaemon();
  const plan: Plan = { ...visual, state: "open", markdown: "", lede: "", queued: 0, decisions: [], split: [], sections: [], threads: [] };
  daemon.seedLive(plan.id, {}, { plan, author: "sam", me: "alice" });
  const onBack = vi.fn();
  render(<LibraryDesign client={daemon.client()} docId={plan.id} backLabel="Inbox" hideSidebar onBack={onBack} />);
  const reader = await screen.findByTestId("shared-design-reader");
  expect(reader.classList.contains("w-full")).toBe(true);
  fireEvent.click(within(reader).getByRole("button", { name: /Inbox/ }));
  expect(onBack).toHaveBeenCalledOnce();
});

it("groups queued rail items under a single delivery status", async () => {
  read({ gate, decisions: [decision], outbox: [pick,
    { client_id: "reply", tail: "/comments", state: "sending", body: { rev: 1, parent: 1, thread_item: 2 } },
  ] });
  const rail = within(await screen.findByTestId("plan-left"));
  const groups = rail.getAllByTestId("rail-queue");
  expect(groups).toHaveLength(1);
  expect(groups[0].querySelectorAll("[data-state] [data-state]")).toHaveLength(0);
  expect(within(groups[0]).getByRole("heading").dataset.queueCount).toBe("2");
  expect(groups[0].querySelectorAll("[data-state]")).toHaveLength(2);
});

it("shows a waiting author pick in the decision status slot", async () => {
  read({ gate, decisions: [decision], outbox: [pick] });
  const card = within(await screen.findByTestId("plan-decision"));
  const header = card.getByRole("heading").previousElementSibling;
  expect(header?.querySelector("[data-state=waiting]")).toBeTruthy();
  expect(card.queryByTestId("plan-decision-approval")).toBeNull();
});

it("shows the linked item's title beside its tracker chip", async () => {
  const epic = {
    link_id: "link", tracker: "jira", key: "WEB-311", display: "WEB-311",
    title: "Team webhooks", target: { kind: "design" }, state: "Active",
  } satisfies TrackerLink;
  const write = async () => {};
  read({ gate }, true, undefined, {
    state: { epic, items: [epic], connected: { jira: true }, done: 0, total: 0 },
    error: null, busy: false, link: write, create: write, unlink: write,
  });
  const rail = within(await screen.findByTestId("plan-left"));
  const title = rail.getByText(epic.title);
  expect(title.parentElement?.querySelector("[data-work-item]")?.getAttribute("data-work-item")).toBe(epic.key);
});

it("shows the signature on the reviewer's row without a separate steps track", async () => {
  read({ gate: { ...gate!, required: 2, signed: 1, reviewers: [
    { sub: "alice", required: true, status: "waiting" },
    { sub: "bob", required: true, status: "signed_off" },
  ] } });
  const rail = await screen.findByTestId("plan-left");
  await waitFor(() => expect(within(rail).getByTestId("signoff-bob").dataset.state).toBe("signed"));
  expect(rail.querySelector('[aria-current="step"]')).toBeNull();
  expect(screen.getByTestId("plan-approve")).toHaveProperty("disabled", true);
});

it("withdraws approval and keeps the current revision waiting for its signer", async () => {
  const rev = 7;
  const heldGate = { ...gate!, can_hold_approval: true, approval_held: { rev, waiting_on: ["alice"] } };
  read({ rev, gate: heldGate });
  const rail = within(await screen.findByTestId("plan-bar"));
  const approve = rail.getByTestId("plan-approve");
  await waitFor(() => expect(approve.dataset.state).toBe("queued"));
  expect(within(screen.getByTestId("plan-verdict")).getAllByRole("button")).toHaveLength(2);
  expect(screen.queryByTestId("plan-withdraw-ask")).toBeNull();
  fireEvent.click(rail.getByRole("link", { name: "Withdraw" }));
  // Withdrawn, Approve waits on the signer again (the engine takes no approval while the gate is shut).
  await waitFor(() => expect(approve.dataset.state).toBe("blocked"));
  expect(approve.dataset.gate).toBe("waiting");
  expect(rail.queryByRole("link", { name: "Withdraw" })).toBeNull();
  expect(screen.getByTestId("plan-withdraw-ask")).toBeTruthy();
});

it("keeps the same stage for both readers when Build is queued", async () => {
  const pending = { ...decision, confirmed: undefined };
  const stage = async () => (await screen.findByTestId("plan-status")).dataset.stage;
  for (const reviewer of [false, true]) {
    const reader = read({ gate, decisions: [pending] }, reviewer);
    expect(await stage()).toBe("deciding");
    reader.unmount();
  }
  const resolved = { ...decision, votes: { http: ["sam"] } };
  for (const reviewer of [false, true]) {
    const reader = read({ gate, decisions: [resolved] }, reviewer);
    expect(await stage()).toBe("needs-your-approval");
    reader.unmount();
  }
  read({ gate: { ...gate!, can_hold_approval: true, approval_held: { rev: 1, waiting_on: ["alice"] } }, decisions: [resolved] });
  const build = await screen.findByTestId("plan-approve");
  await waitFor(() => expect(build.dataset.state).toBe("queued"));
  expect(await stage()).toBe("needs-your-approval");
});

it("keeps the approval label when the verdict is in flight", async () => {
  let finish!: () => void;
  read({ gate: { state: "ready", required: 0, signed: 0, reviewers: [], waiting_on: [] } }, false, new Promise<void>(resolve => { finish = resolve; }));
  const approve = await screen.findByTestId("plan-approve");
  const label = approve.textContent;
  await waitFor(() => expect(approve.dataset.state).toBe("ready"));
  fireEvent.click(approve);
  expect(approve.dataset.state).toBe("pressed");
  expect(approve.textContent).toBe(label);
  await act(async () => finish());
});

it("folds the rail into the document when its container narrows", async () => {
  let resize!: (width: number) => void;
  let barGrew!: (height: number) => void;
  vi.stubGlobal("ResizeObserver", class {
    constructor(private callback: ResizeObserverCallback) {}
    observe(el: HTMLElement) {
      if (el.dataset.testid === "plan-design-doc") resize = width => this.callback([{ contentRect: { width } } as ResizeObserverEntry], this as unknown as ResizeObserver);
      if (el.dataset.testid === "plan-bar") barGrew = height => {
        Object.defineProperty(el, "offsetHeight", { configurable: true, value: height });
        this.callback([], this as unknown as ResizeObserver);
      };
    }
    disconnect() {}
  });
  try {
    read();
    await screen.findByTestId("plan-left");
    // Folded below about 1040 across, wider than the free-form doc's 900.
    act(() => resize(1000));
    const bar = screen.getByTestId("plan-bar");
    expect(bar.dataset.folded).toBe("true");
    expect(screen.queryByTestId("plan-left")).toBeNull();
    expect(within(screen.getByTestId("plan-doc")).getByTestId("review-summary")).toBeTruthy();
    expect(within(bar).getByTestId("plan-approve")).toBeTruthy();
    // Its line wrapped: the page ends as far above the bar as the bar is now tall.
    act(() => barGrew(96));
    expect(screen.getByTestId("plan-page").style.paddingBottom).toBe("96px");
  } finally { vi.unstubAllGlobals(); }
});

it("places library actions in the planning toolbar and switches source from its mode menu", async () => {
  // Flushed rather than polled for: the fake daemon answers in microtasks, and on a loaded machine the first
  // render of the whole reader can outlast a query's wait.
  await act(async () => { read(); });
  const toolbar = screen.getByTestId("plan-left").closest("[data-testid=plan-reader]")!.querySelector("header")!;
  expect(within(toolbar).getByTestId("visual-keep")).toBeTruthy();
  expect(within(toolbar).getByTestId("visual-export")).toBeTruthy();
  fireEvent.click(within(toolbar).getByText("Viewing", { exact: false }));
  await act(async () => fireEvent.click(within(screen.getByTestId("plan-mode-menu")).getByTestId("doc-markdown-switch")));
  expect(screen.getByTestId("doc-markdown")).toBeTruthy();
});

it("offers an approver neither sign-off nor a change request on a version updated to match the code", async () => {
  const plan: SharedDesign = { ...visual, id: "built", state: "open", markdown: "", lede: "Summary", decisions: [], sections: [{ id: "context", title: "Context", markdown: "Notes" }], split: [], queued: 0,
    gate: { state: "closed", required: 0, signed: 0, waiting_on: [], reviewers: [{ sub: "alice", required: false, status: "waiting" }] },
    me: "alice", author: "sam", can_comment: true, can_sign_off: false, signed_off: false };
  render(<SharedDesignReader client={{ libraryPeople: async () => ({ people: [] }), sharedDesign: async () => plan, writeSharedDesign: async () => plan }} docId={plan.id} onBack={() => {}} />);
  const status = await screen.findByTestId("plan-status");
  expect(status.dataset.stage).toBe("as-built");
  expect(screen.queryByRole("button", { name: "Request changes" })).toBeNull();
  expect(screen.queryByTestId("plan-sign-off")).toBeNull();
});
