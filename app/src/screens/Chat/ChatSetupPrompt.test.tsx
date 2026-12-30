import { cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import App from "../../App";
import { ONBOARDED_KEY } from "../../api/providers";
import { FakeDaemon } from "../../test/fakeDaemon";
import { connectDaemon, renderApp } from "../../test/harness";

afterEach(() => {
  cleanup();
  localStorage.clear();
});

it.each(["admin", "member"] as const)("opens Chat before first use for an organization %s", async (role) => {
  localStorage.setItem(ONBOARDED_KEY, "1");
  const daemon = new FakeDaemon({
    account: { signed_in: true, org_id: "team", role },
    chat: { state: { on: false, why_off: "chat_off", org: "team", was_on: false },
      messages: {}, threads: {}, pending: [], members: {}, people: [] },
  });
  const { client, store, sync } = connectDaemon(daemon);
  vi.spyOn(client, "orgSettings").mockResolvedValue({
    org_id: "team", actor_sub: "u_admin", can_edit_org: false, can_edit_groups: true,
    policy: { switches: {}, groups: {} },
    chat: { settings: { team_chat: false }, available: true, version: 0 },
  });
  renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "inbox" }} />);

  const sidebar = await screen.findByRole("complementary", { name: "Sidebar" });
  fireEvent.click(await within(sidebar).findByRole("button", { name: /^Chat/ }));
  const page = await screen.findByRole("region", { name: "Channels" });
  if (role === "member") {
    expect(await within(page).findByText(/ask an organization admin/i)).toBeTruthy();
    expect(within(page).queryByRole("button")).toBeNull();
  } else {
    fireEvent.click(await within(page).findByRole("button", { name: /organization settings/i }));
    expect((await screen.findByRole("tab", { name: "Organization" })).getAttribute("aria-selected")).toBe("true");
    const setting = await screen.findByTestId("org-setting-team_chat");
    fireEvent.click(within(setting).getByRole("button", { name: "Change Team chat" }));
    expect(setting.getAttribute("data-state")).toBe("editing");
  }
});
