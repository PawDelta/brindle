import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { version } from "../../package.json";
import { reportFunnelStep, sendActivePingOnOpen, sendActivePingOnUse, type ActivePingStatus } from "../api/activePing";
import { DaemonClient } from "../api/client";
import { privacyPolicy } from "../content/privacyPolicy";
import { Privacy } from "../screens/Settings/Privacy";
import { PrivacyPolicy } from "../screens/Settings/PrivacyPolicy";
import { FakeDaemon } from "../test/fakeDaemon";
import { activePingStatus } from "../test/fixtures";
import { PrivacyNotice } from "./PrivacyNotice";
import { Sheet } from "./Sheet";

beforeEach(() => {
  localStorage.clear();
  vi.useFakeTimers({ toFake: ["requestAnimationFrame", "cancelAnimationFrame"] });
  vi.spyOn(document, "hasFocus").mockReturnValue(true);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

async function advanceFrames(ms = 3100) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}

/* A daemon as routes_active_ping serves it: notice_seen is recorded only for
   its current policy_version (else 409), and an environment opt-out it keeps
   holds the ping off whatever the switch asks. */
function daemon(noticeSeen: boolean, more: Partial<ActivePingStatus> = {}, refusal?: { code: string; message: string }) {
  const status: ActivePingStatus = { ...activePingStatus, notice_seen: noticeSeen, ...more };
  const noticeSeenAtSend: boolean[] = [];
  const recorded: string[] = [];
  let displayedOnRecord = false;
  let declineFailed = false;
  let readFailed = false;
  let beforeCountUpdate: ((enabled: boolean) => Promise<void>) | undefined;
  let openedWithCountOn: boolean | undefined;
  let declines = 0;
  const client = new DaemonClient({
    baseUrl: "http://daemon.test",
    token: "test",
    fetch: async (input, init) => {
      const { pathname } = new URL(String(input));
      if (pathname === "/v1/active-ping/send" && init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        if (body.surface !== "app" || body.version !== version) return new Response(null, { status: 400 });
        noticeSeenAtSend.push(status.notice_seen);
        return new Response(null, { status: 204 });
      }
      if (pathname === "/v1/active-ping/funnel" && init?.method === "POST") {
        openedWithCountOn = status.enabled;
        return Response.json({ recorded: status.enabled });
      }
      if (pathname !== "/v1/active-ping") return new Response(null, { status: 404 });
      if (init?.method !== "POST" && readFailed) return new Response(null, { status: 500 });
      if (init?.method === "POST") {
        const update = JSON.parse(String(init.body));
        if (refusal && (update.notice_seen === true || update.enabled === true)) {
          return Response.json({ error: refusal }, { status: 403 });
        }
        if (update.enabled === true) await beforeCountUpdate?.(true);
        if (update.notice_seen === true) {
          if (update.policy_version !== status.policy_version) {
            return Response.json({ ...status, error: "The privacy policy changed" }, { status: 409 });
          }
          recorded.push(update.policy_version);
          displayedOnRecord = screen.queryByRole("status") !== null;
          status.notice_seen = true;
        }
        if (typeof update.enabled === "boolean") {
          if (!update.enabled) {
            declines += 1;
            if (update.unless_consent_granted && !status.supports_legacy_decline) {
              return new Response(null, { status: 400 });
            }
            if (declineFailed) return new Response(null, { status: 500 });
            await beforeCountUpdate?.(false);
          }
          status.active_ping = update.enabled;
          status.enabled = update.enabled && !status.off_reason;
          status.consent = update.enabled ? "granted" : null;
          status.notice_due = !status.notice_seen && status.enabled;
        }
      }
      return Response.json(status);
    },
  });
  return {
    client, status, noticeSeenAtSend, recorded, displayedOnRecord: () => displayedOnRecord,
    failDecline: (fail = true) => { declineFailed = fail; },
    failRead: () => { readFailed = true; },
    pauseCountUpdate: (pause: (enabled: boolean) => Promise<void>) => { beforeCountUpdate = pause; },
    openedWithCountOn: () => openedWithCountOn,
    declines: () => declines,
  };
}

it("resumes the daily ping after a notice held it and hides the notice on dismissal", async () => {
  const { client, status, noticeSeenAtSend, displayedOnRecord } = daemon(false);
  await Promise.all([sendActivePingOnUse(client), sendActivePingOnUse(client)]);
  expect(noticeSeenAtSend).toEqual([false]);

  // Strict Mode replays the notice's effects, as the app's development build does.
  render(<StrictMode><PrivacyNotice client={client} onOpenPolicy={() => {}} /></StrictMode>);

  const dismiss = await screen.findByRole("button", { name: "Dismiss" });
  await advanceFrames();
  await waitFor(() => expect(status.notice_seen).toBe(true));
  await waitFor(() => expect(noticeSeenAtSend).toEqual([false, true]));
  expect(displayedOnRecord()).toBe(true);
  await sendActivePingOnUse(client);
  expect(noticeSeenAtSend).toEqual([false, true]);
  fireEvent.click(dismiss);
  expect(screen.queryByRole("status")).toBeNull();
});

it.each([
  { optIn: false },
  // An older engine sends no notice_due at all: it never asks about a seen notice.
  { optIn: true },
])("hides the notice once the daemon marks the policy seen (opt-in: $optIn)", async ({ optIn }) => {
  const { client } = daemon(true, optIn ? {
    enabled: false, active_ping: false, consent_required: true, consent: null, notice_due: undefined,
  } : {});
  await act(async () => { render(<PrivacyNotice client={client} onOpenPolicy={() => {}} />); });

  expect(screen.queryByRole("status")).toBeNull();
});

it("shows nothing and records nothing while the ping is off", async () => {
  const { client, recorded, noticeSeenAtSend } = daemon(false, { enabled: false });
  await act(async () => { render(<PrivacyNotice client={client} onOpenPolicy={() => {}} />); });

  expect(screen.queryByRole("status")).toBeNull();
  expect([recorded, noticeSeenAtSend]).toEqual([[], []]);
});

it("records the notice and consent on a fresh regional install without pinging before use", async () => {
  const { client, status, recorded, noticeSeenAtSend } = daemon(false, {
    enabled: false, active_ping: false, consent_required: true, consent: null, usage_stats: false,
  });
  render(<PrivacyNotice client={client} onOpenPolicy={() => {}} />);
  const turnOn = await screen.findByRole("button", { name: "Turn on" });
  await advanceFrames();
  expect(status.consent).toBeNull();
  expect([recorded, noticeSeenAtSend]).toEqual([[], []]);

  await act(async () => { fireEvent.click(turnOn); });
  expect(status.consent).toBe("granted");
  expect(status.notice_seen).toBe(true);
  await advanceFrames();
  expect(noticeSeenAtSend).toEqual([]);
});

it("keeps a pending Turn on click through a reread on return to the app", async () => {
  const { client, status, pauseCountUpdate } = daemon(false, {
    enabled: false, active_ping: false, consent_required: true, consent: null, notice_due: true,
  });
  let release = () => {};
  pauseCountUpdate(() => new Promise((resolve) => { release = resolve; }));
  render(<PrivacyNotice client={client} onOpenPolicy={() => {}} />);
  const turnOn = await screen.findByRole("button", { name: "Turn on" });
  await act(async () => { fireEvent.click(turnOn); });
  const requests = vi.spyOn(client, "activePing");

  await act(async () => { window.dispatchEvent(new Event("focus")); });
  expect(requests).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("button", { name: "Turn on" })).toBe(turnOn);
  expect(turnOn).toHaveProperty("disabled", true);

  await act(async () => { release(); });
  expect(status.consent).toBe("granted");
  expect(screen.queryByRole("status")).toBeNull();
});

