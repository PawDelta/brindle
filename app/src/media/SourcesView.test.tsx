import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { FakeDaemon } from "../test/fakeDaemon";
import { holdMediaWrite } from "../test/mediaSession";
import { SOURCES, readingOf } from "./fixtures";
import { MediaScreen } from "./MediaScreen";
import { SourcesView } from "./SourcesView";

afterEach(cleanup);

it("opens Add source from MediaScreen, dismisses it with Escape, and lists the saved address", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  const path = "/v1/media/sources";
  const { firstWrite, writes, release } = holdMediaWrite(daemon, path);
  render(<MediaScreen enabled client={daemon.client()} view="sources" />);

  const opener = await screen.findByRole("button", { name: "Add source" });
  const address = () => screen.queryByRole("textbox", { name: "Feed or website address" });
  fireEvent.click(opener);
  expect(address()).toBe(document.activeElement);
  fireEvent.keyDown(address()!, { key: "Escape" });
  expect(address()).toBeNull();

  fireEvent.click(opener);
  const name = "example.com/news";
  fireEvent.change(address()!, { target: { value: name } });
  const submit = screen.getByRole<HTMLButtonElement>("button", { name: "Add" });
  fireEvent.click(submit);
  await firstWrite;
  fireEvent.submit(submit.form!);
  expect(writes).toEqual([path]);
  await act(async () => release());
  expect(await within(screen.getByRole("region", { name: "Public" })).findByText(name)).toBeTruthy();
  expect(address()).toBeNull();
});

it.each(["an invalid address", "a store that changed elsewhere"])("keeps the typed address and allows another attempt after Add source fails (%s)", async (reason) => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  if (reason !== "an invalid address") {
    const fetch = daemon.fetch;
    daemon.fetch = async (url, init) => init?.method === "POST" && new URL(String(url)).pathname === "/v1/media/sources"
      ? Response.json({ error: { code: "media_store_changing", message: "The Media store changed." } }, { status: 409 })
      : fetch(url, init);
  }
  render(<MediaScreen enabled client={daemon.client()} view="sources" />);

  fireEvent.click(await screen.findByRole("button", { name: "Add source" }));
  const address = screen.getByRole<HTMLInputElement>("textbox", { name: "Feed or website address" });
  const submit = screen.getByRole<HTMLButtonElement>("button", { name: "Add" });
  fireEvent.change(address, { target: { value: "localhost" } });
  fireEvent.click(submit);
  expect(address.disabled).toBe(true);
  expect(submit.disabled).toBe(true);
  await screen.findByRole("alert");
  expect(address.value).toBe("localhost");
  expect(submit.disabled).toBe(false);
});

it.each([false, true])("keeps the saved rule baseline only if the Encore session survives (disconnect fails: %s)", async (disconnectFails) => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  const path = "/v1/media/sources/s4/rule";
  const { firstWrite, writes, disconnectAroundReply } = holdMediaWrite(daemon, path, disconnectFails);
  const client = daemon.client();
  render(<MediaScreen enabled client={client} view="sources" />);

  const rule = await screen.findByRole("textbox", { name: "Rule" });
  fireEvent.change(rule, { target: { value: "Background only" } });
  fireEvent.blur(rule);
  await firstWrite;
  const editAgain = () => {
    fireEvent.change(rule, { target: { value: "Ask me each time" } });
    fireEvent.blur(rule);
  };
  if (!disconnectFails) editAgain();
  await disconnectAroundReply(client);
  if (disconnectFails) await act(async () => editAgain());

  expect(writes).toEqual(disconnectFails ? [path, path] : [path]);
  expect(daemon.mediaRules.s4).toBe(disconnectFails ? "Ask me each time" : "Background only");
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
