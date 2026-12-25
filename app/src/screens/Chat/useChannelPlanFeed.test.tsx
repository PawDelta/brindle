import { act, renderHook, waitFor } from "@testing-library/react";
import type { PropsWithChildren } from "react";
import { expect, it, vi } from "vitest";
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
  const { result, rerender } = renderHook((channel) => useChannelPlanFeed(client, useLibraryChat(), channel), {
    initialProps: { conv: "first", head: 1 },
    wrapper: ({ children }: PropsWithChildren) => inTestStore(children, store),
  });
  await waitFor(() => expect(result.current.titleOnly?.get(title.id)).toBe(title.title));
  expect(result.current.teamIds.has("search")).toBe(true);

  let answer!: (response: Awaited<ReturnType<typeof client.chatChannelPlans>>) => void;
  vi.spyOn(client, "chatChannelPlans").mockImplementationOnce(() => new Promise((resolve) => { answer = resolve; }));
  rerender({ conv: "first", head: 2 });
  rerender({ conv: "second", head: 1 });
  expect(result.current.titleOnly).toBeUndefined();
  expect(result.current.teamIds.size).toBe(0);
  await waitFor(() => expect(result.current.titleOnly?.get(next.id)).toBe(next.title));
  await act(async () => { answer({ plans: [title] }); });
  expect(result.current.titleOnly).toEqual(new Map([[next.id, next.title]]));
  expect(result.current.teamIds).toEqual(new Set(["billing"]));
});
