import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { DraftsView } from "./DraftsView";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { demoMediaReview } from "../../../demo/mediaEmail";
import type { DaemonClient } from "../../api/client";
import { FakeDaemon } from "../../test/fakeDaemon";
import { MediaSidebar } from "../MediaSidebar";
import { CalendarComposer, docOf } from "../composer/CalendarComposer";
import { CalendarArea } from "./CalendarArea";
import { CalendarView } from "./CalendarView";
import { useCalendar } from "./state";
import { CALENDAR, calendarFixture } from "./fixtures";
import type { CalPost } from "./types";

let daemon: FakeDaemon;
let client: DaemonClient;
beforeEach(() => {
  daemon = new FakeDaemon();
  daemon.mediaOn = true;
  daemon.mediaCalendar = calendarFixture();
  client = daemon.client();
});
afterEach(cleanup);

it("keeps a post still waiting for an OK below the now line, though its time has passed", () => {
  const day = CALENDAR.posts.filter((p) => p.id === "c11");
  const waiting: CalPost = { ...day[0], id: "w1", status: "held", slots: [{ platform: "instagram", time: "08:00" }] };
  const { container } = render(<CalendarView data={CALENDAR} posts={[waiting, ...day]} onOpen={() => {}} onWrite={() => {}} />);
  const rows = [...container.querySelector("[data-day='2026-12-14']")!.querySelectorAll("li")];
  expect(rows.map((r) => r.querySelector("[data-status]")?.getAttribute("data-status") ?? "now")).toEqual(["sent", "now", "held"]);
});

it("shows live results for a post that was also previewed on another account", () => {
  const mixed = { ...gone([
    { platform: "x", time: "09:00", state: "sent" },
    { platform: "bluesky", time: "09:01", state: "previewed" },
  ]), stat: "137 views" };
  const view = (post: CalPost) => <CalendarView data={CALENDAR} posts={[post]} onOpen={() => {}} onWrite={() => {}} />;
  const { rerender } = render(view(mixed));
  const row = screen.getByRole("button", { name: new RegExp(mixed.title) });
  expect(row.getAttribute("data-status")).toBe("sent");
  expect(within(row).getByText(mixed.stat)).toBeTruthy();

  const email = demoMediaReview().stories.find((story) => story.email)!.email!;
  rerender(view({ ...mixed, slots: [mixed.slots[1]], email: { ...email, state: "sent" } }));
  expect(row.getAttribute("data-status")).toBe("sent");
});