it.each([
  { optIn: false, code: "privacy_wsl_terminal_required", message: "Run brindle privacy on in your WSL terminal" },
  { optIn: true, code: "privacy_wsl_terminal_required", message: "Run brindle privacy on in your WSL terminal" },
  { optIn: false, code: "privacy_app_unverified", message: "Restart brindle and try again." },
  { optIn: true, code: "privacy_app_unverified", message: "Restart brindle and try again." },
])("shows $code instructions when the daemon refuses the banner action (opt-in: $optIn)", async ({ optIn, code, message }) => {
  const daemonMessage = code === "privacy_wsl_terminal_required"
    ? "Turn this on with brindle privacy on in your WSL terminal"
    : message;
  const { client, status, noticeSeenAtSend } = daemon(false, {
    enabled: !optIn, active_ping: !optIn, consent_required: optIn, consent: null,
  }, { code, message: daemonMessage });
  render(<PrivacyNotice client={client} onOpenPolicy={() => {}} />);
  const banner = await screen.findByRole("status");
  if (optIn) {
    await act(async () => { fireEvent.click(within(banner).getByRole("button", { name: "Turn on" })); });
  } else {
    await advanceFrames();
  }

  const instruction = within(banner).getByRole("alert");
  expect(instruction.textContent).toContain(message);
  expect(status.notice_seen).toBe(false);
  expect(status.consent).toBeNull();
  expect(noticeSeenAtSend).toEqual([]);
});

