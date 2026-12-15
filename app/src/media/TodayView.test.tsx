import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { TODAY } from "./fixtures";
import { TodayView } from "./TodayView";

afterEach(cleanup);

const top = (el: Element) => parseFloat((el as HTMLElement).style.top);

it("leads the agenda with every post by time, the held one marked, and lays the day out against the hour scale", () => {
  const { container } = render(<TodayView data={TODAY} />);
  const posts = within(screen.getByRole("region", { name: "Posts" })).getAllByRole("button");
  expect(posts).toHaveLength(TODAY.posts.length);
  expect(posts[0].textContent).toContain(TODAY.posts[0].slots[0].time);
  expect(container.querySelectorAll("[data-held]")).toHaveLength(1);
  expect(within(screen.getByRole("region", { name: "Replies" })).getAllByRole("listitem")).toHaveLength(TODAY.replies.length);
  expect(container.querySelectorAll("[data-event]")).toHaveLength(TODAY.events.length);
  // a platform with something to look at carries its flag, once per place it is shown
  expect(container.querySelectorAll("[data-flag]").length).toBeGreaterThan(0);

  // events sit on the hour scale in time order, and the current-time marker lies between the ones it has passed and not yet
  const marker = container.querySelector(`[data-now="${TODAY.now}"]`)!;
  expect(marker.textContent).toContain(TODAY.now);
  const tops = TODAY.events.map((e) => top(container.querySelector(`[data-event="${e.id}"]`)!));
  expect(tops).toEqual([...tops].sort((a, b) => a - b));
  const passed = TODAY.events.filter((e) => e.time <= TODAY.now).length;
  expect(top(marker)).toBeGreaterThan(tops[passed - 1]);
  expect(top(marker)).toBeLessThan(tops[passed]);
  // the hour lines run 08 to 18 and the marker is below the first
  const hours = [...container.querySelectorAll("[data-hour]")].map((h) => top(h));
  expect(hours.length).toBeGreaterThan(2);
  expect(top(marker)).toBeGreaterThan(hours[0]);
});