it("opens as a feed of days, switches to a month and back, and a post opens from either", () => {
  const onOpen = vi.fn();
  const { container, rerender } = render(<CalendarView data={CALENDAR} posts={CALENDAR.posts} onOpen={onOpen} onWrite={() => {}} />);
  // feed: today leads with the line between what has gone out and what has not, and an empty weekend is one row
  const today = container.querySelector("[data-day='2026-12-14']")!;
  const rows = [...today.querySelectorAll("li")];
  const now = rows.findIndex((r) => r.hasAttribute("data-now"));
  expect(rows.slice(0, now).map((r) => r.querySelector("[data-status]")!.getAttribute("data-status"))).toEqual(["sent"]);
  expect(rows.slice(now + 1).length).toBe(4);
  expect(container.querySelector("[data-day='2026-12-12']")!.textContent).toContain("Sun 13");
  expect(container.querySelector("[data-day='2026-12-13']")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: /Holiday opening hours/ }));
  expect(onOpen).toHaveBeenLastCalledWith("c10");

  // month: the same posts in a grid of weeks, today marked, and the month can be turned
  fireEvent.click(screen.getByRole("button", { name: "Month" }));
  expect(screen.getByRole("button", { name: "Month" }).getAttribute("aria-pressed")).toBe("true");
  expect(container.querySelector("[data-day='2026-12-12']")).toBeTruthy();
  expect(container.querySelector("[data-today]")!.getAttribute("data-day")).toBe("2026-12-14");
  expect(screen.getByRole("heading", { level: 1 }).textContent).toContain("December 2026");
  // a day with more than three posts opens the rest in place, and they open like any other
  fireEvent.click(within(container.querySelector("[data-day='2026-12-14']") as HTMLElement).getByRole("button", { name: "+2 more" }));
  fireEvent.click(within(container.querySelector("[data-day='2026-12-14']") as HTMLElement).getByRole("button", { name: /Holiday delivery dates/ }));
  expect(onOpen).toHaveBeenLastCalledWith("c15");
  // the quiet stretch is one band across each week it covers, the spilled-in 1 January included
  const bands = [...container.querySelectorAll("[data-quiet-from]")].map((b) => [b.getAttribute("data-quiet-from"), b.getAttribute("data-quiet-to")]);
  expect(bands).toEqual([["2026-12-24", "2026-12-27"], ["2026-12-28", "2027-01-01"]]);
  fireEvent.click(within(container.querySelector("[data-day='2026-12-17']") as HTMLElement).getByRole("button"));
  expect(onOpen).toHaveBeenLastCalledWith("c18");
  fireEvent.click(screen.getByRole("button", { name: "Next month" }));
  expect(screen.getByRole("heading", { level: 1 }).textContent).toContain("January 2027");
  expect(container.querySelector("[data-today]")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Feed" }));
  expect(container.querySelector("[data-day='2026-12-14']")).toBeTruthy();
  rerender(<CalendarView data={CALENDAR} posts={[]} onOpen={onOpen} onWrite={() => {}} />);
  expect([...container.querySelectorAll<HTMLElement>("[data-day]")].map((day) => day.dataset.day)).toEqual(["2026-12-11", "2026-12-14", "2026-12-15"]);
});

function Shell({ view = "drafts" }: { view?: "calendar" | "drafts" }) {
  const calendar = useCalendar(client, true);
  return (
    <>
      <MediaSidebar view={view} draftCount={calendar.data?.posts.filter((post) => post.status === "draft").length} onView={() => {}} onDev={() => {}} />
      <CalendarArea view={view} calendar={calendar} visit={0} />
    </>
  );
}
const words = (network = "X") => screen.getByRole("textbox", { name: `Post text for ${network}` }) as HTMLTextAreaElement;
const type = (value: string, network = "X") => fireEvent.change(words(network), { target: { value } });
/* Leaving the words keeps the post, as it does for a person. */
const leave = (network = "X") => fireEvent.blur(words(network));
const drafts = () => within(screen.getByRole("list", { name: "Saved drafts" })).getAllByRole("listitem");
const count = () => within(screen.getByRole("navigation", { name: "Media" })).getByRole("button", { name: /Drafts/ }).textContent;
const saved = () => waitFor(() => expect(document.querySelector("[data-save-state=idle]")).toBeTruthy());

it("keeps a draft as it is written and schedules it, across remounts, and takes it off the calendar", async () => {
  render(<Shell />);
  await screen.findByRole("list", { name: "Saved drafts" });
  expect(drafts()).toHaveLength(3);

  fireEvent.click(screen.getByRole("button", { name: "Write a post" }));
  type("Ten things we learned. And a second sentence.");
  leave();
  await saved();
  // writing on keeps the same draft rather than adding another
  type("Ten things we learned. And more.");
  leave();
  await waitFor(() => expect(daemon.mediaCalendarWrites).toHaveLength(2));
  expect(daemon.mediaCalendarWrites.map((w) => w.method)).toEqual(["POST", "PUT"]);
  fireEvent.click(screen.getByRole("button", { name: /Back to/ }));
  await waitFor(() => expect(count()).toContain("4"));

  // away from Media and back: the draft is listed once, and opens with its words
  cleanup();
  render(<Shell />);
  await screen.findByRole("list", { name: "Saved drafts" });
  expect(drafts()).toHaveLength(4);
  fireEvent.click(screen.getByRole("button", { name: /Ten things we learned\./ }));
  expect(words().value).toBe("Ten things we learned. And more.");

  // scheduling takes it off the drafts, and that is kept too
  fireEvent.click(screen.getByRole("button", { name: /^Schedule/ }));
  await screen.findByRole("button", { name: "Write a post" });
  expect(drafts()).toHaveLength(3);
  cleanup();
  render(<Shell view="calendar" />);
  fireEvent.click(await screen.findByRole("button", { name: /Ten things we learned\./ }));
  expect(words().value).toBe("Ten things we learned. And more.");
  fireEvent.click(screen.getByRole("button", { name: "Skip" }));
  await screen.findByRole("button", { name: "Write a post" });
  expect(screen.queryByRole("button", { name: /Ten things we learned\./ })).toBeNull();
});

