import { connectDaemon, inTestContext } from "../../test/harness";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import type { SessionDTO } from "../../api/schema";
import { SessionScreen } from "../../screens/Session/SessionScreen";
import { FakeDaemon } from "../../test/fakeDaemon";
import { REPO, root, worker } from "../../test/fixtures";
import { UsageProvider } from "../../store/usage";

afterEach(cleanup);

const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: 0, goal: "Ship ls --json" };

/* The session screen showing `agent`; `leave` closes it, `open` comes back to another of its views. */
function mount(low: boolean) {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker] });
  daemon.tokenSaving.set("sup1", { enabled: true, low });
  const client = daemon.client();
  const { store, sync } = connectDaemon(daemon, client);
  // As in the app, a usage provider wraps the screen: each new reading makes the switch read again.
  const open = (agent: string) => render(inTestContext(
    <UsageProvider client={client}>
      <SessionScreen client={client} root="sup1" repo={REPO} refresh={sync.refresh} store={store} agent={agent} sheet={null} onSelect={() => {}} />
    </UsageProvider>,
    { client, store }, { daemon: true, sessions: true, views: null },
  )).unmount;
  return { daemon, sync, open };
}

const reads = (daemon: FakeDaemon) => daemon.requests.filter((r) => r.method === "GET" && r.path.endsWith("/token-saving"));

describe("session token saving switch", () => {
  it("is absent while no subscription is running low", async () => {
    const { daemon, sync, open } = mount(false);
    open("sup1");
    await waitFor(() => expect(reads(daemon).length).toBeGreaterThan(0));
    await screen.findByTestId("session-bar");
    expect(screen.queryByRole("switch")).toBeNull();
    sync.stop();
  });

  it("stays off after leaving and coming back through a worker's view", async () => {
    const { daemon, sync, open } = mount(true);
    const leave = open("sup1");
    const on = await screen.findByRole("switch", { name: "Token saving for this session" });
    expect(on.getAttribute("aria-checked")).toBe("true");
    fireEvent.click(on);
    await waitFor(() => expect(screen.getByRole("switch").dataset.state).toBe("off"));
    expect(daemon.tokenSaving.get("sup1")?.enabled).toBe(false);
    leave();
    open("w1");
    const back = await screen.findByRole("switch", { name: "Token saving for this session" });
    expect(back.getAttribute("aria-checked")).toBe("false");
    sync.stop();
  });

  it("comes back on with the next usage reading once the reset has passed", async () => {
    const { daemon, sync, open } = mount(true);
    open("sup1");
    fireEvent.click(await screen.findByRole("switch", { name: "Token saving for this session" }));
    await waitFor(() => expect(screen.getByRole("switch").dataset.state).toBe("off"));
    daemon.tokenSaving.set("sup1", { enabled: true, low: true });   // the engine's off choice expired at the reset
    const before = reads(daemon).length;
    fireEvent.focus(window);
    await waitFor(() => expect(reads(daemon).length).toBeGreaterThan(before));
    await waitFor(() => expect(screen.getByRole("switch").dataset.state).toBe("on"));
    sync.stop();
  });
});
