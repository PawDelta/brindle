import { act, renderHook } from "@testing-library/react";
import { createElement, type ReactNode } from "react";
import { expect, it } from "vitest";
import type { AccountInfo } from "../api/client";
import { useLibrarySignIn } from "./libraryReader";
import { createAppStore } from "./store";
import { StoreContext } from "./useStore";

it("the sign-in key follows org_id when the organization list can't be read", () => {
  const store = createAppStore();
  const account = (org_id: string): AccountInfo => ({ signed_in: true, email: "me@example.com", org_id, orgs: [] }) as unknown as AccountInfo;
  store.dispatch({ type: "account", account: account("org_a") });
  const wrapper = ({ children }: { children: ReactNode }) => createElement(StoreContext.Provider, { value: store }, children);
  const { result } = renderHook(() => useLibrarySignIn(), { wrapper });
  const first = result.current;
  act(() => store.dispatch({ type: "account", account: account("org_b") }));
  expect(result.current).not.toBe(first);
});
