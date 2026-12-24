import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../api/client";
import { FakeDaemon } from "../test/fakeDaemon";
import { InsightsArea } from "./insights/InsightsArea";
import { ConnectedLaunches, ConnectedResults } from "./launch/ConnectedViews";
import { LAUNCH } from "./launch/fixtures";

afterEach(cleanup);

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
