import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { FakeDaemon } from "../test/fakeDaemon";
import { holdMediaWrite } from "../test/mediaSession";
import { SOURCES, readingOf } from "./fixtures";
import { MediaScreen } from "./MediaScreen";
import { disconnectMediaServer } from "./serverSignIn";
import { SourcesView } from "./SourcesView";

afterEach(cleanup);

it("drops a queued rule for the old Encore session", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  const path = "/v1/media/sources/s4/rule";
  const { firstWrite, release, writes } = holdMediaWrite(daemon, path);
  const client = daemon.client();
  render(<MediaScreen enabled client={client} view="sources" />);

  const rule = await screen.findByRole("textbox", { name: "Rule" });
  fireEvent.change(rule, { target: { value: "Background only" } });
  fireEvent.blur(rule);
  await firstWrite;
  fireEvent.change(rule, { target: { value: "Ask me each time" } });
  fireEvent.blur(rule);
  await act(async () => { await disconnectMediaServer(client); });
  await act(async () => release());

  expect(writes).toEqual([path]);
  expect(daemon.mediaRules.s4).toBe("Background only");
  expect(screen.queryByRole("alert")).toBeNull();
});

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
