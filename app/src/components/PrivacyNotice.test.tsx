import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, expect, it } from "vitest";
import { sendActivePingOnOpen, sendActivePingWhenReady, type ActivePingStatus } from "../api/activePing";
import { DaemonClient } from "../api/client";
import { Privacy } from "../screens/Settings/Privacy";
import { activePingStatus } from "../test/fixtures";
import { PrivacyNotice } from "./PrivacyNotice";

afterEach(cleanup);

function daemon(noticeSeen: boolean) {
  const status: ActivePingStatus = { ...activePingStatus, notice_seen: noticeSeen };
  const noticeSeenAtSend: boolean[] = [];
  let displayedOnRecord = false;
  const client = new DaemonClient({
    baseUrl: "http://daemon.test",
    token: "test",
    fetch: async (input, init) => {
      const { pathname } = new URL(String(input));
      if (pathname === "/v1/active-ping/send" && init?.method === "POST") {
        noticeSeenAtSend.push(status.notice_seen);
        return new Response(null, { status: 204 });
      }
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
  return { client, status, noticeSeenAtSend, displayedOnRecord: () => displayedOnRecord };
}

it("sends again after recording a displayed notice, once, and hides it on dismissal", async () => {
  const { client, status, noticeSeenAtSend, displayedOnRecord } = daemon(false);
  await Promise.all([sendActivePingOnOpen(client), sendActivePingOnOpen(client)]);
  expect(noticeSeenAtSend).toEqual([false]);

  // Strict Mode replays the notice's effects, as the app's development build does.
  render(<StrictMode><PrivacyNotice client={client} onOpenPolicy={() => {}} /></StrictMode>);

  const dismiss = await screen.findByRole("button", { name: "Dismiss" });
  await waitFor(() => expect(status.notice_seen).toBe(true));
  await waitFor(() => expect(noticeSeenAtSend).toEqual([false, true]));
  expect(displayedOnRecord()).toBe(true);
  // Settled: the account answering later reuses the launch's send, and nothing sends a third time.
  await act(async () => { await sendActivePingWhenReady(client); });
  expect(noticeSeenAtSend).toEqual([false, true]);
  fireEvent.click(dismiss);
  expect(screen.queryByRole("status")).toBeNull();
});

it("hides the notice once the daemon marks the policy seen", async () => {
  const { client } = daemon(true);
  await act(async () => { render(<PrivacyNotice client={client} onOpenPolicy={() => {}} />); });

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
