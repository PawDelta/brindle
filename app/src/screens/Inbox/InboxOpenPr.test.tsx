import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { inboxMain } from "../../../shots/inbox";
import type { InboxItemDTO } from "../../api/schema";
import { FakeDaemon } from "../../test/fakeDaemon";
import { REPO, root } from "../../test/fixtures";
import { connectDaemon, inTestContext } from "../../test/harness";
import { InboxScreen } from "./InboxScreen";

afterEach(cleanup);

const ready: InboxItemDTO = {
  ...inboxMain.find((item) => item.kind === "pr_ready")!,
  agent_id: "sup1",
  root_id: "sup1",
  workspace_id: root.id,
  request_id: '["sup1", "feature", null, "prep"]:1',
  checks_state: "passed",
};

it("opens the created PR even when the daemon suppresses its follow-up Inbox item", async () => {
  const daemon = new FakeDaemon({
    repos: [{ repo_root: REPO, name: "proj" }],
    sessions: [{ id: "sup1", workspace_id: root.id, profile: "supervisor", status: "idle", mode: "interactive", created_at: 0 }],
    workspaces: [root],
    inbox: [ready],
  });
  const { client, store, sync } = connectDaemon(daemon);
  const openUrl = vi.fn(async (_url: string) => {});
  const openSessionPr = client.openSessionPr.bind(client);
  const open = vi.spyOn(client, "openSessionPr").mockImplementation(async (...args) => {
    const job = await openSessionPr(...args);
    // The real daemon dismisses the newly opened PR for the person who opened it.
    daemon.data.inbox = [];
    return job;
  });
  daemon.readyForPr("sup1");
  render(inTestContext(
    <InboxScreen client={client} refresh={sync.refresh} openUrl={openUrl} />,
    { client, store }, { daemon: true, sessions: true },
  ));

  const row = within(await screen.findByTestId("inbox-row"));
  fireEvent.click(row.getByTestId("open-pr"));

  await waitFor(() => expect(daemon.prs).toHaveLength(1));
  expect(open.mock.calls.map(([rootId]) => rootId)).toEqual(["sup1"]);
  await screen.findByTestId("done-entry");
  expect(openUrl).toHaveBeenCalledWith(daemon.prs[0].url);
});
