import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { SOURCES, readingOf } from "./fixtures";
import { SourcesView } from "./SourcesView";

afterEach(cleanup);

it("lists public and private sources with their rule, and a suggestion chip rewrites the open rule and its reading", () => {
  const { container } = render(<SourcesView data={SOURCES} />);
  expect(within(screen.getByRole("region", { name: "Public" })).getAllByRole("button")).toHaveLength(SOURCES.sources.filter((s) => s.visibility === "public").length);
  expect(within(screen.getByRole("region", { name: "Private" })).getAllByRole("button")).toHaveLength(SOURCES.sources.filter((s) => s.visibility === "private").length);
  // the first private source opens, with what waits on its rule
  const input = screen.getByRole("textbox") as HTMLInputElement;
  const [blog, , , private1] = SOURCES.sources;
  expect(input.value).toBe(private1.rule);
  expect(within(screen.getByRole("region", { name: "Waiting" })).getAllByRole("listitem")).toHaveLength(2);
  const before = container.querySelector("[data-reading]")!.textContent;

  fireEvent.click(within(screen.getByRole("list", { name: "Suggestions" })).getByRole("button", { name: "Background only" }));
  expect(input.value).toBe("Background only");
  expect(container.querySelector("[data-reading]")!.textContent).not.toBe(before);
  // the edit shows in the list row, and stays when another source is looked at and back
  const row = screen.getAllByRole("button").find((b) => b.getAttribute("aria-current"))!;
  expect(row.querySelector("[data-rule]")!.textContent).toBe("Background only");
  fireEvent.click(screen.getAllByRole("button").find((b) => b.textContent?.includes(blog.detail))!);
  expect(input.value).toBe("Quote freely");
  fireEvent.click(screen.getAllByRole("button").find((b) => b.textContent?.includes(private1.name))!);
  expect(input.value).toBe("Background only");

  // a rule named like a property of every object is an unknown rule, read as one
  fireEvent.change(input, { target: { value: "constructor" } });
  expect(container.querySelector("[data-reading]")!.textContent).toContain(readingOf("Ask me each time"));
});
