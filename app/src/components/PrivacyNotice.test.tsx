import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, expect, it } from "vitest";
import { sendActivePingOnOpen, sendActivePingWhenReady, type ActivePingStatus } from "../api/activePing";
import { DaemonClient } from "../api/client";
import { Privacy } from "../screens/Settings/Privacy";
import { activePingStatus } from "../test/fixtures";
import { PrivacyNotice } from "./PrivacyNotice";

afterEach(cleanup);

/* A daemon as routes_active_ping serves it: notice_seen is recorded only for
   its current policy_version (else 409), and an environment opt-out it keeps
   holds the ping off whatever the switch asks. */
function daemon(noticeSeen: boolean, more: Partial<ActivePingStatus> = {}) {
  const status: ActivePingStatus = { ...activePingStatus, notice_seen: noticeSeen, ...more };
  const noticeSeenAtSend: boolean[] = [];
  const recorded: string[] = [];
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
          if (update.policy_version !== status.policy_version) {
            return Response.json({ ...status, error: "The privacy policy changed" }, { status: 409 });
          }
          recorded.push(update.policy_version);
          displayedOnRecord = screen.queryByRole("status") !== null;
          status.notice_seen = true;
        }
        if (typeof update.enabled === "boolean") status.enabled = update.enabled && !status.environment_opt_out;
      }
      return Response.json(status);
    },
  });
  return { client, status, noticeSeenAtSend, recorded, displayedOnRecord: () => displayedOnRecord };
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

it("shows nothing and records nothing while the ping is off", async () => {
  const { client, recorded, noticeSeenAtSend } = daemon(false, { enabled: false });
  await act(async () => { render(<PrivacyNotice client={client} onOpenPolicy={() => {}} />); });

  expect(screen.queryByRole("status")).toBeNull();
  expect([recorded, noticeSeenAtSend]).toEqual([[], []]);
});

it("records the notice and sends only once nothing covers it", async () => {
  const { client, recorded, noticeSeenAtSend } = daemon(false);
  const view = render(<PrivacyNotice client={client} covered onOpenPolicy={() => {}} />);
  await screen.findByRole("status");
  // The first-run walkthrough lies over it: not seen yet.
  await act(async () => { await Promise.resolve(); });
  expect([recorded, noticeSeenAtSend]).toEqual([[], []]);

  view.rerender(<PrivacyNotice client={client} covered={false} onOpenPolicy={() => {}} />);
  await waitFor(() => expect(noticeSeenAtSend).toEqual([true]));
  expect(recorded).toEqual([activePingStatus.policy_version]);
});

it("shows the newer notice when the policy changed under the one shown", async () => {
  const { client, status, recorded, noticeSeenAtSend } = daemon(false);
  const view = render(<PrivacyNotice client={client} covered onOpenPolicy={() => {}} />);
  await screen.findByRole("status");
  status.policy_version = "2027-01-15";       // the engine was upgraded while the notice was read

  view.rerender(<PrivacyNotice client={client} covered={false} onOpenPolicy={() => {}} />);
  // Refused for the old policy, so the newer one is shown and recorded instead.
  await waitFor(() => expect(recorded).toEqual(["2027-01-15"]));
  await waitFor(() => expect(noticeSeenAtSend).toEqual([true]));
  expect(screen.getByRole("status")).toBeTruthy();
});

it("turning off the Settings switch disables the ping in the daemon", async () => {
  const { client, status } = daemon(true);
  render(<Privacy client={client} />);

  const toggle = await screen.findByRole("switch", { checked: true });
  fireEvent.click(toggle);

  await screen.findByRole("switch", { checked: false });
  expect(status.enabled).toBe(false);
});

it("the Settings switch shows what the daemon kept, not what was asked", async () => {
  const { client, status } = daemon(true, { enabled: false, environment_opt_out: false });
  render(<Privacy client={client} />);
  const toggle = await screen.findByRole("switch", { checked: false });
  // DO_NOT_TRACK is seen between the read and the click: the daemon keeps the ping off.
  status.environment_opt_out = true;
  fireEvent.click(toggle);

  await waitFor(() => expect(screen.getByRole("switch").hasAttribute("disabled")).toBe(true));
  expect(screen.getByRole("switch").getAttribute("aria-checked")).toBe("false");
});
