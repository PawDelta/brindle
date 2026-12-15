import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { TODAY } from "./fixtures";
import { TodayView } from "./TodayView";

afterEach(cleanup);

it("leads the agenda with every post by time, the held one marked, and lays the day out beside it", () => {
  const { container } = render(<TodayView data={TODAY} />);
  const posts = within(screen.getByRole("region", { name: "Posts" })).getAllByRole("button");
  expect(posts).toHaveLength(TODAY.posts.length);
  expect(posts[0].textContent).toContain(TODAY.posts[0].slots[0].time);
  expect(container.querySelectorAll("[data-held]")).toHaveLength(1);
  expect(within(screen.getByRole("region", { name: "Replies" })).getAllByRole("listitem")).toHaveLength(TODAY.replies.length);
  expect(container.querySelectorAll("[data-event]")).toHaveLength(TODAY.events.length);
  // a platform with something to look at carries its flag, once per place it is shown
  expect(container.querySelectorAll("[data-flag]").length).toBeGreaterThan(0);
});
