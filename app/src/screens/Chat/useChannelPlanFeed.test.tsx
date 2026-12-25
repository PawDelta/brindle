import { act, renderHook, waitFor } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { expect, it, vi } from "vitest";
import type { ChatChannelPlansResponse } from "../../api/client";
import { createAppStore } from "../../store/store";
import { inTestStore } from "../../test/harness";
import { FakeDaemon } from "../../test/fakeDaemon";
import { useLibraryChat } from "../Library/useLibraryChat";
import { useChannelPlanFeed } from "./useChannelPlanFeed";

it("drops a former channel's feed on selection and discards its late replacement", async () => {
  const state = { on: true, org: "acme", me: { sub: "me" }, conversations: [{ conv: "first" }, { conv: "second" }] };
  const title = { id: "plan", title: "Private build", can_open: false } as const;
  const next = { id: "next-plan", title: "Billing migration", can_open: false } as const;
  const daemon = new FakeDaemon({ chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [],
    channelTeams: { first: [{ id: "search", name: "Search" }], second: [{ id: "billing", name: "Billing" }] },
    channelPlans: { first: [title], second: [next] },
  } });
  const client = daemon.client();
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state });
  const { result, rerender } = renderHook(({ conv }) => useChannelPlanFeed(client, conv, useLibraryChat()), {
    initialProps: { conv: "first" },
    wrapper: ({ children }: PropsWithChildren) => inTestStore(children, store),
  });
  await waitFor(() => expect(result.current.titles.get(title.id)).toBe(title.title));
  expect(result.current.teamIds.has("search")).toBe(true);

  let answer!: (response: ChatChannelPlansResponse) => void;
  vi.spyOn(client, "chatChannelPlans").mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
  act(() => store.dispatch({ type: "chat_conv", conv: "first", row: { conv: "first", head: 2 } }));
  rerender({ conv: "second" });
  expect(result.current.titles.size).toBe(0);
  expect(result.current.teamIds.size).toBe(0);
  await waitFor(() => expect(result.current.titles.get(next.id)).toBe(next.title));
  await act(async () => { answer({ plans: [title] }); });
  expect(result.current.titles).toEqual(new Map([[next.id, next.title]]));
  expect(result.current.teamIds).toEqual(new Set(["billing"]));
});
