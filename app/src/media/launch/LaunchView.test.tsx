import { act, cleanup, fireEvent, render, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { setTimeFormat } from "../../lib/timeFormat";
import { FakeDaemon } from "../../test/fakeDaemon";
import { ConnectedHeldLaunches } from "./ConnectedViews";

beforeEach(() => {
  setTimeFormat("24-hour");
  vi.useFakeTimers();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const NOW = new Date(2026, 11, 17, 10, 5).getTime();
async function open() {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  const at = Date.now();
  daemon.mediaHeldLaunches = [{
    id: "release", title: "Release", dateLabel: "", pinnedBy: "", pinnedOn: "", rule: "After release v2",
    handles: { x: "@team", bluesky: "@team.test" },
    release: { repo: "team/product", tag: "v2", state: "waiting", checkedAt: at - 60_000, nextCheckAt: at + 9 * 60_000 },
    posts: (["held", "draft", "held"] as const).map((status, i) => ({
      id: String(i), time: "11:00", title: `Post ${i}`, body: "The update is ready.", kind: "text",
      status, from: "Release", previews: [{ platform: "x" as const, posts: ["The update is ready."] }],
      slots: (["x", "bluesky"] as const).map((platform) => ({ platform, summary: "Post", length: 20, limit: 280 })),
    })),
  }];
  const client = daemon.client();
  const rendered = render(<ConnectedHeldLaunches client={client} />);
  await act(async () => {});
  return { ...rendered, daemon, client };
}

const statuses = (container: HTMLElement) => [...container.querySelectorAll("[data-status]")].map((r) => r.getAttribute("data-status"));
const release = (container: HTMLElement) => act(async () => { fireEvent.click(within(container).getByRole("button", { name: "Lift the hold" })); });

it("holds the launch's posts until the release, and releasing it by hand moves the held ones to scheduled and leaves a draft alone", async () => {
  vi.setSystemTime(NOW);
  const { container, client } = await open();
  expect(statuses(container)).toEqual(["held", "draft", "held"]);
  const card = within(container).getByRole("region", { name: "Launch hold" });
  expect(card.getAttribute("data-release")).toBe("waiting");
  // the countdown counts from the deadline the engine reports, against the time it is handed
  expect(card.querySelector("[data-countdown]")!.getAttribute("data-countdown")).toBe("9");
  // the selected post's platforms each wait on the release
  expect(container.querySelectorAll('[data-slot-state="held"]')).toHaveLength(2);
  // the preview is the engine's account, never the demo's brand
  expect(within(container).getByRole("complementary", { name: "Preview" }).textContent).not.toContain("Fernhill");

  await release(container);
  const { launches: [saved] } = await client.mediaHeldLaunches();
  expect(saved.posts.map((post) => post.status)).toEqual(["scheduled", "draft", "scheduled"]);
  expect(statuses(container)).toEqual(["scheduled", "draft", "scheduled"]);
  expect(card.getAttribute("data-release")).toBe("out");
  // nothing waits any more: no release button, and the post's platforms show their times
  expect(within(container).queryByRole("button", { name: "Lift the hold" })).toBeNull();
  expect(container.querySelectorAll('[data-slot-state="held"]')).toHaveLength(0);
});

it("puts the held posts back when the engine refuses the release, and says so", async () => {
  vi.setSystemTime(NOW);
  const { container, daemon } = await open();
  daemon.mediaOn = false;
  await release(container);
  expect(statuses(container)).toEqual(["held", "draft", "held"]);
  expect(container.querySelector("[data-failed]")).toBeTruthy();
});

const at = (h: number, m: number) => new Date(2026, 11, 17, h, m).getTime();
const countdown = (c: HTMLElement) => c.querySelector("[data-countdown]")!;
const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
const check = (c: HTMLElement) => act(async () => { fireEvent.click(within(c).getByRole("button", { name: "Check again" })); });

it("counts the release's countdown down as the clock moves, without a click, and a check restarts it", async () => {
  vi.setSystemTime(at(10, 5));
  const { container } = await open();
  expect(countdown(container).getAttribute("data-countdown")).toBe("9");
  await advance(5 * 60_000);
  expect(countdown(container).getAttribute("data-countdown")).toBe("4");
  // past its deadline it is due, not negative
  await advance(6 * 60_000);
  expect(countdown(container).getAttribute("data-countdown")).toBe("0");
  // a check now looks at the release and sets the next deadline ten minutes on
  await check(container);
  expect(countdown(container).getAttribute("data-countdown")).toBe("10");
  expect(countdown(container).textContent).toContain("10:16");
  await advance(3 * 60_000);
  expect(countdown(container).getAttribute("data-countdown")).toBe("7");
  // and a release by hand then stays
  await release(container);
  expect(statuses(container)).toEqual(["scheduled", "draft", "scheduled"]);
  expect(container.querySelector("[data-countdown]")).toBeNull();
});

it("counts correctly across midnight: a check at 23:55 is due at 00:05 the next day, not at once", async () => {
  vi.setSystemTime(at(23, 50));
  const { container } = await open();
  await advance(5 * 60_000);
  await check(container);
  expect(countdown(container).getAttribute("data-countdown")).toBe("10");
  expect(countdown(container).textContent).toContain("23:55");
  await advance(7 * 60_000); // 00:02
  expect(countdown(container).getAttribute("data-countdown")).toBe("3");
  await advance(3 * 60_000);
  expect(countdown(container).getAttribute("data-countdown")).toBe("0");
});
