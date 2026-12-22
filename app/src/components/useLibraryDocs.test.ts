import { act, renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { expect, it } from "vitest";
import type { AccountInfo, DaemonClient } from "../api/client";
import { createAppStore } from "../store/store";
import { StoreContext } from "../store/useStore";
import { useLibraryDocs } from "./useLibraryDocs";

it("library sidebar designs: nothing is read while the Library is closed, then each design's record, and again when asked", async () => {
  const docs = [1, 2].map((n) => ({ id: `d${n}`, title: `Design ${n}` }));
  let reads = 0;
  const client = {
    docs: () => { reads++; return Promise.resolve({ docs }); },
    doc: (id: string) => (id === "d2" ? Promise.reject(new Error("gone")) : Promise.resolve({ design: { ready: true }, tasks: [{ id: "w1", title: "w1", state: "merged" }] })),
  } as unknown as DaemonClient;
  const { result, rerender } = renderHook(({ active, again }) => useLibraryDocs(client, active, again), { initialProps: { active: false, again: 0 } });
  expect(result.current.docs).toEqual([]);
  rerender({ active: true, again: 0 });
  await act(async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); });
  expect(result.current.docs).toEqual(docs);
  // A detail that can't be read is skipped, not fatal to the rest.
  expect([...result.current.records.keys()]).toEqual(["d1"]);
  expect(result.current.records.get("d1")?.tasks?.[0].state).toBe("merged");
  rerender({ active: true, again: 1 });
  await act(async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); });
  expect(reads).toBe(2);
});

it("an organization switch while the Library is read: the new organization's list is read for it, never the one asked for before", async () => {
  const asked: ((docs: { id: string; title: string }[]) => void)[] = [];
  const client = {
    docs: () => new Promise((answer) => asked.push((docs) => answer({ docs }))),
    doc: () => Promise.resolve({}),
  } as unknown as DaemonClient;
  const store = createAppStore();
  const account = (org: string) => ({ signed_in: true, email: "me@example.com", orgs: [{ id: org, name: org, current: true }] }) as AccountInfo;
  store.dispatch({ type: "account", account: account("org_a") });
  const wrapper = ({ children }: { children: ReactNode }) => createElement(StoreContext.Provider, { value: store }, children);
  const { result } = renderHook(() => useLibraryDocs(client, true), { wrapper });
  act(() => store.dispatch({ type: "account", account: account("org_b") }));
  expect(asked).toHaveLength(2);
  await act(async () => {
    asked[0]([{ id: "a1", title: "Org A's plan" }]);
    for (let i = 0; i < 10; i++) await Promise.resolve();
  });
  expect(result.current.docs).toEqual([]);
  await act(async () => {
    asked[1]([{ id: "b1", title: "Org B's plan" }]);
    for (let i = 0; i < 10; i++) await Promise.resolve();
  });
  expect(result.current.docs.map((d) => d.id)).toEqual(["b1"]);
});
