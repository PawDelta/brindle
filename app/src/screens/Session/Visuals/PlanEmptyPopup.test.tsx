import { act, cleanup, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import App from "../../../App";
import { ONBOARDED_KEY } from "../../../api/providers";
import { DeepLinkInbox } from "../../../lib/deeplink";
import { createAppStore } from "../../../store/store";
import { FakeDaemon } from "../../../test/fakeDaemon";
import { connectDaemon, renderApp } from "../../../test/harness";
import { watchInbox } from "../../Inbox/notify";

it.each(["brindle://", "brindle://visual/v_empty"])("keeps the current screen on shell activation with %s", async (url) => {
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
      queued.push(url);
      arrived();
    });

    expect(screen.queryByTestId("deep-link-invalid")).toBeNull();
    expect(screen.getByRole("region", { name: "Inbox" })).toBe(inbox);
  } finally {
    cleanup();
    localStorage.removeItem(ONBOARDED_KEY);
  }
});

it("announces a plan only after its first proposal fills the draft", () => {
  const store = createAppStore();
  const notify = vi.fn();
  const stop = watchInbox(store, { notify, count: () => {} });
  const draft = {
    kind: "visual", visual_kind: "plan", visual_id: "v_empty", reason: "plan is ready",
    agent_id: "sup1", root_id: "sup1", request_id: "1", plan_writing: true,
  } as const;
  try {
    store.dispatch({ type: "snapshot", workspaces: [], inbox: [] });
    store.dispatch({ type: "snapshot", workspaces: [], inbox: [draft] });
    expect(notify).not.toHaveBeenCalled();

    store.dispatch({ type: "snapshot", workspaces: [], inbox: [{ ...draft, request_id: "2", plan_writing: null }] });
    expect(notify).toHaveBeenCalledTimes(1);
  } finally {
    stop();
  }
});
