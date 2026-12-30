import { useState } from "react";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { Plan, ShareAccess } from "../../../api/client";
import { SharePanel, type SharePeopleTarget } from "./SharePanel";

afterEach(cleanup);

const base: Plan = { id: "p1", rev: 1, title: "Design", state: "open", decisions: [], split: [], sections: [],
  session: "boss", created_at: 1, lede: "", markdown: "", queued: 0, shared: true,
  gate: { state: "ready", required: 0, signed: 0, waiting_on: [], reviewers: [] } };

it("says a plan already shared view-only can't be commented on, and changes it to comment in one click", async () => {
  // As the agent's share_plan leaves it: a team, and a person, who may only view.
  const state: ShareAccess = { shared: true, kept_here: null, scopes: [{ kind: "group", id: "platform", access: "view" }, { kind: "group", id: "unknown" }],
    people: [{ sub: "sam", name: null, access: "view", sign_off: null }, { sub: "lee", name: null, access: "view", sign_off: "required" }] };
  const change = vi.fn(async (_sub: string, access) => { state.people[0].access = access; return base; });
  const shareScope = vi.fn(async (_scope, access) => { state.scopes[0].access = access; return base; });
  const target = { members: async () => ({ people: [] }), access: async () => structuredClone(state), change, shareScope } as unknown as SharePeopleTarget;
  function Reader() {
    const [plan, setPlan] = useState(base);
    return <SharePanel plan={plan} target={target} nameOf={(s) => s} onBusy={() => {}} owned visible onClose={() => {}}
      writes={{ begin: () => true, end: (p) => setPlan({ ...(p ?? base) }) }} />;
  }
  await act(async () => render(<Reader />));
  // Not for a signer, nor a team whose level is unknown.
  expect(screen.queryAllByRole("note")).toHaveLength(2);
  for (const who of ["sam", "A team"]) {
    const button = screen.getByRole("button", { name: `Allow ${who} to comment` });
    expect(button.closest("[role=note]")).toBeTruthy();
    await act(async () => fireEvent.click(button));
    expect(screen.queryByRole("button", { name: `Allow ${who} to comment` })).toBeNull();
  }
  expect([change.mock.calls.length, shareScope.mock.calls.length]).toEqual([1, 1]);
  expect(screen.getByTestId("share-person-sam").dataset.access).toBe("comment");
  expect(within(screen.getByTestId("share-scope-group-platform")).getByRole("button", { name: /can do$/ }).textContent).toBe("Can comment");
  expect(screen.queryAllByRole("note")).toHaveLength(0);
});

it("keeps a grant changed since the panel read it: the shortcut only ever raises View", async () => {
  const state: ShareAccess = { shared: true, kept_here: null, scopes: [{ kind: "group", id: "platform", access: "view" }],
    people: [{ sub: "sam", name: null, access: "view", sign_off: null }] };
  const change = vi.fn(async () => base);
  const shareScope = vi.fn(async () => base);
  const target = { members: async () => ({ people: [] }), access: async () => structuredClone(state), change, shareScope } as unknown as SharePeopleTarget;
  await act(async () => render(<SharePanel plan={base} target={target} nameOf={(s) => s} onBusy={() => {}} owned visible onClose={() => {}}
    writes={{ begin: () => true, end: () => {} }} />));
  // Someone else gives both Edit after this panel read View.
  state.people[0].access = "edit";
  state.scopes[0].access = "edit";
  const buttons = ["sam", "A team"].map((who) => screen.getByRole("button", { name: `Allow ${who} to comment` }));
  await act(async () => buttons.forEach((b) => fireEvent.click(b)));
  expect([change.mock.calls.length, shareScope.mock.calls.length]).toEqual([0, 0]);
});
