import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AccountInfo, ChatSlackState, TrackerIntegrations, TrackerName, TrackerSettings } from "../../api/client";
import type { ChatConvDTO } from "../../store/chat";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { Integrations, type IntegrationsClient } from "./Integrations";

afterEach(cleanup);

const KEY = "a".repeat(64);

/* The daemon, as far as Settings can tell: what is saved and connected is kept, and read back. */
function server(role: string | null, org = "o1") {
  const connected: Record<TrackerName, boolean> = { azure_devops: true, jira: false };
  let settings: Partial<TrackerSettings> = { repos: [] };
  const view = (): TrackerIntegrations => ({
    org_id: org,
    settings,
    trackers: {
      azure_devops: { tracker: "azure_devops", label: "Azure DevOps", configured: true, connected: connected.azure_devops, site: "dev.azure.com/pawdelta" },
      jira: { tracker: "jira", label: "Jira", configured: true, connected: connected.jira },
    },
    connect_url: "https://pawdelta.test/brindle/account/integrations?org_id=o1",
    repos: [{ repo: "pawdelta", repo_key: KEY, repo_root: "/src/pawdelta" }],
  });
  const active = { org };
  return {
    active,
    client: {
      account: vi.fn().mockResolvedValue({ signed_in: true, role, org_id: org, subject: "usr_a" } as AccountInfo),
      trackerIntegrations: vi.fn(async () => view()),
      saveTrackerSettings: vi.fn(async (next: Partial<TrackerSettings>, loadedFor: string) => {
        if (loadedFor !== active.org) throw new Error("org changed");
        settings = next;
        return view();
      }),
      testTracker: vi.fn(async (_t: TrackerName, loadedFor: string) => {
        if (loadedFor !== active.org) throw new Error("org changed");
        return { tracker: _t, ok: true };
      }),
      disconnectTracker: vi.fn(async (t: TrackerName, loadedFor: string) => {
        if (loadedFor !== active.org) throw new Error("org changed");
        connected[t] = false;
        return {};
      }),
    },
  };
}

function setup(role: string | null) {
  const s = server(role);
  const open = vi.fn().mockResolvedValue(undefined);
  render(<StoreContext.Provider value={createAppStore()}><Integrations client={s.client} open={open} /></StoreContext.Provider>);
  return { ...s, open };
}

const row = (tracker: string) => document.querySelector(`[data-tracker="${tracker}"]`)!;

