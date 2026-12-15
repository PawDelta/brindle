import { act, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import App from "../../../App";
import { ONBOARDED_KEY } from "../../../api/providers";
import { DeepLinkInbox } from "../../../lib/deeplink";
import { FakeDaemon } from "../../../test/fakeDaemon";
import { connectDaemon, renderApp } from "../../../test/harness";

it("keeps the current screen when the shell activates brindle without a document target", async () => {
  const { client, store, sync } = connectDaemon(new FakeDaemon());
  let arrived = () => {};
  const queued: string[] = [];
  const deepLinks = new DeepLinkInbox({
    take: async () => queued.splice(0),
    subscribe: async (notify) => { arrived = notify; },
  });
  localStorage.setItem(ONBOARDED_KEY, "1");
  try {
    renderApp(<App client={client} store={store} refresh={sync.refresh} initialRoute={{ screen: "inbox" }} deepLinks={deepLinks} openUrl={vi.fn(async () => {})} />);
    const inbox = await screen.findByRole("region", { name: "Inbox" });

    await act(async () => {
      queued.push("brindle://"); // `brindle app` opens this URL on Linux.
      arrived();
    });

    expect(screen.queryByTestId("deep-link-invalid")).toBeNull();
    expect(screen.getByRole("region", { name: "Inbox" })).toBe(inbox);
  } finally {
    localStorage.removeItem(ONBOARDED_KEY);
  }
});