it("keeps the words in the editor when the engine cannot take them, and saves them once it can", async () => {
  daemon.mediaFailWrites = true;
  render(<Shell />);
  fireEvent.click(await screen.findByRole("button", { name: "Write a post" }));
  type("Does not fit.");
  leave();
  await waitFor(() => expect(document.querySelector("[data-save-state=failed]")).toBeTruthy());
  fireEvent.click(screen.getByRole("button", { name: /^Schedule/ }));
  // scheduling does not close the editor on a post that was not kept
  await screen.findByRole("alert");
  expect(words().value).toBe("Does not fit.");
  expect(within(screen.getByRole("navigation", { name: "Media" })).getByRole("button", { name: /Drafts/ }).textContent).toContain("3");

  daemon.mediaFailWrites = false;
  leave();
  await saved();
  expect(count()).toContain("4");
});

const opened = (post: CalPost, accounts = CALENDAR.accounts) =>
  render(<CalendarComposer post={post} today={CALENDAR.today} accounts={accounts} onSave={vi.fn()} onDone={vi.fn()} />).container;
const gone = (slots: CalPost["slots"]): CalPost => ({
  ...CALENDAR.posts.find((p) => p.id === "c11")!, slots,
  accountSlots: slots.map((s, i) => ({ accountId: `gone-${i}`, dueAt: `2026-12-14T${s.time}:00` })),
});

it("still shows where and when a sent post went after its account is disconnected", () => {
  const container = opened(gone([{ platform: "x", time: "09:04", date: "2026-12-14", state: "sent", handle: "@old" }]), []);
  expect(container.querySelector("[data-platform='x']")).toBeTruthy();
  expect(container.querySelector("[data-card]")!.textContent).toContain("@old");
  expect(container.querySelector("[data-when]")!.textContent).toContain("9:04");
});

it("counts only the recorded sends of a post, and marks the one that failed", () => {
  const container = opened(gone([
    { platform: "x", time: "09:00", date: "2026-12-14", state: "sent" },
    { platform: "bluesky", time: "11:30", date: "2026-12-14", state: "failed" },
  ]));
  const bar = container.querySelector("[data-when]")!;
  expect(bar.textContent).toContain("9:00");
  expect(bar.textContent).not.toContain("11:30");
  expect(bar.querySelectorAll("[role='img']")).toHaveLength(1);
  const failed = container.querySelector<HTMLElement>("[data-platform='bluesky']")!;
  expect(failed.querySelector("[data-dot]")!.getAttribute("data-dot")).toBe("over");
  fireEvent.click(failed);
  expect(container.querySelector("[data-card]")!.textContent).not.toContain("11:30");
});

it("keeps the actual time of a previewed slot while another slot is scheduled", () => {
  const accounts = [
    { id: "x", platform: "x", handle: "@fern" },
    { id: "sky", platform: "bluesky", handle: "@fern.bsky.social" },
  ] as const;
  const date = "2026-12-14";
  const post = {
    ...gone([
      { platform: "x", date, time: "09:04", state: "previewed" },
      { platform: "bluesky", date, time: "10:00" },
    ]),
    status: "scheduled" as const,
    accountSlots: [{ accountId: "x", dueAt: `${date}T08:30:00` }, { accountId: "sky", dueAt: `${date}T10:00:00` }],
  };
  expect(docOf(post, [...accounts], date).targets[0]).toMatchObject({ date, time: "09:04" });
});

