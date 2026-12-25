import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { SavedMessagesPolicy } from "./SavedMessagesPolicy";

afterEach(cleanup);

it("disk_member shows named exceptions read-only and clears them when the policy changes", () => {
  const names = ["Avery", "Design"];
  const { container, rerender } = render(<SavedMessagesPolicy mode="except" names={names} />);
  expect(screen.getAllByRole("listitem").map(item => item.textContent)).toEqual(names);
  expect(container.querySelector("button, input, select, textarea, a[href]")).toBeNull();

  rerender(<SavedMessagesPolicy mode="everyone" names={names} />);
  expect(container.querySelector('[data-state="everyone"]')).toBeTruthy();
  expect(screen.queryByRole("list")).toBeNull();

  rerender(<SavedMessagesPolicy mode="blocked" names={names} />);
  expect(container.querySelector('[data-state="blocked"]')).toBeTruthy();
  expect(screen.queryByRole("list")).toBeNull();
});

it("disk_member treats empty or unreadable exceptions as blocked", () => {
  const { container, rerender } = render(<SavedMessagesPolicy mode="except" names={[]} />);
  expect(container.querySelector('[data-state="blocked"]')).toBeTruthy();
  rerender(<SavedMessagesPolicy mode="except" names={["Avery", "  "]} />);
  expect(container.querySelector('[data-state="blocked"]')).toBeTruthy();
  expect(screen.queryByRole("list")).toBeNull();
});
