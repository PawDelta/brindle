import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { sendActivePingOnUse } from "../../api/activePing";
import { DaemonClient } from "../../api/client";
import { FakeDaemon } from "../../test/fakeDaemon";
import { activePingStatus } from "../../test/fixtures";
import { Privacy } from "./Privacy";

afterEach(cleanup);

it.each(["ci", "login_shell_unread", "repo_airgap"])("shows blocked sending while the saved switch is on (%s)", async (reason) => {
  let savedSetting = true;
  const client = new DaemonClient({
    baseUrl: "http://daemon.test",
    token: "test",
    fetch: async (_input, init) => {
      if (init?.method === "POST") savedSetting = JSON.parse(String(init.body)).enabled;
      return Response.json({
        ...activePingStatus,
        enabled: false,
        active_ping: savedSetting,
        off_reason: savedSetting ? reason : null,
      });
    },
  });
  render(<Privacy client={client} />);
  const name = "Active-install count";
  const count = await screen.findByRole("switch", { name, checked: true });
  const sendingStatus = screen.getByRole("status");
  expect(sendingStatus.dataset.state).toBe("blocked");
  expect(sendingStatus.querySelector("[data-state]")?.getAttribute("data-state")).toBe(reason);

  fireEvent.click(count);
  await screen.findByRole("switch", { name, checked: false });
  expect(screen.getByRole("status").dataset.state).toBe("off");
});

it("can change reporting when an old engine accepts only the enabled setting", async () => {
  const status = {
    enabled: true, environment_opt_out: false, notice_seen: true, usage_stats: false,
    policy_url: activePingStatus.policy_url, policy_version: activePingStatus.policy_version,
  };
  const fake = new FakeDaemon({ activePing: status });
  render(<Privacy client={fake.client()} />);
  const disable = await screen.findByRole("button", { name: "Turn off active-install count" });
  expect(screen.queryByRole("switch", { name: "Active-install count" })).toBeNull();
  fireEvent.click(disable);
  const enable = await screen.findByRole("button", { name: "Turn on active-install count" });
  expect(status.enabled).toBe(false);
  fireEvent.click(enable);
  await waitFor(() => expect(screen.queryByRole("button", { name: "Turn on active-install count" })).toBeNull());
  expect(status.enabled).toBe(true);
  expect(screen.queryByRole("alert")).toBeNull();
});

it("can persist an old engine opt-out when sending is paused without a reason", async () => {
  let preference = true;
  const client = new DaemonClient({
    baseUrl: "http://daemon.test",
    token: "test",
    fetch: async (_input, init) => {
      if (init?.method === "POST") preference = JSON.parse(String(init.body)).enabled;
      return Response.json({
        enabled: false, environment_opt_out: false, notice_seen: true, usage_stats: false,
        policy_url: activePingStatus.policy_url, policy_version: activePingStatus.policy_version,
      });
    },
  });
  render(<Privacy client={client} />);
  const disable = await screen.findByRole("button", { name: "Turn off active-install count" });
  fireEvent.click(disable);
  await waitFor(() => expect(preference).toBe(false));
});

it.each(["privacy_wsl_terminal_required", "privacy_app_unverified"])("shows %s instructions for turn-ons and still saves opt-outs", async (code) => {
  const instruction = (command: string) => code === "privacy_wsl_terminal_required"
    ? `Turn this on with ${command} in your WSL terminal`
    : "Restart brindle and try again.";
  const status = {
    ...activePingStatus, enabled: true, active_ping: true, usage_stats: true, usage_stats_setting: true,
  };
  const fake = new FakeDaemon({ activePing: status });
  const client = new DaemonClient({
    baseUrl: fake.client().baseUrl,
    token: fake.token,
    fetch: async (input, init) => {
      if (init?.method === "POST" && new URL(String(input)).pathname === "/v1/active-ping") {
        const update = JSON.parse(String(init.body));
        if (update.enabled === true || update.usage_stats === true) {
          const command = update.usage_stats ? "brindle usage-stats on" : "brindle privacy on";
          return Response.json({ error: { code, message: instruction(command) } }, { status: 403 });
        }
      }
      return fake.fetch(input, init);
    },
  });
  render(<Privacy client={client} />);
  for (const [name, command] of [
    ["Share usage counts", "brindle usage-stats on"],
    ["Active-install count", "brindle privacy on"],
  ]) {
    fireEvent.click(await screen.findByRole("switch", { name, checked: true }));
    const off = await screen.findByRole("switch", { name, checked: false });
    expect(screen.queryByRole("alert")).toBeNull();
    fireEvent.click(off);
    expect((await screen.findByRole("alert")).textContent).toBe(instruction(command));
    screen.getByRole("switch", { name, checked: false });
  }
  expect(status.usage_stats_setting).toBe(false);
  expect(status.active_ping).toBe(false);
});

