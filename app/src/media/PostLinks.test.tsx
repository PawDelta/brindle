import { cleanup, createEvent, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { CalendarView } from "./calendar/CalendarView";
import { CALENDAR } from "./calendar/fixtures";
import { TODAY } from "./fixtures";
import { ANALYTICS } from "./insights/analyticsFixture";
import { AnalyticsView } from "./insights/AnalyticsView";
import { PostLink, ViewPost } from "./PostLinks";
import { TodayView } from "./TodayView";

const shell = vi.hoisted(() => ({ desktop: false, open: vi.fn((_url: string) => Promise.resolve()) }));
vi.mock("@tauri-apps/api/core", () => ({ isTauri: () => shell.desktop, invoke: vi.fn() }));
vi.mock("../api/open", () => ({ openExternal: shell.open }));

afterEach(() => { cleanup(); shell.desktop = false; shell.open.mockClear(); });

const URL = "https://x.com/fernhillcoffee/status/1867866400113000448";
const hrefs = (container: HTMLElement) => [...container.querySelectorAll("a")].map((a) => a.getAttribute("href"));

it.each([
  ["with a permalink", URL, [URL]],
  ["without one", undefined, []],
])("links a sent post to the live one in Today and Calendar, %s", (_name, url, links) => {
  const slots = [{ platform: "x" as const, time: "09:00" }];
  const today = render(<TodayView data={{ ...TODAY, events: [], replies: [], posts: [{ ...TODAY.posts[0], sent: true, url, slots }] }} />);
  expect(hrefs(today.container)).toEqual(links);
  cleanup();
  const post = { ...CALENDAR.posts.find((p) => p.id === "c11")!, slots: [{ ...slots[0], url }] };
  const calendar = render(<CalendarView data={CALENDAR} posts={[post]} onOpen={() => {}} onWrite={() => {}} />);
  expect(hrefs(calendar.container)).toEqual(links);
});

it("opens a list of the networks with a known link, from one control, for a post sent to several", () => {
  const { container } = render(<ViewPost of={[{ platform: "x", url: URL }, { platform: "tiktok" }, { platform: "bluesky", url: `${URL}2` }]} />);
  expect(hrefs(container)).toEqual([]);
  fireEvent.click(container.querySelector("[data-view-post]")!);
  expect(hrefs(container)).toEqual([URL, `${URL}2`]);
  fireEvent.keyDown(document.body, { key: "Escape" });
  expect(hrefs(container)).toEqual([]);
});

it.each([
  ["through the shell in the desktop app", true, [[URL]]],
  ["as a plain link on the web", false, []],
])("opens the live post %s", (_name, desktop, opened) => {
  shell.desktop = desktop;
  const link = render(<PostLink platform="x" url={URL} />).container.querySelector("a")!;
  const click = createEvent.click(link);
  fireEvent(link, click);
  expect(shell.open.mock.calls).toEqual(opened);
  expect(click.defaultPrevented).toBe(desktop);
});

it("opens an Insights post title through the desktop shell", () => {
  shell.desktop = true;
  const post = { ...ANALYTICS.posts[0], url: URL };
  render(<AnalyticsView data={{ ...ANALYTICS, posts: [post] }} range={{ days: 30 }}
    onRange={() => {}} platform="all" onPlatform={() => {}} networks={["x"]} />);

  const click = createEvent.click(screen.getByRole("link", { name: post.title }));
  fireEvent(screen.getByRole("link", { name: post.title }), click);
  expect(click.defaultPrevented).toBe(true);
  expect(shell.open).toHaveBeenCalledWith(URL);
});
