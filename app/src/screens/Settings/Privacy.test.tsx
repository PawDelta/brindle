import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { DaemonClient } from "../../api/client";
import { activePingStatus } from "../../test/fixtures";
import { Privacy } from "./Privacy";

afterEach(cleanup);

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