describe("Settings › Integrations", () => {
  it("shows nothing to a member", async () => {
    const { client } = setup("member");
    await waitFor(() => expect(client.account).toHaveBeenCalled());
    expect(client.trackerIntegrations).not.toHaveBeenCalled();
    expect(screen.queryByTestId("integrations")).toBeNull();
  });

  it("keeps what an admin saves, done states typed one at a time included, across a reload", async () => {
    const { open } = setup("admin");
    await screen.findByLabelText("Azure DevOps done states");
    fireEvent.click(screen.getByRole("button", { name: /^Connect Jira/ }));
    expect(open).toHaveBeenCalledWith(expect.stringContaining("/brindle/account/integrations"));
    fireEvent.change(screen.getByLabelText("pawdelta tracker"), { target: { value: "azure_devops" } });
    fireEvent.change(screen.getByLabelText("pawdelta project"), { target: { value: "PawDelta" } });
    fireEvent.click(screen.getByRole("checkbox", { name: /Close a story when its task's branch merges/ }));
    const done = screen.getByLabelText("Azure DevOps done states") as HTMLInputElement;
    fireEvent.change(done, { target: { value: "" } });
    // Key by key, each press added to what the box holds now, as a person types.
    for (const ch of "Resolved,") fireEvent.change(done, { target: { value: done.value + ch } });
    expect(done.value).toBe("Resolved,");                      // the comma stays until the next state follows it
    fireEvent.change(done, { target: { value: done.value + " " } });
    expect(done.value).toBe("Resolved, ");
    for (const ch of "Closed for good") fireEvent.change(done, { target: { value: done.value + ch } });
    expect(done.value).toBe("Resolved, Closed for good");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect((screen.getByLabelText("Azure DevOps done states") as HTMLInputElement).value).toBe("Resolved, Closed for good"));
    expect((screen.getByLabelText("pawdelta project") as HTMLInputElement).value).toBe("PawDelta");
    expect((screen.getByRole("checkbox", { name: /Close a story when its task's branch merges/ }) as HTMLInputElement).checked).toBe(true);
    await waitFor(() => expect(screen.getByRole("status")).toBeTruthy());
  });

  it("a retained Slack confirmation cannot disconnect another organization", async () => {
    const store = createAppStore();
    const { active, client } = server("admin");
    const chat = () => ({ on: true, org: active.org, me: { sub: "usr_a" }, link: "live" as const, settings: { slack: true }, conversations: [] });
    const connected = new Set(["o1", "o2"]);
    const daemon = {
      ...client,
      chatState: async () => chat(),
      chatSlack: async () => ({ connected: connected.has(active.org), user_linked: false }),
      chatSlackDisconnect: async (expected?: { org: string; sub: string }) => {
        if (expected && (expected.org !== active.org || expected.sub !== chat().me.sub)) throw new Error("account_changed");
        return { disconnected: connected.delete(active.org) };
      },
    };
    store.dispatch({ type: "chat_state", state: chat() });
    render(<StoreContext.Provider value={store}><Integrations client={daemon} /></StoreContext.Provider>);
    const card = () => within(screen.getByTestId("slack-card"));
    await screen.findByTestId("slack-me");
    fireEvent.click(card().getByRole("button", { name: "Disconnect" }));
    active.org = "o2"; // The daemon switches before the retained window learns of it.
    await act(async () => { fireEvent.click(card().getByRole("button", { name: "Disconnect Slack" })); });
    expect(connected.has("o2")).toBe(true);
    fireEvent.click(card().getByRole("button", { name: "Disconnect" }));
    client.account.mockResolvedValue({ signed_in: true, org_id: "o2", subject: "usr_a", role: "member" });
    await act(async () => store.dispatch({ type: "chat_state", state: chat() }));
    expect(screen.getByTestId("slack-me")).toBeTruthy();
    expect(card().queryByRole("button", { name: /Disconnect/ })).toBeNull();
  });

  it("b2 the Slack card connects and disconnects", async () => {
    const s = server("admin");
    const slack: ChatSlackState = { connected: false, user_linked: false };
    const linked: ChatConvDTO = { conv: "c_general", type: "channel", visibility: "open", name: "general", slack: true };
    const client = {
      ...s.client,
      chatState: vi.fn(async () => ({ on: true, org: "o1", me: { sub: "usr_a" }, settings: { slack: true }, conversations: slack.connected ? [linked] : [] })),
      chatSlack: vi.fn(async () => ({ ...slack })),
      chatSlackConnect: vi.fn(async () => ({ url: "https://slack.com/oauth/v2/authorize?state=s1" })),
      chatSlackDisconnect: vi.fn(async () => {
        slack.connected = false;
        return { disconnected: true };
      }),
    };
    const open = vi.fn(async () => {
      slack.connected = true;                                // the admin finished Slack's sign-in in the browser
      slack.team = { id: "T1", name: "acme" };
    });
    const store = createAppStore();
    render(<StoreContext.Provider value={store}><Integrations client={client as unknown as IntegrationsClient} open={open} /></StoreContext.Provider>);
    const card = () => screen.getByTestId("slack-card");

    // Admin setup remains visible with chat off, without exposing any Slack actions.
    expect(within(await screen.findByTestId("slack-card")).queryByRole("button")).toBeNull();
    act(() => store.dispatch({ type: "chat_state", state: { on: true, org: "o1", link: "connecting" } }));
    expect(screen.queryByTestId("slack-card")).toBeNull();
    const chat = await client.chatState();
    act(() => store.dispatch({ type: "chat_state", state: chat }));
    fireEvent.click(await screen.findByRole("button", { name: "Connect Slack…" }));
    await waitFor(() => expect(open).toHaveBeenCalledWith("https://slack.com/oauth/v2/authorize?state=s1"));
    expect(card().getAttribute("data-connected")).toBe("false");
    fireEvent.click(await screen.findByRole("button", { name: "Check again" }));
    await waitFor(() => expect(card().getAttribute("data-connected")).toBe("true"));
    expect(card().querySelector('[data-slack-link="c_general"]')).toBeTruthy();

    fireEvent.click(within(card()).getByRole("button", { name: "Disconnect" }));
    expect(client.chatSlackDisconnect).not.toHaveBeenCalled();               // asked first
    fireEvent.click(within(card()).getByRole("button", { name: "Disconnect Slack" }));
    await waitFor(() => expect(card().getAttribute("data-connected")).toBe("false"));
    expect(client.chatSlackDisconnect).toHaveBeenCalledTimes(1);
    expect(card().querySelector("[data-slack-link]")).toBeNull();
  });

  it("disconnecting turns the tracker off in the page, and a stale page can't act on another org", async () => {
    const { client, active } = setup("owner");
    await screen.findByLabelText("Azure DevOps done states");
    fireEvent.click(screen.getByRole("button", { name: "Test" }));
    await waitFor(() => expect(screen.getByRole("status")).toBeTruthy());
    active.org = "o2";                                       // another window switched organization
    fireEvent.click(screen.getByRole("button", { name: "Disconnect" }));
    expect((await screen.findByRole("alert"))).toBeTruthy();
    expect(row("azure_devops").getAttribute("data-connected")).toBe("true");
    active.org = "o1";
    fireEvent.click(screen.getByRole("button", { name: "Disconnect" }));
    await waitFor(() => expect(row("azure_devops").getAttribute("data-connected")).toBe("false"));
    expect(client.disconnectTracker).toHaveBeenLastCalledWith("azure_devops", "o1");
  });
});