it.each([
  { optIn: false },
  { optIn: true },
])("shows no banner where the engine has the WSL terminal show the notice (opt-in: $optIn)", async ({ optIn }) => {
  const { client, recorded, noticeSeenAtSend } = daemon(false, {
    notice_in_terminal: true, enabled: !optIn, active_ping: !optIn, consent_required: optIn, consent: null,
  });
  render(<PrivacyNotice client={client} onOpenPolicy={() => {}} />);
  await act(async () => {});
  await advanceFrames();
  expect(screen.queryByRole("status")).toBeNull();
  expect([recorded, noticeSeenAtSend]).toEqual([[], []]);
});

it("holds the notice while the sign-in keeps changing, and shows it once the app comes forward settled", async () => {
  const { client, status } = daemon(false, { notice_held: true });
  render(<PrivacyNotice client={client} onOpenPolicy={() => {}} />);
  await act(async () => {});
  expect(screen.queryByRole("status")).toBeNull();
  // The sign-in settled on an account that never saw it.
  status.notice_held = false;
  await act(async () => { window.dispatchEvent(new Event("focus")); });
  expect(await screen.findByRole("status")).toBeTruthy();
});

it("saves a decline locally and in the engine without acknowledging the policy", async () => {
  const { client, status, recorded, declines } = daemon(false, {
    enabled: false, active_ping: false, consent_required: true, notice_due: true,
  });
  const notice = () => <PrivacyNotice client={client} onOpenPolicy={() => {}} />;
  const first = render(notice());
  const decline = await screen.findByRole("button", { name: "No thanks" });
  await advanceFrames();
  await act(async () => { fireEvent.click(decline); });
  expect(declines()).toBe(1);
  expect(recorded).toEqual([]);
  expect(screen.queryByRole("status")).toBeNull();
  first.unmount();

  const second = render(notice());
  await act(async () => {});
  expect(screen.queryByRole("status")).toBeNull();
  expect(status.consent).toBeNull();
  expect(declines()).toBe(1);
  second.unmount();

  status.policy_version = "2027-01-15";
  await act(async () => { render(notice()); });
  expect(screen.queryByRole("status")).toBeNull();
});

it("keeps the notice hidden if the CLI switched the count off on this install", async () => {
  const { client, recorded } = daemon(false, {
    enabled: false, active_ping: false, consent_required: true, notice_due: false,
  });
  await act(async () => { render(<PrivacyNotice client={client} onOpenPolicy={() => {}} />); });
  expect(screen.queryByRole("status")).toBeNull();
  expect(recorded).toEqual([]);
});

it("shows the unseen notice when the CLI turns counting on after an app decline", async () => {
  const { client, status, recorded } = daemon(false, {
    enabled: false, active_ping: false, consent_required: true, notice_due: true,
  });
  render(<PrivacyNotice client={client} onOpenPolicy={() => {}} />);
  const decline = await screen.findByRole("button", { name: "No thanks" });
  await act(async () => { fireEvent.click(decline); });
  status.notice_due = true;
  await act(async () => { window.dispatchEvent(new Event("focus")); });
  expect(screen.queryByRole("status")).toBeNull();

  Object.assign(status, { consent: "granted", enabled: true, active_ping: true });
  await act(async () => { window.dispatchEvent(new Event("focus")); });
  expect(screen.getByRole("status")).toBeTruthy();
  await advanceFrames();
  expect(recorded).toEqual([privacyPolicy.version]);
});