it("does nothing on the schedule shortcut for a post that has gone out", () => {
  const sent = CALENDAR.posts.find((p) => p.status === "sent") as CalPost;
  const onSave = vi.fn();
  const onDone = vi.fn();
  const { container } = render(<CalendarComposer post={sent} today={CALENDAR.today} accounts={CALENDAR.accounts} onSave={onSave} onDone={onDone} />);
  // nothing to edit it with, and the card carries the time it went
  expect(container.querySelector("[data-add], [data-primary]")).toBeNull();
  expect(container.querySelector("[data-card]")!.textContent).toContain(sent.slots[0].time.replace(/^0/, ""));
  fireEvent.keyDown(window, { key: "Enter", ctrlKey: true });
  fireEvent.keyDown(window, { key: "Enter", metaKey: true });
  expect(onSave).not.toHaveBeenCalled();
  expect(onDone).not.toHaveBeenCalled();
});

it("keeps one network's own words, named by tab, and gives them up to follow the others again", async () => {
  render(<Shell view="calendar" />);
  fireEvent.click(await screen.findByRole("button", { name: /Gift boxes are in/ }));
  const shared = words().value;

  // Bluesky gets its own words; X keeps the shared ones
  fireEvent.click(screen.getByRole("tab", { name: /^Bluesky/ }));
  fireEvent.click(screen.getByRole("button", { name: "Edit for Bluesky only" }));
  type("Only on Bluesky: 2.14.1 is out.", "Bluesky");
  leave("Bluesky");
  await saved();
  fireEvent.click(screen.getByRole("tab", { name: /^X/ }));
  expect(words().value).toBe(shared);

  cleanup();
  render(<Shell view="calendar" />);
  fireEvent.click(await screen.findByRole("button", { name: /Only on Bluesky|Gift boxes are in/ }));
  fireEvent.click(screen.getByRole("tab", { name: /^Bluesky/ }));
  expect(words("Bluesky").value).toBe("Only on Bluesky: 2.14.1 is out.");
  fireEvent.click(screen.getByRole("tab", { name: /^LinkedIn/ }));
  expect(words("LinkedIn").value).toBe(shared);
  // and the way back to the shared words
  fireEvent.click(screen.getByRole("tab", { name: /^Bluesky/ }));
  fireEvent.click(screen.getByRole("button", { name: "Edit for Bluesky only" }));
  expect(words("Bluesky").value).toBe(shared);
});

it("will not schedule while a network has nothing to post, says why, and the shortcut does not get round it", async () => {
  render(<Shell view="calendar" />);
  fireEvent.click(await screen.findByRole("button", { name: /Gift boxes are in/ }));
  const schedule =() => screen.getByRole("button", { name: /^Schedule/ });
  expect(schedule().getAttribute("aria-disabled")).toBe("false");
  fireEvent.click(screen.getByRole("tab", { name: /^LinkedIn/ }));
  fireEvent.click(screen.getByRole("button", { name: "Edit for LinkedIn only" }));
  type("  ", "LinkedIn");
  expect(schedule().getAttribute("aria-disabled")).toBe("true");
  expect(screen.getByRole("status").textContent).toContain("LinkedIn has nothing to post yet");
  expect(schedule().getAttribute("aria-describedby")).toBe(screen.getByRole("status").id);
  const before = daemon.mediaCalendarWrites.length;
  fireEvent.keyDown(window, { key: "Enter", ctrlKey: true });
  fireEvent.click(schedule());
  expect(daemon.mediaCalendarWrites).toHaveLength(before);
  type("Back.", "LinkedIn");
  expect(schedule().getAttribute("aria-disabled")).toBe("false");
});

it("saves a link without the byte order marks at its ends: the engine would not read a scheme after one", async () => {
  const mark = String.fromCharCode(0xfeff);
  render(<Shell />);
  fireEvent.click(await screen.findByRole("button", { name: "Write a post" }));
  type("x".repeat(2000));
  fireEvent.click(screen.getByRole("button", { name: "Add a link" }));
  fireEvent.change(screen.getByLabelText("Link"), { target: { value: `${mark}https://example.com/path${mark}` } });
  leave();
  await waitFor(() => expect(daemon.mediaCalendar.posts.find((p) => p.text === "x".repeat(2000))?.link).toBe("https://example.com/path"));
});

