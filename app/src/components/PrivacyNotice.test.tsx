import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { ActivePingStatus } from "../api/activePing";
import { DaemonClient } from "../api/client";
import { Privacy } from "../screens/Settings/Privacy";
import { PrivacyNotice } from "./PrivacyNotice";

afterEach(cleanup);

function daemon(noticeSeen: boolean) {
  const status: ActivePingStatus = {
    notice_seen: noticeSeen,
    enabled: true,
    policy_url: "https://example.com/privacy",
    policy_version: "v2",
  };
  let displayedOnRecord = false;
  const client = new DaemonClient({
    baseUrl: "http://daemon.test",
    token: "test",
    fetch: async (input, init) => {
      const { pathname } = new URL(String(input));
      if (pathname === "/v1/active-ping/send" && init?.method === "POST") return new Response(null, { status: 204 });
      if (pathname !== "/v1/active-ping") return new Response(null, { status: 404 });
      if (init?.method === "POST") {
        const update = JSON.parse(String(init.body));
        if (update.notice_seen === true) {
          displayedOnRecord = screen.queryByRole("status") !== null;
          status.notice_seen = true;
        }
        if (typeof update.enabled === "boolean") status.enabled = update.enabled;
      }
      return Response.json(status);
    },
  });
  return { client, status, displayedOnRecord: () => displayedOnRecord };
}

it("shows an unseen notice, then records it after the notice is displayed", async () => {
  const { client, status, displayedOnRecord } = daemon(false);
  render(<PrivacyNotice client={client} />);

  const link = await screen.findByRole("link", { name: "Read it" });
  expect(link.getAttribute("href")).toBe(status.policy_url);
  expect(screen.queryByRole("button")).toBeNull();
  await waitFor(() => expect(status.notice_seen).toBe(true));
  expect(displayedOnRecord()).toBe(true);
});

it("hides the notice once the daemon marks the policy seen", async () => {
  const { client } = daemon(true);
  await act(async () => { render(<PrivacyNotice client={client} />); });

  expect(screen.queryByRole("status")).toBeNull();
});

it("turning off the Settings switch disables the ping in the daemon", async () => {
  const { client, status } = daemon(true);
  render(<Privacy client={client} />);

  const toggle = await screen.findByRole("switch", { checked: true });
  fireEvent.click(toggle);

  await screen.findByRole("switch", { checked: false });
  expect(status.enabled).toBe(false);
});
