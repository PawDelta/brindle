import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { MediaScreen } from ".";

afterEach(cleanup);

it("shows nothing while Media is off, and its three views once it is on", () => {
  const { container, rerender } = render(<MediaScreen enabled={false} />);
  expect(container.innerHTML).toBe("");

  rerender(<MediaScreen enabled />);
  const nav = screen.getByRole("navigation", { name: "Media" });
  const tabs = Array.from(nav.querySelectorAll("button"));
  expect(tabs).toHaveLength(3);
  expect(tabs[0].getAttribute("aria-current")).toBe("page");
  const seen = tabs.map((t) => {
    fireEvent.click(t);
    return t.getAttribute("aria-current") === "page" && container.querySelector("[data-media] h1")?.textContent;
  });
  expect(new Set(seen).size).toBe(3);
});