it("offers no Shorten where the link leaves no room for any of the words, and leaves them as written", async () => {
  const fire = String.fromCodePoint(0x1f525);
  render(<Shell />);
  fireEvent.click(await screen.findByRole("button", { name: "Write a post" }));
  type(fire);
  fireEvent.click(screen.getByRole("button", { name: "Add a link" }));
  // saved with https://, the link is 298 characters: with its blank line it fills Bluesky's 300 before a word is written
  fireEvent.change(screen.getByLabelText("Link"), { target: { value: `example.com/${"a".repeat(278)}` } });
  fireEvent.click(screen.getByRole("tab", { name: /^Bluesky/ }));
  expect(screen.queryByRole("button", { name: /Shorten for/ })).toBeNull();
  expect(words("Bluesky").value).toBe(fire);
});

it("offers Shorten for the network that has a cut, not the first one that is too long with none, and cuts only that one", async () => {
  render(<Shell />);
  fireEvent.click(await screen.findByRole("button", { name: "Write a post" }));
  fireEvent.click(screen.getByRole("button", { name: "Change" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "Post to X" }));
  const long = "a".repeat(3001);
  fireEvent.click(screen.getByRole("tab", { name: /^Bluesky/ }));
  type(long, "Bluesky");
  fireEvent.click(screen.getByRole("button", { name: "Add a link" }));
  // saved with https://, the link is 298 characters: it fills Bluesky's 300 with its blank line, so no words fit there
  fireEvent.change(screen.getByLabelText("Link"), { target: { value: `example.com/${"a".repeat(278)}` } });

  expect(screen.queryByRole("button", { name: "Shorten for Bluesky" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Shorten for LinkedIn" }));
  fireEvent.click(screen.getByRole("tab", { name: /^LinkedIn/ }));
  expect(words("LinkedIn").value.length).toBeLessThan(3001);
  fireEvent.click(screen.getByRole("tab", { name: /^Bluesky/ }));
  expect(words("Bluesky").value).toBe(long);
});

it("shows a link without the byte order marks pasted at its ends in the preview", async () => {
  const mark = String.fromCharCode(0xfeff);
  render(<Shell />);
  fireEvent.click(await screen.findByRole("button", { name: "Write a post" }));
  type("Out now.");
  fireEvent.click(screen.getByRole("button", { name: "Add a link" }));
  fireEvent.change(screen.getByLabelText("Link"), { target: { value: `${mark}https://example.com/path${mark}` } });
  expect(document.body.textContent).toContain("example.com/path");
  expect(document.body.textContent).not.toContain(mark);
});

it("takes an emoji from the picker into the words, at the caret", async () => {
  render(<Shell />);
  fireEvent.click(await screen.findByRole("button", { name: "Write a post" }));
  type("ab");
  words().setSelectionRange(1, 1);
  fireEvent.click(screen.getByRole("button", { name: "Add an emoji" }));
  fireEvent.change(screen.getByLabelText("Search emoji"), { target: { value: "fire" } });
  fireEvent.click(await screen.findByRole("button", { name: /^fire$/ }));
  expect(words().value).toBe("a\u{1F525}b");
});

it("draws a saved picture from this computer on its draft row", async () => {
  vi.spyOn(client, "mediaFile").mockResolvedValue(new Blob());
  URL.createObjectURL = () => "blob:kept";
  const post = { ...daemon.mediaCalendar.posts[0], status: "draft" as const, media: [{ kind: "image" as const, url: "brindle-file:kept.png" }] };
  const { container } = render(<DraftsView posts={[post]} onOpen={() => {}} onWrite={() => {}} onDraft={async () => {}} client={client} />);
  await waitFor(() => expect(container.querySelector("img.m-photo")?.getAttribute("src")).toBe("blob:kept"));
});