it("keeps the opt-in choice visible when a decline fails to save", async () => {
  const { client, failDecline } = daemon(false, {
    enabled: false, active_ping: false, consent_required: true,
  });
  failDecline();
  const first = render(<PrivacyNotice client={client} onOpenPolicy={() => {}} />);
  fireEvent.click(await screen.findByRole("button", { name: "No thanks" }));
  expect(await screen.findByRole("alert")).toBeTruthy();
  expect(screen.getByRole("button", { name: "No thanks" })).toHaveProperty("disabled", false);
  first.unmount();

  render(<PrivacyNotice client={client} onOpenPolicy={() => {}} />);
  expect(await screen.findByRole("button", { name: "No thanks" })).toBeTruthy();
});

it("allows a later Settings opt-in after a saved decline", async () => {
  const { client, status, noticeSeenAtSend } = daemon(false, {
    enabled: false, active_ping: false, consent_required: true,
  });
  render(<><PrivacyNotice client={client} onOpenPolicy={() => {}} /><Privacy client={client} /></>);
  const decline = await screen.findByRole("button", { name: "No thanks" });
  await act(async () => { fireEvent.click(decline); });
  await sendActivePingOnUse(client);
  fireEvent.click(screen.getByRole("switch", { name: "Active-install count", checked: false }));
  await screen.findByRole("switch", { name: "Active-install count", checked: true });
  expect(status.consent).toBe("granted");
  expect(noticeSeenAtSend).toEqual([false, true]);
  expect(screen.queryByRole("button", { name: "No thanks" })).toBeNull();
});

it("keeps a Settings turn-on in effect when activity arrives after a failed legacy decline", async () => {
  localStorage.setItem("brindle.privacy.declinedPolicy", privacyPolicy.version);
  const { client, status, failDecline, pauseCountUpdate, openedWithCountOn } = daemon(false, {
    enabled: false, active_ping: false, consent_required: true,
  });
  failDecline();
  let turnOnStarted!: () => void;
  let allowTurnOn!: () => void;
  let allowDecline!: () => void;
  const started = new Promise<void>((resolve) => { turnOnStarted = resolve; });
  const turnOn = new Promise<void>((resolve) => { allowTurnOn = resolve; });
  const decline = new Promise<void>((resolve) => { allowDecline = resolve; });
  pauseCountUpdate((enabled) => {
    if (!enabled) return decline;
    turnOnStarted();
    return turnOn;
  });

  render(<Privacy client={client} />);
  fireEvent.click(await screen.findByRole("switch", { name: "Active-install count", checked: false }));
  await started;
  failDecline(false);
  let opened!: Promise<void>;
  await act(async () => { opened = reportFunnelStep(client, "opened"); });
  await act(async () => { allowTurnOn(); });
  await act(async () => { allowDecline(); await opened; });

  expect(status.consent).toBe("granted");
  expect(openedWithCountOn()).toBe(true);
});

it("distinguishes a failed migration read from a failed decline write", async () => {
  localStorage.setItem("brindle.privacy.declinedPolicy", privacyPolicy.version);
  const { client, failRead, declines } = daemon(false);
  failRead();
  render(<PrivacyNotice client={client} onOpenPolicy={() => {}} />);
  expect((await screen.findByRole("alert")).dataset.state).toBe("load-failed");
  expect(declines()).toBe(0);
});

it("keeps a legacy decline and pauses app reports until the engine can migrate it", async () => {
  const key = "brindle.privacy.declinedPolicy";
  localStorage.setItem(key, privacyPolicy.version);
  const { client, status, declines, noticeSeenAtSend, openedWithCountOn } = daemon(true, {
    supports_legacy_decline: undefined,
  });
  render(<PrivacyNotice client={client} onOpenPolicy={() => {}} />);
  expect((await screen.findByRole("alert")).dataset.state).toBe("engine-upgrade-required");

  await Promise.all([
    sendActivePingOnOpen(client), sendActivePingOnUse(client), reportFunnelStep(client, "opened"),
  ]);
  expect(localStorage.getItem(key)).toBe(privacyPolicy.version);
  expect(declines()).toBe(0);
  expect(noticeSeenAtSend).toEqual([]);
  expect(openedWithCountOn()).toBeUndefined();

  status.supports_legacy_decline = true;
  await act(async () => { window.dispatchEvent(new Event("focus")); });
  expect(screen.queryByRole("alert")).toBeNull();
  expect(localStorage.getItem(key)).toBeNull();
  expect(status.enabled).toBe(false);
  await reportFunnelStep(client, "opened");
  expect(openedWithCountOn()).toBe(false);
});

