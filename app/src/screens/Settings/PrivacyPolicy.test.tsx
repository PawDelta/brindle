import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import App from "../../App";
import { DaemonClient } from "../../api/client";
import { ONBOARDED_KEY } from "../../api/providers";
import { privacyPolicy } from "../../content/privacyPolicy";
import { BASE_URL, FakeDaemon, TOKEN } from "../../test/fakeDaemon";
import { activePingStatus } from "../../test/fixtures";
import { connectDaemon, renderApp } from "../../test/harness";
import { PrivacyPolicy } from "./PrivacyPolicy";

vi.mock("../../components/PtyTerminal", () => import("../../test/panes"));

afterEach(() => {
  cleanup();
  localStorage.clear();
});

it("opens the policy and its individual sections on demand", () => {
  render(<PrivacyPolicy />);
  const summary = screen.getByText(privacyPolicy.title, { selector: "summary" });
  const policy = summary.closest("details");
  expect(policy?.open).toBe(false);

  fireEvent.click(summary);
  expect(policy?.open).toBe(true);
  expect(policy?.querySelectorAll(":scope details > summary")).toHaveLength(privacyPolicy.sections.length);

  const sectionSummary = screen.getByText("What the paid plans send", { selector: "summary" });
  const section = sectionSummary.closest("details");
  expect(section?.open).toBe(false);
  fireEvent.click(screen.getByRole("link", { name: "What the paid plans send" }));
  expect(section?.open).toBe(true);
  fireEvent.click(sectionSummary);
  expect(section?.open).toBe(false);
});

it("opens Settings on the expanded policy from the notice and matches the daemon policy version", async () => {
  localStorage.setItem(ONBOARDED_KEY, "1");
  const daemon = new FakeDaemon();
  const client = new DaemonClient({
    baseUrl: BASE_URL,
    token: TOKEN,
    fetch: (input, init) => new URL(String(input)).pathname === "/v1/active-ping"
      ? Promise.resolve(Response.json(activePingStatus))
      : daemon.fetch(input, init),
  });
  const { store, sync } = connectDaemon(daemon, client);
  renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "settings", tab: "general" }} />);

  const notice = await screen.findByRole("link", { name: "privacy policy" });
  fireEvent.click(notice);
  const settings = screen.getByRole("region", { name: "Settings" });
  const summary = within(settings).getByText(privacyPolicy.title, { selector: "summary" });
  expect(summary.closest("details")?.open).toBe(true);
  expect(within(settings).getByRole("link", { name: "also on the web" }).getAttribute("href")).toBe(activePingStatus.policy_url);
  await within(settings).findByRole("switch");
  expect(privacyPolicy.version).toBe((await client.activePing().read()).policy_version);

  fireEvent.click(summary);
  expect(summary.closest("details")?.open).toBe(false);
  fireEvent.click(notice);
  expect(within(settings).getByText(privacyPolicy.title, { selector: "summary" }).closest("details")?.open).toBe(true);
});
