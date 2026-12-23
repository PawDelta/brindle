import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { FakeDaemon } from "../test/fakeDaemon";
import { activePingStatus } from "../test/fixtures";
import { PrivacyNotice } from "./PrivacyNotice";

afterEach(cleanup);

it("asks for the missing opt-in after reopening and clears it after a terminal answer", async () => {
  const status = {
    ...activePingStatus, notice_seen: true, notice_due: true,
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
  expect(status.enabled).toBe(false);
  expect(status.consent).toBeNull();

  // The terminal turned counting off while the app was in the background.
  status.notice_due = false;
  await act(async () => { window.dispatchEvent(new Event("focus")); });
  expect(screen.queryByRole("status")).toBeNull();
});
