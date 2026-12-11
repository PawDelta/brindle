import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AccountInfo, ChatSlackState, TrackerIntegrations, TrackerName, TrackerSettings } from "../../api/client";
import type { ChatConvDTO } from "../../store/chat";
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
      account: vi.fn().mockResolvedValue({ signed_in: true, role } as AccountInfo),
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
  render(<Integrations client={s.client} open={open} />);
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

  it("b2 the Slack card connects and disconnects", async () => {
    const s = server("admin");
    const slack: ChatSlackState = { connected: false, user_linked: false };
    const linked: ChatConvDTO = { conv: "c_general", type: "channel", visibility: "open", name: "general", slack: true };
    const client = {
      ...s.client,
      chatState: vi.fn(async () => ({ on: true, settings: { slack: true }, conversations: slack.connected ? [linked] : [] })),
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
    render(<Integrations client={client as unknown as IntegrationsClient} open={open} />);
    const card = () => screen.getByTestId("slack-card");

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
