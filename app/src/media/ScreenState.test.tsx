import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../api/client";
import { DaemonError } from "../api/errors";
import { FakeDaemon } from "../test/fakeDaemon";
import type { MediaView } from "../routes";
import { MediaScreen } from "./MediaScreen";
import { useCalendar } from "./calendar/state";
import { InsightsArea } from "./insights/InsightsArea";
import { ConnectedHeldLaunches, ConnectedLaunches, ConnectedResults } from "./launch/ConnectedViews";
import { LAUNCH } from "./launch/fixtures";

afterEach(cleanup);

function Screen({ client, view }: { client: DaemonClient; view: MediaView }) {
  const calendar = useCalendar(client, true);
  return <MediaScreen enabled client={client} view={view} calendar={calendar} />;
}

it.each([
  ["accounts", "mediaAccounts"],
  ["setup", "mediaSetup"],
  ["setup", "mediaAccounts"],
  ["today", "mediaToday"],
  ["sources", "mediaSources"],
  ["team", "mediaTeam"],
  ["pause", "mediaPause"],
  ["calendar", "mediaCalendar"],
  ["replies", "mediaOutreach"],
  ["insights", "mediaInsights"],
  ["launches", "mediaLaunches"],
  ["launches", "mediaHeldLaunches"],
  ["held launch", "mediaHeldLaunches"],
  ["sent", "mediaResults"],
] as const)("%s offers one click to sign in only for an expired %s load", async (view, read) => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  for (const code of ["signed_out", "unavailable"]) {
    const client = daemon.client();
    const failure = new DaemonError(code, "could not load", 403);
    vi.spyOn(client, read).mockRejectedValue(failure);
    // A background read must never supply the current screen's error.
    if (view !== "setup") vi.spyOn(client, "mediaSetup").mockRejectedValue(new DaemonError("signed_out", "", 403));
    const page = render(view === "held launch" ? <ConnectedHeldLaunches client={client} /> : <Screen client={client} view={view} />);
    await act(async () => {});
    const state = page.container.querySelector<HTMLElement>("[data-screen-state]");
    const signIn = state && within(state).queryByRole("button", { name: "Sign in to Encore" });
    expect(!!signIn).toBe(code === "signed_out");
    page.unmount();
  }
});

const PAGES: [string, "mediaInsights" | "mediaLaunches" | "mediaResults", (client: DaemonClient) => ReactNode][] = [
  ["Insights", "mediaInsights", (client) => <InsightsArea client={client} onWentOut={() => {}} />],
  ["Launches", "mediaLaunches", (client) => <ConnectedLaunches client={client} />],
  ["Everything that went out", "mediaResults", (client) => <ConnectedResults client={client} />],
];

it.each(PAGES)("%s reads again when a failed load is retried", async (_title, read, page) => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  daemon.mediaHeldLaunches = [{ id: "launch-1", ...LAUNCH }];
  const client = daemon.client();
  const load = vi.spyOn(client, read).mockRejectedValueOnce(new Error("down"));
  render(page(client));
  await act(async () => {});

  fireEvent.click(within(screen.getByRole("alert")).getByRole("button"));
  await act(async () => {});

  expect(load).toHaveBeenCalledTimes(2);
  expect(screen.queryByRole("alert")).toBeNull();
  // the page itself, not the failed or loading card (which also carries its title)
  expect(document.querySelector("[data-screen-state]")).toBeNull();
  expect(screen.getByRole("heading", { level: 1 })).toBeTruthy();
});
