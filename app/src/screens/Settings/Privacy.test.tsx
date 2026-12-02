import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { DaemonClient } from "../../api/client";
import { activePingStatus } from "../../test/fixtures";
import { Privacy } from "./Privacy";

afterEach(cleanup);

it("can explicitly disable reporting when an older daemon only returns effective state", async () => {
  let savedSetting = true;
  const client = new DaemonClient({
    baseUrl: "http://daemon.test",
    token: "test",
    fetch: async (input, init) => {
      if (new URL(String(input)).pathname !== "/v1/active-ping") return new Response(null, { status: 404 });
      if (init?.method === "POST") savedSetting = JSON.parse(String(init.body)).active_ping;
      return Response.json({
        enabled: false,
        environment_opt_out: true,
        notice_seen: true,
        policy_url: activePingStatus.policy_url,
        policy_version: activePingStatus.policy_version,
        usage_stats: false,
      });
    },
  });
  render(<Privacy client={client} />);
  const disable = await screen.findByRole("button", { name: "Turn off active-install count" });
  expect(screen.queryByRole("switch", { name: "Active-install count" })).toBeNull();
  fireEvent.click(disable);
  await waitFor(() => expect(disable).toHaveProperty("disabled", false));
  expect(savedSetting).toBe(false);
});

it("starts usage sharing off and restores the daemon's saved choice after remount", async () => {
  let usageStats = false;
  const client = new DaemonClient({
    baseUrl: "http://daemon.test",
    token: "test",
    fetch: async (input, init) => {
      if (new URL(String(input)).pathname !== "/v1/active-ping") return new Response(null, { status: 404 });
      if (init?.method === "POST") {
        const update = JSON.parse(String(init.body));
        if (typeof update.usage_stats === "boolean") usageStats = update.usage_stats;
      }
      return Response.json({ ...activePingStatus, usage_stats: usageStats });
    },
  });
  const name = "Share usage counts";
  const view = render(<Privacy client={client} />);
  fireEvent.click(await screen.findByRole("switch", { name, checked: false }));
  await screen.findByRole("switch", { name, checked: true });
  view.unmount();

  render(<Privacy client={client} />);
  fireEvent.click(await screen.findByRole("switch", { name, checked: true }));
  await screen.findByRole("switch", { name, checked: false });
  expect(usageStats).toBe(false);
});
