import { act, cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { FakeDaemon } from "../test/fakeDaemon";
import { activePingStatus } from "../test/fixtures";
import { PrivacyNotice } from "./PrivacyNotice";

afterEach(cleanup);

it.each([
  { seen: true },
  { seen: false },
])("asks for the missing opt-in after reopening and clears it after a terminal answer (notice seen: $seen)", async ({ seen }) => {
  const status = {
    ...activePingStatus, notice_seen: seen, notice_due: true,
    enabled: false, active_ping: false, consent_required: true,
  };
  const client = new FakeDaemon({ activePing: status }).client();
  const notice = <PrivacyNotice client={client} onOpenPolicy={() => {}} />;
  const first = render(notice);
  expect(await screen.findByRole("status")).toBeTruthy();
  first.unmount();

  render(notice);
  const banner = await screen.findByRole("status");
  expect(banner.querySelectorAll("button")).toHaveLength(2);
  // Someone who saw the current policy isn't told that it changed.
  expect(banner.textContent?.includes("has changed")).toBe(!seen);
  expect(within(banner).getByRole("link", { name: "privacy policy" })).toBeTruthy();
  expect(status.enabled).toBe(false);
  expect(status.consent).toBeNull();

  // The terminal turned counting off while the app was in the background.
  status.notice_due = false;
  await act(async () => { window.dispatchEvent(new Event("focus")); });
  expect(screen.queryByRole("status")).toBeNull();
});

it("leaves asking about another policy version than its own to the terminal", async () => {
  const daemon = new FakeDaemon({ activePing: {
    ...activePingStatus, notice_seen: true, notice_due: true, policy_version: "2099-01-01",
    enabled: false, active_ping: false, consent_required: true,
  } });
  render(<PrivacyNotice client={daemon.client()} onOpenPolicy={() => {}} />);
  await act(async () => { await new Promise((done) => setTimeout(done, 0)); });
  expect(screen.queryByRole("status")).toBeNull();
});