it("resumes a ping from use before Settings grants consent", async () => {
  const status = {
    ...activePingStatus, enabled: false, active_ping: false, consent_required: true, notice_seen: true,
  };
  const fake = new FakeDaemon({ activePing: status });
  const allowedAtSend: boolean[] = [];
  const client = new DaemonClient({
    baseUrl: fake.client().baseUrl,
    token: fake.token,
    fetch: async (input, init) => {
      if (new URL(String(input)).pathname === "/v1/active-ping/send") {
        allowedAtSend.push(status.enabled && status.consent === "granted");
        return new Response(null, { status: 204 });
      }
      return fake.fetch(input, init);
    },
  });
  await sendActivePingOnUse(client);
  expect(allowedAtSend).toEqual([false]);
  render(<Privacy client={client} />);
  fireEvent.click(await screen.findByRole("switch", { name: "Active-install count", checked: false }));
  await screen.findByRole("switch", { name: "Active-install count", checked: true });
  await waitFor(() => expect(allowedAtSend).toEqual([false, true]));
});

/* Final privacy review, finding 5: only an unread login profile was reported;
   air-gap, CI and a login-profile read turned off held the forget silently. */
it.each([
  ["login_profile_unread", true],
  ["login_profile_off", true],
  ["ci", true],
  ["airgap", false],
] as const)("says why a forget request is held (%s) and how to finish it", async (reason, inTerminal) => {
  const fake = new FakeDaemon({
    activePing: { ...activePingStatus, forget_pending: true, forget_blocked: reason },
  });
  render(<Privacy client={fake.client()} />);
  await screen.findByRole("switch", { name: "Active-install count" });
  const blocked = screen.getAllByRole("status").find((item) => item.dataset.state === "forget-blocked")!;
  expect(blocked.dataset.reason).toBe(reason);
  expect(within(blocked).queryByText("brindle privacy forget", { selector: "code" }) !== null).toBe(inTerminal);
});

it("keeps usage sharing off until its own opt_in after count consent", async () => {
  const fake = new FakeDaemon({
    activePing: { ...activePingStatus, enabled: false, active_ping: false, consent_required: true, usage_stats: false },
  });
  render(<Privacy client={fake.client()} />);
  const name = "Share usage counts";
  const usage = await screen.findByRole("switch", { name, checked: false });
  expect(usage).toHaveProperty("disabled", true);
  fireEvent.click(screen.getByRole("switch", { name: "Active-install count", checked: false }));
  await screen.findByRole("switch", { name: "Active-install count", checked: true });
  expect(screen.getByRole("switch", { name, checked: false })).toHaveProperty("disabled", false);
  fireEvent.click(usage);
  await screen.findByRole("switch", { name, checked: true });
  expect(fake.data.activePing?.usage_stats).toBe(true);
});

it("saves and withdraws usage sharing while the background service is paused", async () => {
  let usageStats = false;
  let activePing = true;
  const client = new DaemonClient({
    baseUrl: "http://daemon.test",
    token: "test",
    fetch: async (input, init) => {
      if (new URL(String(input)).pathname !== "/v1/active-ping") return new Response(null, { status: 404 });
      if (init?.method === "POST") {
        const update = JSON.parse(String(init.body));
        if (typeof update.usage_stats === "boolean") usageStats = update.usage_stats;
        if (typeof update.enabled === "boolean") activePing = update.enabled;
      }
      return Response.json({
        ...activePingStatus, enabled: false, active_ping: activePing,
        off_reason: "repo_unreachable", usage_stats: false, usage_stats_setting: usageStats,
        supports_legacy_decline: false,
      });
    },
  });
  const name = "Share usage counts";
  const view = render(<Privacy client={client} />);
  fireEvent.click(await screen.findByRole("switch", { name, checked: false }));
  await screen.findByRole("switch", { name, checked: true });
  view.unmount();

  render(<Privacy client={client} />);
  const usage = await screen.findByRole("switch", { name, checked: true });
  localStorage.setItem("brindle.privacy.declinedPolicy", activePingStatus.policy_version);
  try {
    fireEvent.click(usage);
    await screen.findByRole("switch", { name, checked: false });
    expect(usageStats).toBe(false);
    expect(screen.getByRole("switch", { name: "Active-install count", checked: true })).toBeTruthy();
  } finally {
    localStorage.removeItem("brindle.privacy.declinedPolicy");
  }
});
