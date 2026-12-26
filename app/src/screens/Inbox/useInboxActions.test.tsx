import { act, cleanup, render, renderHook, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { type AccountInfo, DaemonError } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import { createAppStore, snapshotTicket, type AppStore } from "../../store/store";
import { FakeDaemon } from "../../test/fakeDaemon";
import { root } from "../../test/fixtures";
import { inTestStore } from "../../test/harness";
import { useInboxActions, type InboxActions } from "./useInboxActions";

afterEach(cleanup);

const plan: InboxItemDTO = { kind: "plan", reason: "plan awaiting approval", agent_id: "sup1", workspace_id: "proj", detail: "1. Keep the plan." };

/* The hook over a given inbox, its actions handed out for the test to call. */
function Harness({ daemon, out, refresh = () => Promise.resolve() }: { daemon: FakeDaemon; out: { actions?: InboxActions }; refresh?: () => Promise<void> }) {
  const actions = useInboxActions(daemon.client(), refresh);
  out.actions = actions;
  const note = actions.notes["plan:sup1:proj"];
  return <p data-testid="note">{note?.text ?? ""}</p>;
}

const snapshot = (store: AppStore, inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [root], inbox });

describe("inbox actions", () => {
  it("hides a dismissed PR through pending requests and restores it with an error on failure", async () => {
    const item: InboxItemDTO = { ...plan, kind: "pr_opened", request_id: "opening-1" };
    const key = "pr_opened:sup1:proj";
    const client = new FakeDaemon().client();
    let reject!: (error: Error) => void;
    let finish!: () => void;
    vi.spyOn(client, "inboxAction")
      .mockImplementationOnce(() => new Promise((_, fail) => { reject = fail; }))
      .mockImplementationOnce(() => new Promise((resolve) => { finish = () => resolve({}); }));
    const refresh = vi.fn(() => new Promise<void>(() => {}));
    const store = createAppStore();
    snapshot(store, [item]);
    const { result } = renderHook(() => useInboxActions(client, refresh), {
      wrapper: ({ children }) => inTestStore(children, store),
    });

    act(() => result.current.run(item, "pr-not-now"));
    expect(result.current.hidden.has(key)).toBe(true);
    // A snapshot received while the POST is pending must not resurrect the card.
    act(() => snapshot(store, [{ ...item, detail: "Updated PR title" }]));
    expect(result.current.hidden.has(key)).toBe(true);
    await act(async () => reject(new Error("offline")));
    expect(result.current.hidden.has(key)).toBe(false);
    expect(result.current.notes[key]?.failed).toBe(true);
    expect(result.current.notes[key]?.text).toBeTruthy();
    expect(refresh).not.toHaveBeenCalled();

    act(() => result.current.run(item, "pr-not-now"));
    expect(result.current.hidden.has(key)).toBe(true);
    expect(result.current.notes[key]).toBeUndefined();
    await act(async () => finish());
    expect(refresh).toHaveBeenCalledOnce();
    expect(result.current.busy.size).toBe(0);
    expect(result.current.hidden.has(key)).toBe(true);
    act(() => snapshot(store, [{ ...item }]));
    expect(result.current.hidden.has(key)).toBe(true);
    // A fresh inbox carrying a new decision under the same key brings it back.
    act(() => snapshot(store, [{ ...item, request_id: "opening-2" }]));
    expect(result.current.hidden.has(key)).toBe(false);
  });

  it("rejects changed permission digests and keeps a repeated action attached to its in-flight request", async () => {
    const item: InboxItemDTO = { ...plan, kind: "permission", permission: { via: "hook", request_id: "r", digest: "old" } };
    const daemon = new FakeDaemon({ workspaces: [root], inbox: [item] });
    const send = daemon.fetch;
    let finish!: () => void;
    vi.spyOn(daemon, "fetch").mockImplementation((input, init) => new Promise((resolve) => { finish = () => { void send(input, init).then(resolve); }; }));
    const out: { actions?: InboxActions } = {};
    const store = createAppStore();
    snapshot(store, [item]);
    render(inTestStore(<Harness daemon={daemon} out={out} />, store));
    const changed = { ...item, permission: { ...item.permission!, digest: "new" } };
    act(() => snapshot(store, [changed]));
    act(() => out.actions!.run(item, "permission", { choice: "allow_once" }));
    expect(daemon.requests.filter((r) => r.method === "POST")).toHaveLength(0);
    act(() => {
      out.actions!.run(changed, "permission", { request: "r", digest: "new", choice: "allow_once" });
      out.actions!.run(changed, "permission", { choice: "deny" });
    });
    // A new request arrives before the old answer's acknowledgement.
    const replacement = { ...changed, permission: { ...changed.permission, request_id: "next" } };
    act(() => snapshot(store, [...Array.from({ length: 60 }, (_, i) => ({ ...plan, agent_id: `w${i}` })), replacement]));
    await act(async () => finish());
    await waitFor(() => expect(out.actions!.busy.size).toBe(0));
    expect(daemon.requests.filter((r) => r.method === "POST")).toHaveLength(1);
    expect(out.actions!.hidden.size).toBe(0);
  });

  it("binds a decision to what the card showed: an item the inbox has since replaced isn't acted on, and the card says so", async () => {
    const daemon = new FakeDaemon({ workspaces: [root], inbox: [plan] });
    const refresh = vi.fn(() => Promise.resolve());
    const out: { actions?: InboxActions } = {};
    const store = createAppStore();
    snapshot(store, [plan]);
    render(inTestStore(<Harness daemon={daemon} out={out} refresh={refresh} />, store));
    // The engine now lists a different plan under the same key; the decision was made on the old one.
    act(() => snapshot(store, [{ ...plan, detail: "1. Keep the plan.\n2. Also delete the database." }]));
    act(() => out.actions!.run(plan, "approve", { feedback: "" }));
    await waitFor(() => expect(screen.getByTestId("note").textContent).toContain("This changed while you decided"));
    expect(daemon.requests.filter((r) => r.method === "POST")).toEqual([]);
    // The one shown now is approved at once.
    const shown = { ...plan, detail: "1. Keep the plan.\n2. Also delete the database." };
    act(() => out.actions!.run(shown, "approve", { feedback: "" }));
    await waitFor(() => expect(daemon.requests.filter((r) => r.method === "POST").map((r) => r.path)).toEqual(["/inbox/sup1/approve"]));
    await waitFor(() => expect(out.actions!.hidden.size).toBe(1));
    expect(refresh).toHaveBeenCalledOnce();
  });

  it.each([409, 500])("drops a stale card but keeps it for an action refusal with status %s", async (status) => {
    const daemon = new FakeDaemon({ workspaces: [root], inbox: [plan] });
    let refused = "sup1 has no plan awaiting a decision";
    let code = 409;
    const client = daemon.client();
    vi.spyOn(client, "inboxAction").mockImplementation(() => Promise.reject(new DaemonError("conflict", refused, code)));
    let refreshes = 0;
    const out: { actions?: InboxActions } = {};
    function Probe() {
      out.actions = useInboxActions(client, () => Promise.resolve(void refreshes++));
      return <p data-testid="note">{out.actions.notes["plan:sup1:proj"]?.text ?? ""}|{[...out.actions.hidden].join()}</p>;
    }
    const store = createAppStore();
    snapshot(store, [plan]);
    render(inTestStore(<Probe />, store));
    act(() => out.actions!.run(plan, "approve", {}));
    await waitFor(() => expect(refreshes).toBe(1));
    expect(screen.getByTestId("note").textContent).toBe("|plan:sup1:proj");
    // A refusal about the action itself still brings the card back with the message.
    refused = "sup1's plan couldn't be sent: its pane is gone";
    code = status;
    cleanup();
    snapshot(store, [plan]);
    render(inTestStore(<Probe />, store));
    act(() => out.actions!.run(plan, "approve", {}));
    await waitFor(() => expect(screen.getByTestId("note").textContent).toBe(`${refused}|`));
  });

  it("keeps a replied thread away until a newer comment, even one in the same words", async () => {
    const item: InboxItemDTO = { kind: "shared_doc_comment", reason: "Commented", item_key: "c1", doc: "d1", thread_id: 1,
      excerpt: "Any update?", created_at: 100, read: false };
    const store = createAppStore();
    store.dispatch({ type: "account", account: { signed_in: true, subject: "u_a" } as AccountInfo });
    const show = (change: Partial<InboxItemDTO>) => act(() => store.dispatch({
      type: "snapshot", workspaces: [root], inbox: [{ ...item, ...change }], began: snapshotTicket(),
    }));
    show({});
    const { result } = renderHook(() => useInboxActions(new FakeDaemon().client(), () => Promise.resolve()), {
      wrapper: ({ children }) => inTestStore(children, store),
    });
    await act(async () => result.current.reply(item, () => Promise.resolve(), "Thanks", () => {}));
    show({ read: true });
    expect(result.current.hidden.size).toBe(1);
    show({ created_at: 200 });
    expect(result.current.hidden.size).toBe(0);
  });

  it("lets a second account send while the first account's answer is still going out", async () => {
    const questions = ["one", "two"].map((id): InboxItemDTO => ({ kind: "question", reason: "asks", agent_id: id, workspace_id: "proj" }));
    const store = createAppStore();
    const signIn = (subject: string) => act(() => store.dispatch({ type: "account", account: { signed_in: true, subject } as AccountInfo }));
    signIn("u_a");
    act(() => snapshot(store, questions));
    const { result } = renderHook(() => useInboxActions(new FakeDaemon().client(), () => Promise.resolve()), {
      wrapper: ({ children }) => inTestStore(children, store),
    });
    let finish!: () => void;
    act(() => result.current.reply(questions[0], () => new Promise<void>((resolve) => { finish = resolve; }), "first", () => {}));
    const blocked = vi.fn(() => Promise.resolve());
    act(() => result.current.reply(questions[1], blocked, "same account", () => {}));
    expect(blocked).not.toHaveBeenCalled();
    signIn("u_b");
    const held = vi.fn(() => new Promise<void>(() => {}));
    act(() => result.current.reply(questions[1], held, "second", () => {}));
    expect(held).toHaveBeenCalledOnce();
    await act(async () => finish());
    expect(result.current.sending.map((entry) => entry.item.agent_id)).toEqual(["two"]);
  });
});
