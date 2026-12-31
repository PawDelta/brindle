import { connectDaemon, inTestContext } from "../../test/harness";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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
  const [supervisor] = root.agents!;
  const daemon = new FakeDaemon({
    repos: [{ repo_root: REPO, name: "proj" }],
    sessions: [session, { ...session, id: "sup2" }],
    workspaces: [{ ...root, agents: [supervisor, { ...supervisor, id: "sup2" }] }, worker],
  });
  daemon.tokenSaving.set("sup1", { enabled: true, low });
  const client = daemon.client();
  const { store, sync } = connectDaemon(daemon, client);
  // As in the app, a usage provider wraps the screen: each new reading makes the switch read again.
  const open = (agent: string) => render(inTestContext(
    <UsageProvider client={client}>
      <SessionScreen client={client} root={agent === "w1" ? "sup1" : agent} repo={REPO} refresh={sync.refresh} store={store} agent={agent} sheet={null} onSelect={() => {}} />
    </UsageProvider>,
    { client, store }, { daemon: true, sessions: true, views: null },
  )).unmount;
  return { daemon, sync, open };
}

/* The switches live in the usage meter's menu: open it (if closed) and find the first. */
/* Opens the menu so an absence check means no switch, not a closed menu; then lets pending reads land. */
async function openMenu() {
  const meter = await screen.findByTestId("session-usage");
  if (meter.getAttribute("aria-expanded") !== "true") fireEvent.click(meter);
  await act(async () => {});
  expect(screen.getByRole("dialog", { name: "Usage and saving" })).toBeTruthy();
}

async function findSwitch() {
  const meter = await screen.findByTestId("session-usage");
  if (meter.getAttribute("aria-expanded") !== "true") fireEvent.click(meter);
  return screen.findByRole("switch");
}

const reads = (daemon: FakeDaemon) => daemon.requests.filter((r) => r.method === "GET" && r.path.endsWith("/token-saving"));

describe("session token saving switch", () => {
  it("shares manual saving below the threshold without changing session opt-outs", async () => {
    const { daemon, sync, open } = mount(false);
    daemon.tokenSaving.set("sup1", { enabled: false, low: false });
    const leave = open("sup1");
    const control = await findSwitch();
    expect(control.getAttribute("aria-checked")).toBe("false");
    fireEvent.click(control);
    await waitFor(() => expect(control.getAttribute("aria-checked")).toBe("true"));
    // On, the closed meter carries the leaf.
    fireEvent.click(screen.getByTestId("session-usage"));
    expect(screen.queryByRole("dialog", { name: "Usage and saving" })).toBeNull();
    expect(screen.getByTestId("session-usage").contains(screen.getByTestId("usage-saving"))).toBe(true);
    expect(daemon.tokenSaving.get("sup1")?.enabled).toBe(false);
    leave();
    const leaveOther = open("sup2");
    const other = await findSwitch();
    expect(other.getAttribute("aria-checked")).toBe("true");
    let finish!: () => void;
    daemon.holdSaving = new Promise<void>((resolve) => { finish = resolve; });
    fireEvent.click(other);
    leaveOther();
    await act(async () => { open("sup1"); });
    await openMenu();
    expect(screen.queryByRole("switch")).toBeNull();
    await act(async () => { finish(); });
    expect((await findSwitch()).getAttribute("aria-checked")).toBe("false");
    expect(daemon.manualSaving).toBe(false);
    sync.stop();
  });

  it("is absent on older daemons while no subscription is running low", async () => {
    const { daemon, sync, open } = mount(false);
    daemon.manualSaving = undefined;
    open("sup1");
    await waitFor(() => expect(reads(daemon).length).toBeGreaterThan(0));
    await screen.findByTestId("session-bar");
    await openMenu();
    expect(screen.queryByRole("switch")).toBeNull();
    sync.stop();
  });

  it("stays off after leaving and coming back through a worker's view", async () => {
    const { daemon, sync, open } = mount(true);
    daemon.manualSaving = undefined;
    const leave = open("sup1");
    const on = await findSwitch();
    expect(on.getAttribute("aria-checked")).toBe("true");
    fireEvent.click(on);
    await waitFor(() => expect(screen.getByRole("switch").dataset.state).toBe("off"));
    expect(daemon.tokenSaving.get("sup1")?.enabled).toBe(false);
    leave();
    open("w1");
    const back = await findSwitch();
    expect(back.getAttribute("aria-checked")).toBe("false");
    sync.stop();
  });

  it("comes back on with the next usage reading once the reset has passed", async () => {
    const { daemon, sync, open } = mount(true);
    open("sup1");
    await openMenu();
    // Reached as the person does: in the open menu.
    const auto = within(screen.getByRole("dialog", { name: "Usage and saving" })).getByRole("switch", { name: "Save when low" });
    fireEvent.click(auto);
    await waitFor(() => expect(auto.dataset.state).toBe("off"));
    daemon.tokenSaving.set("sup1", { enabled: true, low: true });   // the engine's off choice expired at the reset
    const before = reads(daemon).length;
    fireEvent.focus(window);
    await waitFor(() => expect(reads(daemon).length).toBeGreaterThan(before));
    await waitFor(() => expect(auto.dataset.state).toBe("on"));
    sync.stop();
  });
});
