import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { MediaTopicsDTO } from "../../api/schema";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { FakeDaemon } from "../../test/fakeDaemon";
import { MediaScreen } from "../MediaScreen";

afterEach(cleanup);

/* One accepted-able suggestion whose draft (draft-1, X) sits beside the runner's own X draft for the same source. */
function setup(draftReply: () => Promise<Response> | Response) {
  const daemon = new FakeDaemon({});
  daemon.mediaOn = true;
  daemon.mediaReviewData.stories = [
    { id: "story", title: "SQLite backups", sources: [], versions: [
      { draftId: "ordinary", revision: 1, platform: "x", time: "", limit: 280, text: "The runner's own post." },
    ] },
    { id: "story:topic:s1", title: "SQLite backups", sources: [], versions: [
      { draftId: "draft-1", revision: 1, platform: "x", time: "", limit: 280, text: "Backups now run automatically." },
    ] },
  ];
  const suggestion: MediaTopicsDTO["suggestions"][number] = {
    id: "s1", topicId: "t1", title: "SQLite backups", kind: "evergreen", reason: "Matches your industry",
    choices: { platform: "x", format: "text", weekday: 1, hour: 9, length: 100, hashtagCount: 0, mentionCount: 0, tone: null },
    score: 0.9,
  };
  const fetch = daemon.fetch;
  vi.spyOn(daemon, "fetch").mockImplementation(async (input, init) => {
    const path = new URL(String(input)).pathname;
    if (path === "/v1/media/topics") return Response.json({ suggestions: [suggestion] });
    if (path === "/v1/media/topics/s1/decision" && init?.method === "PUT") return Response.json({ id: "s1", decision: "accepted" });
    if (path === "/v1/media/topics/s1/draft" && init?.method === "POST") return draftReply();
    return fetch(input, init);
  });
  return { daemon, client: daemon.client() };
}

const made = () => Response.json({ id: "draft-1", platform: "x", text: "Backups now run automatically.", revision: 1 });

async function acceptAndDraft() {
  const card = within(screen.getByRole("region", { name: "Suggested topics" }));
  expect(card.queryByRole("button", { name: /draft this/i })).toBeNull();
  fireEvent.click(card.getByRole("button", { name: /accept/i }));
  // the idea stays, now offering the draft
  fireEvent.click(await card.findByRole("button", { name: /draft this/i }));
}

it("keeps an accepted suggestion with Draft this, which opens that draft, not the runner's, in the composer", async () => {
  const { daemon, client } = setup(made);
  await act(async () => { render(<MediaScreen enabled client={client} view="today" />); });
  await acceptAndDraft();
  const box = await screen.findByRole("textbox", { name: "Post text for X" });
  expect(box.textContent).toContain("Backups now run automatically.");
  fireEvent.click(screen.getByRole("button", { name: "Approve" }));
  // the daemon holds the decision on the returned draft, and none on the runner's
  await waitFor(() => expect(daemon.mediaReviewDecision("draft-1")?.state).toBe("scheduled"));
  expect(daemon.mediaReviewDecision("ordinary")).toBeUndefined();
});

it("does not open the composer when the draft finishes after the card was left", async () => {
  let release: (reply: Response) => void = () => {};
  const { client } = setup(() => new Promise<Response>((resolve) => { release = resolve; }));
  const drafting = vi.spyOn(client, "draftMediaTopic");
  const { rerender } = await act(async () => render(<MediaScreen enabled client={client} view="today" visit={0} />));
  await acceptAndDraft();
  await waitFor(() => expect(drafting).toHaveBeenCalled());
  // Today is visited again while Media is still writing: the card is replaced
  await act(async () => { rerender(<MediaScreen enabled client={client} view="today" visit={1} />); });
  expect(screen.getByRole("region", { name: "Suggested topics" })).toBeTruthy();
  release(made());
  await act(async () => { await drafting.mock.results[0].value; });
  expect(screen.queryByRole("textbox", { name: "Post text for X" })).toBeNull();
  expect(screen.getByRole("region", { name: "Suggested topics" })).toBeTruthy();
});

it("shows the network omission on the accepted topic without opening a composer", async () => {
  const reason = "Media couldn’t fit the draft for X.";
  const { client } = setup(() => Response.json({ error: { code: "media_target_omitted", message: reason } }, { status: 409 }));
  await act(async () => { render(<MediaScreen enabled client={client} view="today" />); });
  await acceptAndDraft();

  const card = within(screen.getByRole("region", { name: "Suggested topics" }));
  expect((await card.findByRole("status")).textContent).toBe(reason);
  expect(card.queryByRole("alert")).toBeNull();
  expect(screen.queryByRole("textbox", { name: "Post text for X" })).toBeNull();
});

it("updates Today from the draft event and replaces a queued topic notice when drafting fails", async () => {
  const { daemon, client } = setup(() => Response.json({ status: "queued" }, { status: 202 }));
  const store = createAppStore();
  const posts = daemon.mediaToday.posts;
  daemon.mediaToday = { ...daemon.mediaToday, posts: [], drafting: true };
  await act(async () => {
    render(<StoreContext.Provider value={store}><MediaScreen enabled client={client} view="today" /></StoreContext.Provider>);
  });
  const area = within(screen.getByRole("region", { name: "Posts" }));
  expect(area.getByRole("status")).toBeTruthy();
  await acceptAndDraft();
  const card = within(screen.getByRole("region", { name: "Suggested topics" }));
  expect(await card.findByRole("status")).toBeTruthy();

  const publish = (id: number, kind: string, payload: Record<string, unknown> = {}) => store.dispatch({
    type: "stream", message: { type: "event", id, kind, payload, ts: 0, repo_root: null,
      root_id: null, agent_id: null, workspace_id: null, task_id: null },
  });
  daemon.mediaToday = { ...daemon.mediaToday, posts, drafting: false };
  await act(async () => {
    publish(1, "media.drafts_changed");
    publish(2, "media.topic_draft_finished", { suggestionId: "s1", error: "The topic needs a connected account." });
  });
  expect(await area.findByRole("list")).toBeTruthy();
  expect(await card.findByRole("alert")).toBeTruthy();
  expect(card.queryByRole("status")).toBeNull();
});