it.each([
  { consent: null, enabled: false },
  { consent: "granted", enabled: true },
] as const)("migrates an earlier decline before reporting launch, preserving consent $consent", async ({ consent, enabled }) => {
  localStorage.setItem("brindle.privacy.declinedPolicy", privacyPolicy.version);
  const first = daemon(true, { consent, supports_legacy_decline: consent === "granted" ? undefined : true });
  // A legacy decline can already be marked seen and the region can now default to on.
  await reportFunnelStep(first.client, "opened");
  expect(first.openedWithCountOn()).toBe(enabled);
  expect(first.status.enabled).toBe(enabled);
  expect(first.recorded).toEqual([]);
  expect(localStorage.getItem("brindle.privacy.declinedPolicy")).toBeNull();

  // Once handled, a later launch must not apply the old decline again.
  const second = daemon(false);
  await reportFunnelStep(second.client, "opened");
  expect(second.openedWithCountOn()).toBe(true);
});

it("records the notice once nothing covers it without pinging before use", async () => {
  const { client, recorded, noticeSeenAtSend } = daemon(false);
  const view = render(<PrivacyNotice client={client} covered onOpenPolicy={() => {}} />);
  await screen.findByRole("status");
  // The first-run walkthrough lies over it: not seen yet.
  await advanceFrames();
  expect([recorded, noticeSeenAtSend]).toEqual([[], []]);

  view.rerender(<PrivacyNotice client={client} covered={false} onOpenPolicy={() => {}} />);
  await advanceFrames();
  expect([recorded, noticeSeenAtSend]).toEqual([[activePingStatus.policy_version], []]);
});

it.each(["sheet", "menu", "popover"])("restarts notice exposure after an open %s closes", async (overlay) => {
  const { client, recorded } = daemon(false);
  const bounds = new DOMRect(0, 0, 100, 100);
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue(bounds);
  const layout = (open: boolean) => <>
    <PrivacyNotice client={client} onOpenPolicy={() => {}} />
    {open && (overlay === "sheet"
      ? <Sheet fixed label="Details" title="Details" onClose={() => {}}>Details</Sheet>
      : <div role={overlay === "menu" ? "menu" : undefined} data-popover={overlay === "popover" ? "" : undefined}>Details</div>)}
  </>;
  const view = render(layout(false));
  await screen.findByRole("status");
  await advanceFrames(2000);

  view.rerender(layout(true));
  await advanceFrames();
  expect(recorded).toEqual([]);

  view.rerender(layout(false));
  await advanceFrames(2000);
  expect(recorded).toEqual([]);
  await advanceFrames();
  expect(recorded).toEqual([activePingStatus.policy_version]);
});

it("does not acknowledge a daemon policy newer than the one bundled in the app", async () => {
  const { client, status, recorded, noticeSeenAtSend } = daemon(false);
  const view = render(<PrivacyNotice client={client} covered onOpenPolicy={() => {}} />);
  await screen.findByRole("status");
  status.policy_version = "2027-01-15";       // the engine was upgraded while the notice was read

  view.rerender(<PrivacyNotice client={client} covered={false} onOpenPolicy={() => {}} />);
  await advanceFrames();
  expect(status.notice_seen).toBe(false);
  expect([recorded, noticeSeenAtSend]).toEqual([[], []]);
  expect(screen.getByRole("status")).toBeTruthy();
});

it("requires a continuous exposure while the app window is visible and focused", async () => {
  const { client, status } = daemon(false);
  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
  render(<PrivacyNotice client={client} onOpenPolicy={() => {}} />);
  await screen.findByRole("status");
  await advanceFrames();
  expect(status.notice_seen).toBe(false);

  visibility.mockReturnValue("visible");
  fireEvent(document, new Event("visibilitychange"));
  await advanceFrames(2000);
  expect(status.notice_seen).toBe(false);

  vi.mocked(document.hasFocus).mockReturnValue(false);
  fireEvent.blur(window);
  await advanceFrames();
  expect(status.notice_seen).toBe(false);

  vi.mocked(document.hasFocus).mockReturnValue(true);
  fireEvent.focus(window);
  await advanceFrames(2000);
  expect(status.notice_seen).toBe(false);
  await advanceFrames();
  expect(status.notice_seen).toBe(true);
});

