import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { FakeDaemon } from "../../test/fakeDaemon";
import { ConnectedResults } from "./ConnectedViews";
import { ResultsView } from "./ResultsView";
import type { StoredResults } from "./model";

afterEach(cleanup);

it("updates both the heading and empty history when switching to this week", () => {
  render(<ResultsView data={{ receipts: { today: "Tue", dateLabel: "Dec 15", sends: [], caps: [], resetAt: "" }, digest: null }} />);
  expect(screen.getByRole("heading", { name: /Dec 15/ })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "This week" }));
  expect(screen.queryByRole("heading", { name: /Dec 15/ })).toBeNull();
  expect(screen.getByText("Nothing has gone out yet this week.")).toBeTruthy();
});

const row = (id: string) => document.querySelector(`[data-send="${id}"]`)!.closest("li")!;

async function open(initial?: "digest") {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  const receipt = { day: "Tue", time: "09:00", account: "@team", title: "Update", detail: "", dryRun: false };
  const platforms: NonNullable<StoredResults["digest"]>["platforms"] = [
    { platform: "x", account: "X", posts: 1, views: 1400, likes: 4, reposts: 3, replies: 2, clicks: 1 },
    { platform: "bluesky", account: "Bluesky", posts: 1, views: null, likes: 96, reposts: 3, replies: 2, clicks: null },
  ];
  daemon.mediaResults = {
    receipts: {
      today: "Tue", dateLabel: "Dec 15", caps: [], resetAt: "",
      sends: [
        { ...receipt, id: "s1", draftId: "d1", platform: "x", state: "sent", stats: { views: 1400 } },
        { ...receipt, id: "s4", draftId: "d4", platform: "linkedin", state: "unclear" },
        { ...receipt, id: "s6", draftId: "d6", platform: "bluesky", day: "Mon", state: "sent", stats: platforms[1] },
        { ...receipt, id: "s7", draftId: "d7", platform: "x", state: "sent", dryRun: true, detail: "Dry run" },
      ],
    },
    digest: {
      week: "2026-12-07", range: "Dec 7–13", asOf: "Dec 15", read: false, decision: null,
      figures: [], platforms, worked: [],
      change: { title: "Try a follow-up", why: "", shares: [], note: "", week: [{ day: "Tue", slots: 0, focus: true }],
                proposed: { time: "09:00", platforms: ["x"] } },
    },
  };
  const client = daemon.client();
  const rendered = render(<ConnectedResults client={client} initial={initial} />);
  await act(async () => {});
  return { ...rendered, client };
}

it("shows Bluesky's impressions as missing, never 0, in the receipts, its detail and the digest; X still shows its views", async () => {
  const { container } = await open();
  // today: X reports views, and they are drawn short
  expect(row("s1").querySelector("[data-views]")!.textContent).toBe("1.4k views");
  expect(row("s7").querySelector("[data-state]")?.getAttribute("data-state")).toBe("previewed");
  fireEvent.click(screen.getByRole("button", { name: "This week" }));
  // the week has a sent Bluesky post: its views are missing, and that is not a 0
  const views = row("s6").querySelector("[data-views]")!;
  expect(views.getAttribute("data-views")).toBe("missing");
  expect(views.textContent).not.toMatch(/\d/);
  fireEvent.click(within(row("s6")).getByRole("button"));
  // its detail lists the numbers it does have, and says which it hasn't (views and link clicks)
  expect(container.querySelectorAll('[data-stat="missing"]')).toHaveLength(2);
  expect(container.querySelector('dd:not([data-stat="missing"])')!.textContent).toBe("96");

  fireEvent.click(screen.getByRole("button", { name: "Your week" }));
  const bluesky = container.querySelector('[data-platform-row="bluesky"]')!;
  expect([...bluesky.querySelectorAll("[data-figure=missing]")]).toHaveLength(2);
  expect(bluesky.textContent).not.toMatch(/Views\s*0/);
  expect(container.querySelector('[data-platform-row="x"] [data-figure=missing]')).toBeNull();
});

it("records an unclear send as sent only with a real link, keeps that link as the send's own, and keeps it when the tabs are switched", async () => {
  const { client } = await open();
  // the unclear LinkedIn post opens first, as the day's one open question
  expect(row("s4").querySelector("[data-state]")!.getAttribute("data-state")).toBe("unclear");
  const record = screen.getByRole("button", { name: "Save" }) as HTMLButtonElement;
  const link = screen.getByLabelText("Link to the post");
  // not a link: a script, a bare word, a space inside
  for (const bad of ["", "javascript:alert(1)", "later", "linkedin.com/feed update"]) {
    fireEvent.change(link, { target: { value: bad } });
    expect(record.disabled).toBe(true);
  }
  fireEvent.change(link, { target: { value: " https://www.linkedin.com/feed/update/urn:li:share:9/#top " } }); // as pasted
  expect(record.disabled).toBe(false);
  await act(async () => { fireEvent.keyDown(link, { key: "Enter" }); });     // Enter records it, as Save does
  expect(row("s4").querySelector("[data-state]")!.getAttribute("data-state")).toBe("sent");
  const openLink = () => screen.getByRole("link", { name: /View on/ }).getAttribute("href");
  expect(openLink()).toBe("https://www.linkedin.com/feed/update/urn:li:share:9/");
  const saved = (await client.mediaResults()).receipts.sends.find((send) => send.id === "s4");
  expect(saved?.state).toBe("sent");

  // away and back: the answer is still there
  fireEvent.click(screen.getByRole("button", { name: "Your week" }));
  fireEvent.click(screen.getByRole("button", { name: "What went out" }));
  expect(row("s4").querySelector("[data-state]")!.getAttribute("data-state")).toBe("sent");
  fireEvent.click(within(row("s4")).getByRole("button"));
  expect(openLink()).toBe("https://www.linkedin.com/feed/update/urn:li:share:9/");
});

it("takes or leaves the digest's one change, shows which, and takes it back", async () => {
  const { container, client } = await open("digest");
  const proposed = () => container.querySelector("[data-proposed]")!.getAttribute("data-proposed");
  const decision = () => container.querySelector("[data-decision]")?.getAttribute("data-decision");
  // the picture's accessible label follows the choice: proposed, accepted and deferred read differently
  const label = () => container.querySelector("[data-proposed]")!.closest('[role="img"]')!.getAttribute("aria-label");
  const opened = label();
  expect(proposed()).toBe("open");
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Try it next week" })); });
  const accepted = label();
  expect([proposed(), decision()]).toEqual(["taken", "taken"]);
  expect(screen.queryByRole("button", { name: "Not now" })).toBeNull();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Undo" })); });
  expect([proposed(), decision()]).toEqual(["open", undefined]);
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Not now" })); });
  expect([proposed(), decision()]).toEqual(["left", "left"]);
  expect(new Set([opened, accepted, label()]).size).toBe(3);
  // it holds while the page is switched to the receipts and back
  fireEvent.click(screen.getByRole("button", { name: "What went out" }));
  fireEvent.click(screen.getByRole("button", { name: "Your week" }));
  expect(decision()).toBe("left");
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Mark read" })); });
  expect((await client.mediaResults()).digest).toMatchObject({ decision: "left", read: true });
});
