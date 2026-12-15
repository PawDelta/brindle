import { connectDaemon, renderApp } from "../test/harness";
import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../App";
import type { SessionDTO } from "../api/schema";
import { ONBOARDED_KEY } from "../api/providers";
import { FakeDaemon } from "../test/fakeDaemon";
import { REPO, root } from "../test/fixtures";

vi.mock("../components/PtyTerminal", () => import("../test/panes"));

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem(ONBOARDED_KEY, "1");
});
afterEach(cleanup);

const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: Date.now() / 1000 - 600, goal: "Ship ls --json" };

function open(route: Parameters<typeof App>[0]["initialRoute"]) {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
  const { client, store, sync } = connectDaemon(daemon);
  renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={route} />);
  return screen.findByRole("complementary", { name: "Sidebar" });
}

it("keeps Media out of the app while its switch is off, even on its route", async () => {
  const side = await open({ screen: "media" });
  expect(within(side).queryByTestId("media-link")).toBeNull();
  expect(document.querySelector("[data-media]")).toBeNull();
});

it("turns on from Settings › General: Media shows in the sidebar and its views open, and turning it off hides it again", async () => {
  const side = await open({ screen: "settings", tab: "general" });
  const media = await screen.findByRole("switch", { name: "Media" });
  expect(media.getAttribute("aria-checked")).toBe("false");
  expect(within(side).queryByTestId("media-link")).toBeNull();

  // on, then off, then on again: the sidebar's link follows the switch each time
  fireEvent.click(media);
  expect(media.getAttribute("aria-checked")).toBe("true");
  expect(within(side).queryByTestId("media-link")).toBeTruthy();
  fireEvent.click(media);
  expect(media.getAttribute("aria-checked")).toBe("false");
  expect(within(side).queryByTestId("media-link")).toBeNull();
  fireEvent.click(media);
  fireEvent.click(within(side).getByRole("button", { name: "← Sessions" }));
  fireEvent.click(await within(side).findByTestId("media-link"));
  const shown = await waitFor(() => {
    const el = document.querySelector<HTMLElement>("[data-media]");
    expect(el).toBeTruthy();
    return el!;
  });
  const tabs = within(within(shown).getByRole("navigation", { name: "Media" })).getAllByRole("button");
  expect(tabs[0].getAttribute("aria-current")).toBe("page");
  const titles = tabs.map((tab) => {
    fireEvent.click(tab);
    return shown.querySelector("h1")!.textContent;
  });
  expect(new Set(titles).size).toBe(3);
});