it.each([
  ["Active-install count", false],
  ["Share usage counts", true],
] as const)("turning off %s stops usage reporting outside opt-in regions", async (name, countStillEnabled) => {
  const status = { ...activePingStatus, notice_seen: true };
  const fake = new FakeDaemon({ activePing: status });
  render(<Privacy client={fake.client()} />);

  fireEvent.click(await screen.findByRole("switch", { name, checked: true }));
  await screen.findByRole("switch", { name, checked: false });
  expect(status.enabled).toBe(countStillEnabled);
  expect(status.usage_stats).toBe(false);
});

it.each(["environment_opt_out", "repo_airgap"])("turns the count off while %s blocks sending", async (offReason) => {
  const { client, status } = daemon(true, { enabled: false, off_reason: offReason, forget_pending: true });
  render(<Privacy client={client} />);
  const toggle = await screen.findByRole("switch", { name: "Active-install count", checked: true });
  expect(document.querySelector(`[data-state="${offReason}"]`)).toBeTruthy();
  expect(document.querySelector('[data-state="forget-pending"]')).toBeTruthy();
  fireEvent.click(toggle);

  await screen.findByRole("switch", { name: "Active-install count", checked: false });
  expect(status.active_ping).toBe(false);
});

it("shows the disclosures for the new policy alongside its notice", async () => {
  const { client, recorded } = daemon(false);
  render(<><PrivacyNotice client={client} onOpenPolicy={() => {}} /><PrivacyPolicy initiallyOpen /></>);
  await screen.findByRole("status");
  await advanceFrames();
  await waitFor(() => expect(recorded).toEqual([privacyPolicy.version]));

  const facts = {
    "Active-install count": [/once a day per install/, /mac, linux, windows or other/, /major\.minor\.patch/, /first-use steps once each/, /deletes unsent steps/, /marked as staff/, /12 months/, /separate id/, /legitimate interest/, /DO_NOT_TRACK=1/, /worktrees/],
    "Install records": [/pseudonymous/, /keyed hash/, /ISO week/, /random token \(rev\)/, /two separate days/, /25 months/, /35 days/, /42 to 43 days/, /reapply_forgets\.py/, /individual contributions cannot be removed/],
    "Usage counts": [/on by default after the notice/, /brindle usage-stats on/, /sessions started, workers started, reviews run, branches merged, plans proposed and milestone checks run/, /two days of use/, /deduplication marker/, /12 days/, /deletes the local counts/, /150,000 sketch writes/, /40,000 updates a day to the daily totals for rolling 7- and 30-day counts/, /Sec-Fetch-Site/, /<5/, /fewest nonzero contributors/, /numerator or denominator/],
    "Server logs": [/IP address, path and status for 90 days/, /omit the query string and user agent/, /mask share-link tokens/, /first-use step, usage and forget/, /legitimate interest/, /duplicate forwarding headers/, /us-east-1/, /controlled the address/, /only counts/, /own networks/, /AWS WAF/, /up to three hours/],
  };
  for (const [heading, expected] of Object.entries(facts)) {
    const section = screen.getByText(heading, { selector: "summary" });
    const text = section.closest("details")?.textContent;
    for (const fact of expected) expect(text, heading).toMatch(fact);
  }
  const activeInstall = screen.getByText("Active-install count", { selector: "summary" }).closest("details")!;
  expect(activeInstall.textContent).toContain(
    "The background service accepts requests to record the notice, turn on the active-install count or usage counts, or record consent only from the brindle desktop app. It refuses those requests when it detects a coding agent.",
  );
  expect(activeInstall.textContent).toMatch(/in a terminal or in the desktop app.*engine running in WSL.*WSL terminal instead/);
  const changes = screen.getByText("Changes to this page", { selector: "summary" }).closest("details")!;
  expect(within(changes).getByText(/What changed on December 2, 2026.*after a random delay/)).toBeTruthy();
});
