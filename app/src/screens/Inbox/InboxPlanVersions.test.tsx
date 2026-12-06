import { connectDaemon, inTestContext } from "../../test/harness";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { InboxItemDTO, SessionDTO } from "../../api/schema";
import { FakeDaemon } from "../../test/fakeDaemon";
import { REPO, root } from "../../test/fixtures";
import { InboxScreen } from "./InboxScreen";

afterEach(cleanup);

/* A plan's cards (docs/design/plan-versions.md): the one a waiting plan gets and the one "Building
   paused" gets both open the reader on that plan, where Build is; no card builds on its own. */

const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: 0, goal: "Ship ls --json" };

it.each<[string, InboxItemDTO]>([
  ["plan", { kind: "plan", agent_id: "sup1", root_id: "sup1", workspace_id: "proj", visual_id: "plan_1", reason: "plan awaiting approval", detail: "Ship it" }],
  ["plan_paused", { kind: "plan_paused", agent_id: "sup1", root_id: "sup1", workspace_id: "proj", visual_id: "plan_1", request_id: "plan_1:4", reason: "A new draft is holding Version 2", detail: "Ship it" }],
])("the %s card opens the reader on its plan and builds nothing itself", async (kind, item) => {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], inbox: [item] });
  const client = daemon.client();
  const { store, sync } = connectDaemon(daemon, client);
  const onOpen = vi.fn();
  render(inTestContext(<InboxScreen client={client} refresh={sync.refresh} onOpen={onOpen} onNavigate={vi.fn()} onOpenRule={vi.fn()} />, { client, store }, { daemon: true, sessions: true }));
  const row = await waitFor(() => {
    const found = document.querySelector<HTMLElement>(`[data-testid="inbox-row"][data-kind="${kind}"]`);
    expect(found).toBeTruthy();
    return found!;
  });
  if (!row.dataset.open) fireEvent.click(within(row).getByTestId("row-summary"));
  expect(within(row).queryByRole("button", { name: /^(build|approve|ask for approval)$/i })).toBeNull();
  const open = within(row).getByRole<HTMLButtonElement>("button", { name: "Open plan" });
  await waitFor(() => expect(open.disabled).toBe(false));
  fireEvent.click(open);
  expect(onOpen).toHaveBeenLastCalledWith("sup1", REPO, "sup1", { kind: "visual", id: "plan_1" });
  expect(daemon.requests.filter((r) => r.method !== "GET" && /\/plans\/plan_1\/(versions|draft|decide)/.test(r.path))).toEqual([]);
  expect(screen.queryByTestId("plan-build")).toBeNull();
});
