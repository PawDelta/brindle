import { beforeEach, expect, it, vi } from "vitest";
import type { InboxItemDTO } from "../../api/schema";
import { createAppStore } from "../../store/store";
import { READY_TITLE, watchInbox } from "./notify";

beforeEach(() => localStorage.clear());

it("announces only a PR's opening and its new failure through CI, dismissal, and a push", () => {
  let store = createAppStore();
  const notify = vi.fn();
  const sink = { notify, count: () => {} };
  const snapshot = (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox });
  const opened: InboxItemDTO = {
    kind: "pr_opened", reason: "PR opened", detail: "#587 Ship the change", url: "https://github.com/o/r/pull/587",
    agent_id: "sup1", root_id: "sup1", workspace_id: "proj",
  };
  const failed: InboxItemDTO = {
    ...opened, kind: "pr_failed", reason: "PR needs attention", detail: "The PR's CI checks failed.",
    checks_state: "failed", pr_head_sha: "abc",
  };
  const stop = watchInbox(store, sink);
  snapshot();
  snapshot(opened);
  expect(notify).toHaveBeenCalledTimes(1);
  snapshot({ ...opened, checks_state: "running" });
  snapshot({ ...opened, checks_state: "failed" }); // A worker is still busy.
  expect(notify).toHaveBeenCalledTimes(1);
  snapshot(failed); // Idle, so the failure surfaces.
  expect(notify).toHaveBeenCalledTimes(2);
  snapshot(); // The person dismisses the failure card.
  snapshot({ ...opened, checks_state: "failed" }); // A worker picks it up again.
  expect(notify).toHaveBeenCalledTimes(2);

  snapshot(); // The push is visible locally before the PR lookup catches up.
  stop();
  store = createAppStore();
  const stopRelaunched = watchInbox(store, sink);
  snapshot();
  snapshot({ ...opened, checks_state: "running" });
  snapshot({ ...opened, checks_state: "passed" });
  expect(notify).toHaveBeenCalledTimes(2);
  stopRelaunched();
});

it("announces a new failure after passing and ignores changes within a failed run", () => {
  const store = createAppStore();
  const notify = vi.fn();
  const opened: InboxItemDTO = { kind: "pr_opened", reason: "PR opened", agent_id: "sup1", workspace_id: "proj", url: "https://github.com/o/r/pull/408" };
  const snapshot = (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox });
  const stop = watchInbox(store, { notify, count: () => {} });

  snapshot(opened);
  expect(notify).toHaveBeenCalledTimes(0);
  // A push temporarily removes even a PR present at initial sync.
  snapshot();
  snapshot({ ...opened });
  expect(notify).toHaveBeenCalledTimes(0);

  // The same session can open another PR without an intervening empty poll.
  const next = { ...opened, url: "https://github.com/o/r/pull/409" };
  snapshot(next);
  expect(notify).toHaveBeenCalledTimes(1);
  snapshot();
  snapshot({ ...next });
  expect(notify).toHaveBeenCalledTimes(1);

  const failed = { ...next, kind: "pr_failed", detail: "test failed" };
  snapshot(failed);
  expect(notify).toHaveBeenCalledTimes(2);
  snapshot(next);
  snapshot();
  snapshot({ ...failed });
  snapshot(next);
  expect(notify).toHaveBeenCalledTimes(2);
  snapshot({ ...failed, detail: "lint failed", pr_head_sha: "def" });
  expect(notify).toHaveBeenCalledTimes(2);
  snapshot({ ...next, checks_state: "passed" });
  snapshot(failed);
  expect(notify).toHaveBeenCalledTimes(3);
  stop();
});

it("remembers an open PR after hundreds of later openings and a relaunch", () => {
  let store = createAppStore();
  const notify = vi.fn();
  const sink = { notify, count: () => {} };
  const snapshot = (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox });
  const opened: InboxItemDTO = { kind: "pr_opened", reason: "PR opened", url: "https://github.com/o/r/pull/1" };
  const later = Array.from({ length: 501 }, (_, index) => ({ ...opened, url: `https://github.com/o/r/pull/${index + 2}` }));
  const stop = watchInbox(store, sink);
  snapshot();
  snapshot(opened);
  snapshot(opened, ...later);
  expect(notify).toHaveBeenCalledTimes(later.length + 1);

  const running: InboxItemDTO = { ...opened, checks_state: "running" };
  snapshot(running, ...later);
  expect(notify).toHaveBeenCalledTimes(later.length + 1);
  stop();

  store = createAppStore();
  const stopRelaunched = watchInbox(store, sink);
  snapshot(...later); // The first PR's card is temporarily absent on launch.
  snapshot(running, ...later);
  expect(notify).toHaveBeenCalledTimes(later.length + 1);
  stopRelaunched();
});

it("remembers a PR failure across relaunches when a worker hides the card", () => {
  const failed = {
    kind: "pr_failed", reason: "PR needs attention", url: "https://github.com/o/r/pull/549",
    detail: "conflicts", pr_head_sha: "abc", request_id: "failure-1",
  };
  const notify = vi.fn();
  const launch = () => {
    const store = createAppStore();
    return {
      stop: watchInbox(store, { notify, count: () => {} }),
      snapshot: (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox }),
    };
  };
  const first = launch();
  first.snapshot();
  first.snapshot(failed);
  expect(notify).toHaveBeenCalledTimes(1);
  first.stop();

  const relaunched = launch();
  relaunched.snapshot();
  relaunched.snapshot(failed);
  expect(notify).toHaveBeenCalledTimes(1);
  relaunched.snapshot({ ...failed, kind: "pr_opened", checks_state: "failed" });
  expect(notify).toHaveBeenCalledTimes(1);
  relaunched.snapshot({ ...failed, pr_head_sha: "def", detail: "new log" });
  expect(notify).toHaveBeenCalledTimes(1);
  // The daemon observed passing even though the dismissed opening was absent.
  relaunched.snapshot({ ...failed, request_id: "failure-2" });
  expect(notify).toHaveBeenCalledTimes(2);
  relaunched.stop();
});

it("announces a prepared PR once per decision across gaps", () => {
  const store = createAppStore();
  const notify = vi.fn();
  const snapshot = (...inbox: InboxItemDTO[]) => store.dispatch({ type: "snapshot", workspaces: [], inbox });
  const stop = watchInbox(store, { notify, count: () => {} });
  const ready = { kind: "pr_ready", reason: "Ready for approval", agent_id: "sup1", request_id: "ready-1" };
  snapshot();
  snapshot(ready);
  snapshot();
  snapshot({ ...ready, detail: "Updated title" });
  expect(notify.mock.calls.map(([title]) => title)).toEqual([READY_TITLE]);
  snapshot({ ...ready, request_id: "ready-2" });
  expect(notify).toHaveBeenCalledTimes(2);
  stop();
});
