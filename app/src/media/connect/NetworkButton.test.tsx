import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { DaemonClient } from "../../api/client";
import { AccountsView } from "../AccountsView";
import { SetupView } from "../setup/SetupView";
import { PLATFORM_NAMES, type Platform } from "../types";
import { officialConnectSessionChanged, startOfficialConnect, useOfficialConnect } from "./officialConnect";

vi.mock("../../api/open", () => ({ openExternal: async () => {} }));

afterEach(() => {
  cleanup();
  officialConnectSessionChanged();
});

const platforms = Object.keys(PLATFORM_NAMES) as Platform[];
const accounts = platforms.map((platform) => ({
  id: platform, platform, name: PLATFORM_NAMES[platform], group: PLATFORM_NAMES[platform], handle: "",
}));

function clientFor(platform: Platform) {
  return new DaemonClient({ baseUrl: "http://daemon.invalid", token: "test", fetch: async (url) => {
    if (new URL(String(url)).pathname !== `/v1/media/connect/${platform}`) return new Response(null, { status: 404 });
    return Response.json({
      authorize_url: "https://network.example/login",
      expires_at: Math.ceil(Date.now() / 1000) + 60,
      state: "s".repeat(43),
      session: "session",
    });
  } });
}

function SetupLogin({ client }: { client: DaemonClient }) {
  const login = useOfficialConnect();
  return <SetupView data={{ accounts, sources: [], samples: [], neverSay: [], typed: true }}
    login={login} onFinish={async () => {}} onLater={() => {}}
    onConnect={({ id, platform }) => void startOfficialConnect(client, { view: "setup", accountId: id, platform })} />;
}

it.each(platforms)("starts the %s login from its network button in Set up", async (platform) => {
  render(<SetupLogin client={clientFor(platform)} />);
  const list = within(screen.getByRole("region", { name: "Accounts" }));
  const button = list.getByRole("button", { name: new RegExp(`(?:Continue with|Sign in with) ${PLATFORM_NAMES[platform]}$`) });
  fireEvent.click(button);
  await waitFor(() => expect(within(button.closest("li")!).getByRole("status").getAttribute("data-connect-state")).toBe("waiting"));
});

function AccountsLogin({ client }: { client: DaemonClient }) {
  const login = useOfficialConnect();
  return <AccountsView accounts={[{ ...accounts[0], state: "not-connected", settings: [] }]} login={login}
    onConnect={({ id, platform }) => void startOfficialConnect(client, { view: "accounts", accountId: id, platform })} />;
}

it("keeps the Accounts login button and Cancel together while waiting", async () => {
  render(<AccountsLogin client={clientFor("x")} />);
  const details = within(screen.getByRole("region", { name: "X details" }));
  const button = details.getByRole<HTMLButtonElement>("button");
  fireEvent.click(button);
  await waitFor(() => expect(details.getByRole("status").getAttribute("data-connect-state")).toBe("waiting"));

  const row = within(button.parentElement!);
  expect(row.getByRole("status")).toBeTruthy();
  expect(button.disabled).toBe(true);
  fireEvent.click(row.getByRole("button", { name: "Cancel" }));
  expect(details.getByRole("status").getAttribute("data-connect-state")).toBe("cancelled");
  expect(button.disabled).toBe(false);
});
