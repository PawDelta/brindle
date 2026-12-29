import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { TODAY } from "./fixtures";
import { TodayView } from "./TodayView";

afterEach(() => { cleanup(); vi.useRealTimers(); });

it("on an empty day says so in place of blank cards, and leaves listing what was sent to Results", () => {
  const onResults = vi.fn();
  const onReview = vi.fn();
  // the count is by when a post was sent; the events here are by the day each was due, so they can't list it
  render(<TodayView data={{ ...TODAY, posts: [], events: [], replies: [], sentToday: 2 }} onResults={onResults} onReview={onReview} />);
  for (const name of ["Posts", "Replies"]) {
    const region = screen.getByRole("region", { name });
    expect(region.querySelector("[data-empty]")).toBeTruthy();
    expect(within(region).queryByRole("list")).toBeNull();
  }
  // Review holds things Today doesn't count, so it opens from an empty day too
  fireEvent.click(screen.getByRole("button", { name: /^Review/ }));
  expect(onReview).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: /Sent today/ }));
  expect(onResults).toHaveBeenCalledTimes(1);
});

it("moves the now line through the time-ordered agenda as the minutes pass", () => {
  vi.useFakeTimers();
  const events = [["a", "10:00"], ["b", "10:20"], ["c", "10:10"]].map(([id, time]) => ({ ...TODAY.events[1], postId: undefined, id, time }));
  const { container } = render(<TodayView data={{ ...TODAY, now: "10:09", posts: [], events }} />);
  const order = () => [...container.querySelectorAll<HTMLElement>("[data-event], [data-now]")].map((r) => r.dataset.event ?? "now");
  expect(order()).toEqual(["a", "now", "c", "b"]);
  act(() => { vi.advanceTimersByTime(60_000); });
  expect(order()).toEqual(["a", "c", "now", "b"]);
});

it("marks an Instagram or Facebook post's row with its network", () => {
  for (const [platform, name] of [["instagram", "Instagram"], ["facebook", "Facebook"]] as const) {
    render(<TodayView data={{ ...TODAY, events: [], replies: [], posts: [{ ...TODAY.posts[0], slots: [{ platform, time: "" }] }] }} />);
    expect(within(screen.getByRole("region", { name: "Posts" })).getByRole("img", { name })).toBeTruthy();
    cleanup();
  }
});

it("shows a post that has gone out as sent, with its network and time in the agenda", () => {
  const post = { ...TODAY.posts[0], id: "gone", held: false, scheduled: false, sent: true, slots: [{ platform: "instagram" as const, time: "08:06" }] };
  const event = { id: "gone-e", postId: post.id, time: "08:06", title: "Account-specific title", done: true, slots: [{ platform: "instagram" as const, time: "" }] };
  const { container } = render(<TodayView data={{ ...TODAY, posts: [post], events: [event] }} />);
  expect(container.querySelector("[data-sent]")).toBeTruthy();
  expect(container.querySelector("[data-scheduled]")).toBeNull();
  expect(container.querySelector("[data-event='gone-e']")).toBeNull();
  const shown = within(container.querySelector<HTMLElement>("[data-sent]")!.closest("li")!);
  expect(shown.getByRole("img", { name: "Instagram" })).toBeTruthy();
  expect(shown.getByText("08:06")).toBeTruthy();
});

it("leads the agenda with every post by time, the held one marked, and lists everything coming up", () => {
  const [first, ...rest] = TODAY.posts;
  const flaggedSlot = { ...first.slots[0], flagged: true };
  const { container } = render(<TodayView data={{ ...TODAY, posts: [{ ...first, slots: [flaggedSlot, ...first.slots.slice(1)] }, ...rest] }} />);
  const posts = within(screen.getByRole("region", { name: "Posts" })).getAllByRole("button");
  expect(posts).toHaveLength(TODAY.posts.length);
  expect(posts[0].textContent).toContain(TODAY.posts[0].slots[0].time);
  expect(container.querySelectorAll("[data-held]")).toHaveLength(1);
  expect(within(screen.getByRole("region", { name: "Replies" })).getAllByRole("listitem")).toHaveLength(TODAY.replies.length);
  expect(container.querySelectorAll("[data-event]")).toHaveLength(0);
  // a platform with something to look at carries its flag
  expect(container.querySelectorAll("[data-flag]").length).toBeGreaterThan(0);
  expect(container.querySelector(`[data-now="${TODAY.now}"]`)!.textContent).toContain(TODAY.now);
});
