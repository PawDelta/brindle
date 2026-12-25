import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { AskTeammate } from "./AskTeammate";

afterEach(cleanup);

it("offers nobody when the roster has no plan eligibility and still offers to open sharing", async () => {
  const store = createAppStore();
  const conv = { conv: "c_search", type: "channel" as const };
  store.dispatch({ type: "chat_state", state: { on: true, org: "team", me: { sub: "me" }, conversations: [conv] } });
  const chat = store.getState().chat;
  const onShare = vi.fn();
  const chatMembers = vi.fn(async () => ({ members: [{ sub: "other", name: "Other" }] }));
  const chatAskTeammate = vi.fn();
  render(<StoreContext.Provider value={store}><AskTeammate client={{ chatMembers, chatAskTeammate }}
    docId="doc_plan" title="Plan" convs={[conv]} conversation={conv.conv} onShare={onShare}
    account={{ org: "team", sub: "me", gen: chat.gen }} /></StoreContext.Provider>);
  fireEvent.click(screen.getByRole("button", { name: "Ask a teammate…" }));
  const share = await screen.findByRole("button", { name: "Open the plan to share it" });
  expect(screen.queryByRole("radio")).toBeNull();
  expect((screen.getByRole("button", { name: "Ask" }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(share);
  expect(onShare).toHaveBeenCalled();
});
