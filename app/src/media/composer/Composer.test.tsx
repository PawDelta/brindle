import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { demoMediaReview, seedDemoEmail } from "../../../demo/mediaEmail";
import { DaemonClient } from "../../api/client";
import { FakeDaemon } from "../../test/fakeDaemon";
import { holdMediaWrite } from "../../test/mediaSession";
import { BLEND_PICTURE } from "../art";
import { CalendarArea } from "../calendar/CalendarArea";
import { DraftsView } from "../calendar/DraftsView";
import type { CalPost } from "../calendar/types";
import { CalendarComposer } from "./CalendarComposer";
import { calendarFixture } from "../calendar/fixtures";
import { useCalendar } from "../calendar/state";
import { Composer, type ComposerProps } from "./Composer";
import { textFor, type PostDoc } from "./doc";
import { confirmLeave } from "./guard";
import { changeMediaStore } from "../enabled";

afterEach(cleanup);

const target = (platform: "x" | "bluesky" | "linkedin") => ({ platform, on: true, accountId: platform, handle: `@${platform}`, name: "Fernhill", date: "2026-12-16", time: "09:00" });
const doc = (text: string, more: Partial<PostDoc> = {}): PostDoc => ({
  text, link: "", edits: {}, media: [], title: "", thread: [], targets: [target("x"), target("bluesky"), target("linkedin")], ...more,
});
const SHORT = "Winter Blend is back. Cinnamon, a little orange peel, and a lot of cocoa. Come and try it this weekend.";
/* Over X's 280, within Bluesky's 300 and LinkedIn's. */
const LONG = `${SHORT} ${"We roast it fresh every Tuesday. ".repeat(5)}Bring a friend.`;

function setup(text = SHORT, props: Partial<ComposerProps> = {}) {
  const onPrimary = vi.fn(async () => {});
  const onSave = vi.fn(async () => {});
  const onBack = vi.fn();
  render(<Composer doc={doc(text)} accounts={[]} brand="Fernhill" mode="approve" backLabel="Today" onBack={onBack} onPrimary={onPrimary} onSave={onSave} skipLabel="Skip" {...props} />);
  return { onPrimary, onSave, onBack };
}
const words = (network = "X") => screen.getByRole("textbox", { name: `Post text for ${network}` }) as HTMLTextAreaElement;
const approve = () => screen.getByRole("button", { name: "Approve" });
const status = () => screen.getByRole("status");

it("adds a saved email version and shows its inbox preview in the switcher", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  seedDemoEmail(daemon);
  const client = daemon.client();
  function Shell() {
    const calendar = useCalendar(client, true);
    return <CalendarArea view="drafts" calendar={calendar} visit={0} />;
  }
  render(<Shell />);
  fireEvent.click((await screen.findAllByRole("button", { name: "Write a post" }))[0]);
  fireEvent.change(words(), { target: { value: SHORT } });
  fireEvent.click(await screen.findByRole("button", { name: "Add network" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "Email newsletter" }));
  const preview = await screen.findByRole("region", { name: "Email version" });
  const post = (await client.mediaCalendar()).posts.find((item) => item.email);
  expect(post?.text).toBe(SHORT);
  expect(post?.email?.accountId).toBe("mailchimp");
  expect(screen.getByRole("tab", { name: "Email newsletter" }).getAttribute("aria-selected")).toBe("true");
  expect((screen.getByLabelText("Subject") as HTMLInputElement).value).toBe(post?.email?.subject);
  expect((screen.getByLabelText("Preview text") as HTMLInputElement).value).toBe(post?.email?.previewText);
  expect(within(preview).getByRole("img").getAttribute("src")).toBe(BLEND_PICTURE);
  expect(screen.queryByLabelText("Email date")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Change" }));
  const panel = within(screen.getByRole("region", { name: "Where and when" }));
  const date = panel.getByLabelText("Email date");
  const time = panel.getByLabelText("Email time");
  fireEvent.change(date, { target: { value: "2026-12-21" } });
  fireEvent.blur(date, { relatedTarget: time });
  fireEvent.click(time);
  const timeEntry = within(screen.getByRole("dialog", { name: "Email time" })).getByRole("textbox");
  fireEvent.change(timeEntry, { target: { value: "10:15" } });
  fireEvent.keyDown(timeEntry, { key: "Enter" });
  const id = post!.email!.id;
  expect((await client.mediaEmailDraft(id)).at).toBe(post?.email?.at);
  fireEvent.click(screen.getByRole("button", { name: "Change" }));
  expect(screen.queryByLabelText("Email time")).toBeNull();
  await waitFor(async () => expect((await client.mediaEmailDraft(id)).at).toBe(new Date("2026-12-21T10:15").toISOString()));
});

it("opens Accounts from the email destination when no email tool is connected", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  seedDemoEmail(daemon, false);
  const client = daemon.client();
  const onAccounts = vi.fn();
  setup(SHORT, { client, onAccounts, onDraftEmail: async () => { throw new Error("Unexpected draft"); } });
  fireEvent.click(screen.getByRole("button", { name: "Add network" }));
  expect(screen.queryByRole("menuitem", { name: "Email newsletter" })).toBeNull();
  fireEvent.click(await screen.findByRole("menuitem", { name: "Connect an email tool" }));
  expect(onAccounts).toHaveBeenCalledOnce();
  expect(screen.queryByRole("tab", { name: "Email newsletter" })).toBeNull();
});

it.each([false, true, "lost"] as const)("drafts an email version only if the Calendar save's session survives (disconnect fails: %s)", async (disconnectFails) => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  seedDemoEmail(daemon);
  const path = "/v1/media/calendar/drafts";
  const { firstWrite, writes, disconnectAroundReply } = holdMediaWrite(daemon, path, disconnectFails);
  const client = daemon.client();
  function Shell() {
    const calendar = useCalendar(client, true);
    return <CalendarArea view="drafts" calendar={calendar} visit={0} />;
  }
  render(<Shell />);
  fireEvent.click((await screen.findAllByRole("button", { name: "Write a post" }))[0]);
  fireEvent.change(words(), { target: { value: SHORT } });
  fireEvent.click(await screen.findByRole("button", { name: "Add network" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "Email newsletter" }));
  await firstWrite;
  await disconnectAroundReply(client);

  if (disconnectFails === true) expect(screen.getByRole("tab", { name: "Email newsletter" })).toBeTruthy();
  else expect(writes).toEqual([path]);
});

it.each([false, true])("submits the post only if the email edit's session survives (disconnect fails: %s)", async (disconnectFails) => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  seedDemoEmail(daemon);
  daemon.mediaReviewData = demoMediaReview();
  const email = daemon.mediaReviewData.stories[0].email!;
  const path = `/v1/media/email/drafts/${email.id}/decision`;
  const { firstWrite, writes, disconnectAroundReply } = holdMediaWrite(daemon, path, disconnectFails);
  const client = daemon.client();
  const { onPrimary } = setup(SHORT, { client, email });
  fireEvent.click(screen.getByRole("tab", { name: "Email newsletter" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Subject" }), { target: { value: "Edited" } });
  fireEvent.click(approve());
  await firstWrite;
  await disconnectAroundReply(client);

  expect(writes).toEqual([path]);
  expect(onPrimary).toHaveBeenCalledTimes(disconnectFails ? 1 : 0);
});

it("updates the same Calendar draft after its first save returns during a failed disconnect", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  const path = "/v1/media/calendar/drafts";
  const { firstWrite, writes, disconnectAroundReply } = holdMediaWrite(daemon, path, true);
  const client = daemon.client();
  function Shell() {
    const calendar = useCalendar(client, true);
    return <CalendarArea view="drafts" calendar={calendar} visit={0} />;
  }
  render(<Shell />);
  fireEvent.click((await screen.findAllByRole("button", { name: "Write a post" }))[0]);
  fireEvent.change(words(), { target: { value: SHORT } });
  fireEvent.blur(words());
  await firstWrite;
  const saved = daemon.mediaCalendar.posts.find((post) => post.text === SHORT)!;
  await disconnectAroundReply(client);

  const changed = `${SHORT} See you Friday.`;
  await act(async () => {
    fireEvent.change(words(), { target: { value: changed } });
    fireEvent.blur(words());
  });
  expect(writes).toEqual([path, `${path}/${saved.id}`]);
  expect(daemon.mediaCalendar.posts.find((post) => post.id === saved.id)?.text).toBe(changed);
});

it("saves the source of a queued email-only post and shows when it needs approval again", async () => {
  const demo = demoMediaReview().stories[0].email!;
  const email = { ...demo, state: "scheduled" as const, delivery: "queued", dueAt: demo.at };
  const post: CalPost = {
    id: "email-only", revision: 1, title: "Winter Blend", summary: "", kind: "text", status: "scheduled",
    text: SHORT, date: "2026-12-17", slots: [{ platform: "email", time: "09:00" }], email,
  };
  const changed = "The Winter Blend release moved to Friday.";
  render(<CalendarComposer post={post} today="2026-12-15" onDone={() => {}}
    onSave={async (_existing, input) => ({
      ...post, text: input.text, status: "draft", revision: 2,
      email: { ...email, state: "awaiting_approval", delivery: null, dueAt: null, revision: 2, sourceChanged: true },
    })} />);
  const source = screen.getByRole("textbox", { name: "Post text" });
  fireEvent.change(source, { target: { value: changed } });
  fireEvent.blur(source);
  await waitFor(() => expect(screen.getByRole("status").getAttribute("data-state")).toBe("problem"));
  fireEvent.click(screen.getByRole("tab", { name: "Email newsletter" }));
  expect(screen.getByRole("button", { name: "Skip email" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Cancel email" })).toBeNull();
  expect(screen.getByRole("button", { name: "Schedule" }).getAttribute("aria-disabled")).toBe("true");
});

it("keeps editing the source as a draft after cancelling its only queued email", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  seedDemoEmail(daemon);
  const demo = demoMediaReview().stories[0].email!;
  const email = { ...demo, id: "email-post-email-only", state: "scheduled" as const, delivery: "queued", dueAt: demo.at };
  const post: CalPost = {
    id: "email-only", revision: 1, title: "Winter Blend", summary: "", kind: "text", status: "scheduled",
    text: SHORT, date: "2026-12-17", slots: [{ platform: "email", time: "09:00" }], email,
  };
  daemon.mediaReviewData.emails = [email];
  daemon.mediaCalendar.posts = [post];
  const client = daemon.client();
  render(<CalendarComposer client={client} post={post} today="2026-12-15" onDone={() => {}}
    onSave={(existing, input, status) => client.saveMediaCalendarDraft({
      ...input, date: post.date, slots: input.slots ?? [], status,
    }, { id: post.id, revision: existing!.revision! })} />);

  fireEvent.click(screen.getByRole("tab", { name: "Email newsletter" }));
  fireEvent.click(screen.getByRole("button", { name: "Cancel email" }));
  const source = await screen.findByRole("textbox", { name: "Post text" });
  const changed = "The Winter Blend release moved to Friday.";
  fireEvent.change(source, { target: { value: changed } });
  fireEvent.blur(source);
  await waitFor(async () => expect((await client.mediaCalendar()).posts[0]).toMatchObject({ status: "draft", text: changed }));

  fireEvent.click(screen.getByRole("button", { name: "Add network" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "Email newsletter" }));
  await screen.findByRole("region", { name: "Email version" });
  expect((await client.mediaCalendar()).posts[0]).toMatchObject({
    status: "draft", text: changed, email: { state: "awaiting_approval", blocks: [{ type: "paragraph", text: changed }] },
  });
});

it("edits the post where it stands: clicking into the words puts the cursor there and typing changes what every network shows", () => {
  setup();
  const box = words();
  expect(box.readOnly).toBe(false);
  fireEvent.focus(box);
  fireEvent.change(box, { target: { value: "Winter Blend is back this Saturday." } });
  // the drawn post follows the typing, and so does the other networks' tab
  expect(document.querySelector("[data-editable]")!.textContent).toContain("Winter Blend is back this Saturday.");
  fireEvent.click(screen.getByRole("tab", { name: /^LinkedIn/ }));
  expect(words("LinkedIn").value).toBe("Winter Blend is back this Saturday.");
  // a hashtag typed into the words is drawn as one
  fireEvent.change(words("LinkedIn"), { target: { value: "Winter Blend is back #coffee" } });
  expect(document.querySelector("[data-token]")!.textContent).toBe("#coffee");
});

it("blocks Approve for a network that is over its limit, and says which and by how much", () => {
  const { onPrimary } = setup(LONG);
  expect(screen.getByRole("tab", { name: /^X/ }).querySelector("[data-dot]")!.getAttribute("data-dot")).toBe("over");
  expect(screen.getByRole("tab", { name: /^LinkedIn/ }).querySelector("[data-dot]")!.getAttribute("data-dot")).toBe("ok");
  expect(status().textContent).toMatch(/X is \d+ characters too long/);
  expect(status().textContent).toContain("LinkedIn");
  expect(approve().getAttribute("aria-disabled")).toBe("true");
  expect(approve().getAttribute("aria-describedby")).toBe(status().id);
  fireEvent.click(approve());
  fireEvent.keyDown(window, { key: "Enter", metaKey: true });
  expect(onPrimary).not.toHaveBeenCalled();
});

it("Shorten for X fixes the network, keeps the others' words, and Approve then sends what fits", async () => {
  const { onPrimary } = setup(LONG);
  fireEvent.click(screen.getByRole("button", { name: "Shorten for X" }));
  // the change is shown to be kept or undone, and X now has words of its own
  expect(screen.getByRole("button", { name: "Keep" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Keep" }));
  expect(status().getAttribute("data-state")).toBe("ok");
  expect(approve().getAttribute("aria-disabled")).toBe("false");
  fireEvent.click(screen.getByRole("tab", { name: /^LinkedIn/ }));
  expect(words("LinkedIn").value).toBe(LONG);

  await act(async () => { fireEvent.keyDown(window, { key: "Enter", metaKey: true }); });
  expect(onPrimary).toHaveBeenCalledTimes(1);
  const sent = (onPrimary.mock.calls[0] as unknown as [PostDoc])[0];
  expect(textFor(sent, "x").length).toBeLessThanOrEqual(280);
  expect(textFor(sent, "linkedin")).toBe(LONG);
});

it("Ask Media changes the words and shows what changed; Undo puts them back and Keep keeps them", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  daemon.mediaAsk = (text) => text.replace("a lot of cocoa", "plenty of cocoa").replace(" Come and try it this weekend.", "");
  setup(SHORT, { client: daemon.client() });
  fireEvent.click(screen.getByRole("button", { name: "Shorter" }));
  await screen.findByRole("button", { name: "Keep" });
  expect(daemon.mediaAsks).toEqual([{ text: SHORT, request: "Make it shorter", platform: "x" }]);
  // the request is shown as said, words taken out are struck and new ones marked
  expect(document.querySelector("[data-request]")!.textContent).toBe("Make it shorter");
  expect(document.querySelector("[data-removed]")!.textContent).toContain("a lot");
  expect(document.querySelector("[data-added]")!.textContent).toContain("plenty");
  expect(words().value).not.toBe(SHORT);

  fireEvent.click(screen.getByRole("button", { name: "Undo" }));
  expect(words().value).toBe(SHORT);
  expect(screen.queryByRole("button", { name: "Keep" })).toBeNull();

  fireEvent.click(screen.getByRole("button", { name: "Shorter" }));
  await screen.findByRole("button", { name: "Keep" });
  fireEvent.click(screen.getByRole("button", { name: "Keep" }));
  expect(words().value).toContain("plenty of cocoa");
  expect(screen.queryByRole("button", { name: "Undo" })).toBeNull();
});

it("keeps an unsent Ask Media request when scheduling fails", async () => {
  let refuse!: (error: Error) => void;
  setup(SHORT, {
    mode: "schedule",
    ask: async (text) => text,
    onPrimary: () => new Promise<void>((_, reject) => { refuse = reject; }),
  });
  const ask = () => screen.getByRole<HTMLInputElement>("textbox", { name: "Ask Encore to change it" });
  fireEvent.change(ask(), { target: { value: "Mention the new roast" } });
  await act(async () => fireEvent.keyDown(words(), { key: "Enter", metaKey: true }));
  expect(ask().disabled).toBe(true);
  await act(async () => refuse(new Error("Offline")));
  expect(ask().disabled).toBe(false);
  expect(ask().value).toBe("Mention the new roast");
});

it("Undo puts back only the words Media changed, not a time or network changed while the diff was open", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  daemon.mediaAsk = (text) => text.replace("a lot of cocoa", "plenty of cocoa");
  setup(SHORT, { client: daemon.client() });
  fireEvent.click(screen.getByRole("button", { name: "Shorter" }));
  await screen.findByRole("button", { name: "Keep" });

  // while the change waits to be kept, LinkedIn is taken off and Bluesky's time moves
  fireEvent.click(screen.getByRole("button", { name: "Change" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "Post to LinkedIn" }));
  fireEvent.click(screen.getByRole("button", { name: "Bluesky time" }));
  const timeEntry = within(screen.getByRole("dialog", { name: "Bluesky time" })).getByRole("textbox");
  fireEvent.change(timeEntry, { target: { value: "17:30" } });
  fireEvent.keyDown(timeEntry, { key: "Enter" });
  fireEvent.click(screen.getByRole("button", { name: "Undo" }));

  expect(words().value).toBe(SHORT);
  expect(screen.queryByRole("tab", { name: /^LinkedIn/ })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Change" }));     // Undo, outside the panel, closed it
  expect(screen.getByRole("button", { name: "Bluesky time" }).textContent).toBe(
    new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" }).format(new Date("2026-12-16T17:30")),
  );
});

const tabs = () => screen.queryAllByRole("tab").map((t) => t.getAttribute("data-platform"));
/* Pressing the network on screen opens its menu. */
const openMenu = (name: RegExp) => {
  const tab = screen.getByRole("tab", { name });
  if (tab.getAttribute("aria-selected") !== "true") fireEvent.click(tab);
  fireEvent.click(screen.getByRole("tab", { name }));
};

it("the switcher holds only the networks the post goes to", () => {
  const accounts = (["x", "bluesky", "instagram"] as const).map((p) => ({ id: p, platform: p, handle: "@fernhill" }));
  setup(SHORT, { accounts, doc: doc(SHORT, { targets: [target("x"), { ...target("bluesky"), on: false }, target("linkedin")] }) });
  expect(tabs()).toEqual(["x", "linkedin"]);
});

it("+ adds a network to the post", async () => {
  const { onPrimary } = setup(SHORT, { accounts: [{ id: "instagram", platform: "instagram", handle: "@fernhill" }], onAccounts: vi.fn() });
  // adding while another network is being previewed puts the added one on screen, and drops the preview
  fireEvent.click(screen.getByRole("button", { name: "Add network" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Preview YouTube" }));
  expect(tabs()).toContain("youtube");
  fireEvent.click(screen.getByRole("button", { name: "Add network" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Instagram" }));
  expect(tabs()).toEqual(["x", "bluesky", "linkedin", "instagram"]);
  expect(screen.getByRole("tab", { name: /^Instagram/ }).getAttribute("aria-selected")).toBe("true");
  // Instagram wants a picture, so it is taken as on the post and holds Approve back
  expect(status().textContent).toContain("Instagram needs a picture");
  expect(onPrimary).not.toHaveBeenCalled();
});

it("turning off the last network leaves the keyboard on +", () => {
  setup(SHORT, { doc: doc(SHORT, { targets: [target("x")] }) });
  openMenu(/^X,/);
  fireEvent.click(screen.getByRole("switch"));
  expect(tabs()).toEqual([]);
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "Add network" }));
});

it("a network turned off from its menu leaves the switcher and the scheduled post", async () => {
  const onSave = vi.fn(async (_existing, input, status) => ({
    id: "p1", revision: 1, date: "2026-12-16", plannedDate: "2026-12-16", status, text: input.text, slots: [], accountSlots: input.slots, kind: "text" as const, title: "", summary: "",
  } as unknown as CalPost));
  const accounts = [{ id: "x", platform: "x" as const, handle: "@fernhill" }, { id: "bluesky", platform: "bluesky" as const, handle: "@fernhill.bsky.social" }];
  render(<CalendarComposer today="2026-12-15" accounts={accounts} onSave={onSave} onDone={() => {}} />);
  fireEvent.change(words(), { target: { value: "Winter Blend is back this weekend." } });
  // the arrow keys take the focus along, so the menu that opens is that tab's
  const first = screen.getByRole("tab", { name: /^X,/ });
  first.focus();
  fireEvent.keyDown(first, { key: "ArrowRight" });
  expect(document.activeElement).toBe(screen.getByRole("tab", { name: /^Bluesky,/ }));
  fireEvent.click(document.activeElement!);
  fireEvent.click(screen.getByRole("switch", { name: "Post to Bluesky" }));
  expect(tabs()).toEqual(["x"]);
  expect(document.activeElement).toBe(screen.getByRole("tab", { name: /^X,/ }));
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: /^Schedule/ })); });

  const scheduled = onSave.mock.calls.find((c) => c[2] === "scheduled")!;
  expect(scheduled[1].slots.map((s: { accountId: string }) => s.accountId)).toEqual(["x"]);
});

it("\"+ Add network\" lists every network with no account, and each opens Accounts", () => {
  const onAccounts = vi.fn();
  setup(SHORT, { accounts: [{ id: "instagram", platform: "instagram", handle: "@fernhill.coffee" }], onAccounts });
  fireEvent.click(screen.getByRole("button", { name: "Add network" }));
  // only Instagram has an account: X, Bluesky and LinkedIn are named by the post and still not connected
  expect([...document.querySelectorAll("[data-connect]")].map((m) => m.getAttribute("data-connect"))).toEqual(["x", "bluesky", "linkedin", "facebook", "youtube", "tiktok"]);
  fireEvent.click(screen.getByRole("menuitem", { name: "YouTube" }));
  expect(onAccounts).toHaveBeenCalledTimes(1);
});

it("with no account at all, a network can still be previewed, and previewing puts nothing on the post", async () => {
  const onSave = vi.fn();
  render(<CalendarComposer today="2026-12-15" accounts={[]} onSave={onSave} onDone={() => {}} onAccounts={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "Add network" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Preview Instagram" }));
  expect(screen.getByRole("tab", { name: /^Instagram/ }).getAttribute("data-state")).toBe("preview");
  expect(screen.queryByRole("switch")).toBeNull();
  fireEvent.change(words("Instagram"), { target: { value: "Winter Blend is back." } });
  expect(screen.getByRole("button", { name: /^Schedule/ }).getAttribute("aria-disabled")).toBe("true");
});

it("an account only on a network with no usual time still schedules, on the calendar's next day", async () => {
  const onSave = vi.fn(async (_existing, input, status) => ({
    id: "p1", revision: 1, date: "2026-12-16", plannedDate: "2026-12-16", status, text: input.text, slots: [], accountSlots: input.slots, kind: "text" as const, title: "", summary: "",
  } as unknown as CalPost));
  render(<CalendarComposer today="2026-12-15" accounts={[{ id: "fb", platform: "facebook", handle: "Fernhill" }]} onSave={onSave} onDone={() => {}} onAccounts={() => {}} />);
  fireEvent.change(words("Facebook"), { target: { value: "Winter Blend is back this weekend." } });
  // looking at X, which has no account, offers no way to write a thread onto the Facebook post
  fireEvent.click(screen.getByRole("button", { name: "Add network" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Preview X" }));
  fireEvent.click(screen.getByRole("button", { name: "More" }));
  const threadItem = screen.getByRole("menuitem", { name: "Add another post to a thread" }) as HTMLButtonElement;
  expect(threadItem.disabled).toBe(true);
  expect(threadItem.title).not.toBe("");     // and says why
  fireEvent.click(screen.getByRole("tab", { name: /^Facebook/ }));
  // a Page post needs a picture or a link
  fireEvent.click(screen.getByRole("button", { name: "Add a picture or video" }));
  fireEvent.change(screen.getByLabelText("Address of the picture or video"), { target: { value: "https://fernhill.coffee/img/winter-blend.jpg" } });
  fireEvent.click(screen.getByRole("button", { name: "Add" }));
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: /^Schedule/ })); });
  const scheduled = onSave.mock.calls.find((c) => c[2] === "scheduled")!;
  expect(scheduled[1].slots).toEqual([{ accountId: "fb", dueAt: new Date("2026-12-16T09:00").toISOString() }]);
});

it("previewing a network as a Reel, with no video, asks for one in words", () => {
  setup(SHORT, { accounts: [{ id: "instagram", platform: "instagram", handle: "@fernhill.coffee" }] });
  fireEvent.click(screen.getByRole("button", { name: "Add network" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Instagram" }));
  openMenu(/^Instagram/);
  fireEvent.click(within(screen.getByRole("group", { name: "Preview as" })).getByRole("menuitemradio", { name: "Reel" }));
  expect(document.querySelector("[data-need]")!.textContent).toContain("Add a video to preview as a Reel");
  expect(document.querySelector("[data-upright], [data-media-item]")).toBeNull();
});

it("saves in turn: Schedule pressed while the first save is still out waits for it and updates that post", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  daemon.mediaCalendar = calendarFixture();
  const client = daemon.client();
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  const real = client.saveMediaCalendarDraft.bind(client);
  let first = true;
  vi.spyOn(client, "saveMediaCalendarDraft").mockImplementation(async (...args) => {
    if (first) { first = false; await held; }
    return real(...args);
  });
  function Shell() {
    const calendar = useCalendar(client, true);
    return <CalendarArea view="drafts" calendar={calendar} visit={0} />;
  }
  render(<Shell />);
  fireEvent.click(await screen.findByRole("button", { name: "Write a post" }));
  fireEvent.change(words(), { target: { value: "Winter Blend is back this weekend." } });
  fireEvent.blur(words());
  await waitFor(() => expect(document.querySelector("[data-save-state=saving]")).toBeTruthy());
  fireEvent.keyDown(words(), { key: "Enter", metaKey: true });
  expect(words().readOnly).toBe(true);
  release();

  await waitFor(() => expect(daemon.mediaCalendarWrites.some((w) => w.input.status === "scheduled")).toBe(true));
  // one post, written once and then updated: never a second draft made beside it
  expect(daemon.mediaCalendarWrites.map((w) => w.method)).toEqual(["POST", "PUT"]);
});

it("Discard pressed while the first save is still out waits for it and deletes the post that save made", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  daemon.mediaCalendar = calendarFixture();
  const before = daemon.mediaCalendar.posts.length;
  const client = daemon.client();
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  const real = client.saveMediaCalendarDraft.bind(client);
  let first = true;
  vi.spyOn(client, "saveMediaCalendarDraft").mockImplementation(async (...args) => {
    if (first) { first = false; await held; }
    return real(...args);
  });
  function Shell() {
    const calendar = useCalendar(client, true);
    return <CalendarArea view="drafts" calendar={calendar} visit={0} />;
  }
  render(<Shell />);
  fireEvent.click(await screen.findByRole("button", { name: "Write a post" }));
  fireEvent.change(words(), { target: { value: "Winter Blend is back this weekend." } });
  fireEvent.blur(words());
  await waitFor(() => expect(document.querySelector("[data-save-state=saving]")).toBeTruthy());
  fireEvent.click(screen.getByRole("button", { name: "Discard" }));
  release();

  await waitFor(() => expect(screen.queryByRole("textbox", { name: "Post text for X" })).toBeNull());
  // the draft the first save made is deleted, not left behind
  expect(daemon.mediaCalendar.posts).toHaveLength(before);
});

it("an answer from Draft with Media that arrives after the person has written their own words is left out", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  daemon.mediaSourceDraft = () => "Media's version of the post.";
  const client = daemon.client();
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  const real = client.draftFromMediaSource.bind(client);
  let answered = false;
  vi.spyOn(client, "draftFromMediaSource").mockImplementation(async (...args) => {
    await held;
    const answer = await real(...args);
    answered = true;
    return answer;
  });
  const accounts = [{ id: "x", platform: "x" as const, handle: "@fernhill", name: "Fernhill" }];
  const onSave = vi.fn(async () => { throw new Error("unused"); });
  render(<CalendarComposer client={client} today="2026-12-15" accounts={accounts} onSave={onSave} onDone={() => {}} />);
  fireEvent.click((await screen.findAllByRole("button", { name: /^Draft with Encore from/ }))[0]);
  fireEvent.change(words(), { target: { value: "My own words." } });
  release();
  await waitFor(() => expect(answered).toBe(true));
  await act(async () => { await Promise.resolve(); });
  expect(words().value).toBe("My own words.");
});

it("will not schedule a TikTok video until its length is known, and then sends it with that length", async () => {
  const onSave = vi.fn(async (_existing, input, status) => ({
    id: "p1", revision: 1, date: "2026-12-16", plannedDate: "2026-12-16", status, text: input.text, slots: [], accountSlots: input.slots, kind: "text" as const, title: "", summary: "",
  } as unknown as CalPost));
  let measured: ((size: { width: number; height: number; seconds?: number }) => void) | undefined;
  const accounts = [
    { id: "x", platform: "x" as const, handle: "@fernhill", name: "Fernhill" },
    { id: "tiktok", platform: "tiktok" as const, handle: "@fernhill.coffee", name: "Fernhill" },
  ];
  render(<CalendarComposer today="2026-12-15" accounts={accounts} onSave={onSave} onDone={() => {}} measureMedia={(_url, _kind, done) => { measured = done; }} />);
  fireEvent.change(words(), { target: { value: "Winter Blend is back this weekend." } });
  fireEvent.click(screen.getByRole("button", { name: "Change" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "Post to TikTok" }));
  fireEvent.click(screen.getByRole("button", { name: "Add a picture or video" }));
  fireEvent.change(screen.getByLabelText("Address of the picture or video"), { target: { value: "https://fernhill.coffee/clips/roast.mp4" } });
  fireEvent.click(screen.getByRole("button", { name: "Add" }));

  // the browser has not said how long the video is, so TikTok cannot take it yet
  const schedule = () => screen.getByRole("button", { name: /^Schedule/ });
  expect(status().textContent).toContain("TikTok needs to know how long the video is");
  expect(schedule().getAttribute("aria-disabled")).toBe("true");
  fireEvent.click(schedule());
  expect(onSave.mock.calls.some((c) => c[2] === "scheduled")).toBe(false);

  act(() => measured!({ width: 1080, height: 1920, seconds: 30 }));
  await waitFor(() => expect(status().getAttribute("data-state")).toBe("ok"));
  await act(async () => { fireEvent.click(schedule()); });
  const scheduled = onSave.mock.calls.find((c) => c[2] === "scheduled")!;
  expect(scheduled[1].media).toEqual([{ kind: "video", url: "https://fernhill.coffee/clips/roast.mp4", width: 1080, height: 1920, seconds: 30 }]);
  expect(scheduled[1].slots.map((s: { accountId: string }) => s.accountId)).toContain("tiktok");
});

it("a new empty post offers the sources Media reads, and Draft with Media puts a first version in the box", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  daemon.mediaSourceDraft = (id) => `A first post from: ${id}`;
  const client = daemon.client();
  function Shell() {
    const calendar = useCalendar(client, true);
    return calendar.data && <CalendarComposer client={client} today={calendar.data.today}
      accounts={calendar.data.accounts} onSave={calendar.save} onDone={() => {}} />;
  }
  render(<Shell />);
  fireEvent.click((await screen.findAllByRole("button", { name: /^Draft with Encore from/ }))[0]);
  await waitFor(() => expect((words() as HTMLTextAreaElement).value).toMatch(/^A first post from: /));
  // the save carries what the words were drafted from, so the engine can hold the post to that source's rule
  fireEvent.blur(words());
  const saved = () => daemon.mediaCalendar.posts.find((p) => p.text?.startsWith("A first post from:"));
  await waitFor(() => expect(saved()?.sourceItemIds).toHaveLength(1));
  expect(Object.keys(saved()?.sourceRules ?? {})).toEqual(saved()?.sourceItemIds);
  // with words in the box the starters go away
  expect(screen.queryByRole("button", { name: /^Draft with Encore from/ })).toBeNull();
});

it("Draft with Encore on the Drafts screen saves a draft and opens it for editing", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  daemon.mediaSourceDraft = () => "A first post from the blog.";
  const client = daemon.client();
  function Shell() {
    const calendar = useCalendar(client, true);
    return <CalendarArea view="drafts" calendar={calendar} visit={0} />;
  }
  render(<Shell />);
  fireEvent.click(await screen.findByRole("button", { name: "Draft a post from A blog post" }));
  const editor = await screen.findByRole<HTMLTextAreaElement>("textbox", { name: "Post text for X" });
  expect(editor.value).toBe("A first post from the blog.");
  const saved = daemon.mediaCalendar.posts.find((p) => p.status === "draft" && p.text === "A first post from the blog.");
  expect(saved?.sourceItemIds).toHaveLength(1);
  expect(Object.keys(saved?.sourceRules ?? {})).toEqual(saved?.sourceItemIds);
});

it("Draft with Encore does not save a second draft of an item another window drafted meanwhile", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  daemon.mediaSourceDraft = () => "A first post from the blog.";
  const client = daemon.client();
  function Shell() {
    const calendar = useCalendar(client, true);
    return <CalendarArea view="drafts" calendar={calendar} visit={0} />;
  }
  render(<Shell />);
  const button = await screen.findByRole("button", { name: "Draft a post from A blog post" });
  await daemon.client().saveMediaCalendarDraft({
    text: "From the other window.", date: "2026-12-16", status: "draft", slots: [], sourceItemIds: ["item-blog"], sourceRules: { "item-blog": null },
  });
  fireEvent.click(button);
  await waitFor(() => expect(screen.getAllByText("From the other window.").length).toBeGreaterThan(0));
  expect(daemon.mediaCalendar.posts.filter((p) => p.sourceItemIds?.includes("item-blog"))).toHaveLength(1);
});

it.each(["draftFromMediaSource", "saveMediaCalendarDraft"] as const)("a source draft held at %s stays in progress after navigation", async (step) => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  daemon.mediaSourceDraft = () => "A first post from the blog.";
  const client = daemon.client();
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  const source = daemon.mediaUnposted[0];
  daemon.mediaUnposted.push(
    { ...source, id: "another", title: "Another blog post" },
    { ...source, id: "held", title: "Private article", reason: "Waiting for permission" },
  );
  const real = client[step].bind(client) as (...args: unknown[]) => Promise<unknown>;
  const waiting = vi.spyOn(client, step).mockImplementation((async (...args: unknown[]) => {
    await held;
    return real(...args);
  }) as never);
  const save = vi.spyOn(client, "saveMediaCalendarDraft");
  let releaseRefresh!: () => void;
  const refreshHeld = new Promise<void>((resolve) => { releaseRefresh = resolve; });
  const readItems = client.unpostedMediaItems.bind(client);
  let refreshStarted = false;
  vi.spyOn(client, "unpostedMediaItems").mockImplementation(async () => {
    if (daemon.mediaCalendarWrites.length) { refreshStarted = true; await refreshHeld; }
    return readItems();
  });
  function Shell({ view }: { view: "drafts" | "calendar" }) {
    const calendar = useCalendar(client, true);
    return <CalendarArea view={view} calendar={calendar} visit={0} />;
  }
  const { rerender } = render(<Shell view="drafts" />);
  const row = await screen.findByRole("button", { name: "Draft a post from A blog post" });
  row.focus();
  fireEvent.click(row);
  expect(document.activeElement).toBe(row);
  expect(row.getAttribute("aria-busy")).toBe("true");
  const other = screen.getByRole("button", { name: "Draft a post from Another blog post" });
  expect(other.getAttribute("aria-disabled")).toBe("true");
  expect(screen.getByText("Private article").closest("button")).toBeNull();
  fireEvent.click(other);
  await waitFor(() => expect(waiting).toHaveBeenCalled());
  rerender(<Shell view="calendar" />);
  rerender(<Shell view="drafts" />);
  expect(await screen.findByText("Writing…")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Draft a post from A blog post" }).getAttribute("aria-busy")).toBe("true");
  rerender(<></>);
  rerender(<Shell view="drafts" />);
  expect(await screen.findByText("Writing…")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Draft a post from A blog post" }).getAttribute("aria-busy")).toBe("true");
  release();
  await waitFor(() => expect(save).toHaveBeenCalled());
  await act(async () => { await save.mock.results[0].value; });
  expect(daemon.mediaCalendar.posts.filter((post) => post.sourceItemIds?.length)).toHaveLength(1);
  await waitFor(() => expect(refreshStarted).toBe(true));
  expect(screen.queryByRole("button", { name: "Draft a post from A blog post" })).toBeNull();
  releaseRefresh();
  await screen.findAllByText("A first post from the blog.");
  expect(screen.queryByRole("textbox", { name: "Post text for X" })).toBeNull();
});

it("offers a source item again when its draft is deleted before returning to Drafts", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  daemon.mediaSourceDraft = () => "A first post from the blog.";
  const client = daemon.client();
  let release!: () => void;
  const held = new Promise<void>((resolve) => { release = resolve; });
  const write = client.draftFromMediaSource.bind(client);
  vi.spyOn(client, "draftFromMediaSource").mockImplementation(async (...args) => { await held; return write(...args); });
  const save = vi.spyOn(client, "saveMediaCalendarDraft");
  function Shell({ view }: { view: "drafts" | "calendar" }) {
    const calendar = useCalendar(client, true);
    return <CalendarArea view={view} calendar={calendar} visit={0} />;
  }
  const { rerender } = render(<Shell view="drafts" />);
  fireEvent.click(await screen.findByRole("button", { name: "Draft a post from A blog post" }));
  rerender(<Shell view="calendar" />);
  release();
  await waitFor(() => expect(save).toHaveBeenCalled());
  let post!: Awaited<ReturnType<typeof client.saveMediaCalendarDraft>>;
  await act(async () => { post = await save.mock.results[0].value; });
  await act(async () => { await client.deleteMediaCalendarDraft(post.id, post.revision!); });
  rerender(<Shell view="drafts" />);
  expect(await screen.findByRole("button", { name: "Draft a post from A blog post" })).toBeTruthy();
});

it("clears source items when the media store changes and its next read fails", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  const client = daemon.client();
  render(<DraftsView posts={[]} client={client} onOpen={() => {}} onWrite={() => {}} onDraft={async () => {}} />);
  expect(await screen.findByText("A blog post")).toBeTruthy();
  vi.spyOn(client, "unpostedMediaItems").mockRejectedValue(new Error("Unavailable"));
  await act(async () => { await changeMediaStore(client, async () => ({ available: true, connected: true, store: "new-store", enabled: true })); });
  expect(screen.queryByText("A blog post")).toBeNull();
});

it("adds posts to a thread from the menu, holds each to the network's limit, and sends them with the post", async () => {
  const onSave = vi.fn(async (_existing, input, status) => ({
    id: "p1", revision: 1, date: "2026-12-16", plannedDate: "2026-12-16", status, text: input.text, slots: [], accountSlots: input.slots, kind: "text" as const, title: "", summary: "",
  } as unknown as CalPost));
  const accounts = [{ id: "x", platform: "x" as const, handle: "@fernhill", name: "Fernhill" }];
  render(<CalendarComposer today="2026-12-15" accounts={accounts} onSave={onSave} onDone={() => {}} />);
  fireEvent.change(words(), { target: { value: "Three things about Winter Blend." } });
  fireEvent.click(screen.getByRole("button", { name: "More" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Add another post to a thread" }));
  const second = screen.getByRole("textbox", { name: "Post 2 of the thread" });
  fireEvent.change(second, { target: { value: "x".repeat(300) } });
  expect(status().textContent).toContain("Post 2 of the thread is 20 characters too long");
  expect(screen.getByRole("button", { name: /^Send it myself/ }).getAttribute("aria-disabled")).toBe("true");

  fireEvent.change(second, { target: { value: "It is dark and a little sweet." } });
  // the replies belong to the Thread preview alone, and come back as they were
  openMenu(/^X,/);
  fireEvent.click(screen.getByRole("menuitemradio", { name: "Post" }));
  expect(screen.queryByRole("textbox", { name: "Post 2 of the thread" })).toBeNull();
  fireEvent.click(screen.getByRole("menuitemradio", { name: "Thread" }));
  expect((screen.getByRole("textbox", { name: "Post 2 of the thread" }) as HTMLTextAreaElement).value).toBe("It is dark and a little sweet.");
  // a thread is handed over to be sent by the person, so the bar says that in place of a date it cannot keep
  expect(document.querySelector("[data-when]")!.textContent).toContain("You send this one");
  // and offers no date, time or Post now for it: the main button is the handoff itself
  expect(screen.queryByRole("button", { name: "Change" })).toBeNull();
  expect(screen.queryByRole("button", { name: /^Schedule/ })).toBeNull();
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: /^Send it myself/ })); });
  expect(onSave.mock.calls.find((c) => c[2] === "scheduled")![1].thread).toEqual(["It is dark and a little sweet."]);
});

it("switching the thread's network off leaves an empty reply out of the way, not writable, and removable", () => {
  const accounts = [{ id: "x", platform: "x" as const, handle: "@fernhill" }, { id: "fb", platform: "facebook" as const, handle: "Fernhill" }];
  render(<CalendarComposer today="2026-12-15" accounts={accounts} onSave={vi.fn()} onDone={() => {}} />);
  fireEvent.change(words(), { target: { value: "Winter Blend is back. https://fernhill.coffee/winter-blend" } });
  fireEvent.click(screen.getByRole("button", { name: "Add network" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Facebook" }));
  fireEvent.click(screen.getByRole("tab", { name: /^X,/ }));
  fireEvent.click(screen.getByRole("button", { name: "More" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Add another post to a thread" }));
  openMenu(/^X,/);
  fireEvent.click(screen.getByRole("switch"));
  // the post moves to Facebook, and the empty reply holds nothing up
  expect(screen.queryByRole("textbox", { name: "Post 2 of the thread" })).toBeNull();
  expect(screen.getByRole("button", { name: /^Schedule/ }).getAttribute("aria-disabled")).not.toBe("true");

  // with nowhere else to go the screen stays on X, where the reply cannot be written but can be dropped
  cleanup();
  render(<CalendarComposer today="2026-12-15" accounts={accounts.slice(0, 1)} onSave={vi.fn()} onDone={() => {}} />);
  fireEvent.change(words(), { target: { value: "Winter Blend is back." } });
  fireEvent.click(screen.getByRole("button", { name: "More" }));
  fireEvent.click(screen.getByRole("menuitem", { name: "Add another post to a thread" }));
  openMenu(/^X,/);
  fireEvent.click(screen.getByRole("switch"));
  expect((screen.getByRole("textbox", { name: "Post 2 of the thread" }) as HTMLTextAreaElement).readOnly).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Remove post 2" }));
  expect(screen.queryByRole("textbox", { name: "Post 2 of the thread" })).toBeNull();
});

it("asks before leaving with changes that are not saved, and leaves freely when there are none", async () => {
  const { onBack, onSave } = setup();
  fireEvent.click(screen.getByRole("button", { name: /Back to Today/ }));
  expect(onBack).toHaveBeenCalledTimes(1);

  fireEvent.change(words(), { target: { value: "Winter Blend is back." } });
  fireEvent.click(screen.getByRole("button", { name: /Back to Today/ }));
  const dialog = await screen.findByRole("alertdialog");
  expect(onBack).toHaveBeenCalledTimes(1);
  // the shell asks the same editor when something else would take the person away
  let shell!: Promise<boolean>;
  act(() => { shell = confirmLeave(); });
  fireEvent.click(within(dialog).getByRole("button", { name: "Stay" }));
  expect(await shell).toBe(false);
  expect(onBack).toHaveBeenCalledTimes(1);

  fireEvent.click(screen.getByRole("button", { name: /Back to Today/ }));
  fireEvent.click(await screen.findByRole("button", { name: "Save and leave" }));
  await waitFor(() => expect(onBack).toHaveBeenCalledTimes(2));
  expect(onSave).toHaveBeenCalledTimes(1);
});

/* A real press: down where it lands, then the click. */
const press = (el: Element) => { fireEvent.mouseDown(el); fireEvent.click(el); };

it.each([
  ["a press outside", () => press(document.body)],
  ["Escape", () => fireEvent.keyDown(document.activeElement ?? document.body, { key: "Escape" })],
])("%s closes an open menu and gives focus back to its button", (_how, dismiss) => {
  setup();
  const more = screen.getByRole("button", { name: "More" });
  press(more);
  expect(screen.getByRole("menu")).toBeTruthy();
  dismiss();
  expect(screen.queryByRole("menu")).toBeNull();
  expect(document.activeElement).toBe(more);
});

const withFiles = () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  setup(SHORT, { client: daemon.client(), doc: doc(SHORT, { targets: [{ ...target("x"), platform: "instagram", accountId: "ig" }] }) });
  return daemon;
};
const picture = () => new File(["png"], "roast.png", { type: "image/png" });

it("Add a picture opens the system's file picker, and what is picked goes on the post", async () => {
  const daemon = withFiles();
  const input = document.querySelector("[data-media-file]") as HTMLInputElement;
  const opened = vi.spyOn(input, "click");
  fireEvent.click(screen.getAllByRole("button", { name: "Add a picture or video" })[0]);
  expect(opened).toHaveBeenCalledTimes(1);
  expect(screen.queryByRole("dialog")).toBeNull();
  fireEvent.change(input, { target: { files: [picture()] } });
  await screen.findByRole("button", { name: "Remove image" });
  expect(daemon.mediaFiles).toHaveLength(1);
});

it.each([false, true])("finishes an attachment batch only if the Encore session survives (disconnect fails: %s)", async (disconnectFails) => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  const path = "/v1/media/files";
  const { firstWrite, writes, disconnectAroundReply } = holdMediaWrite(daemon, path, disconnectFails);
  const client = daemon.client();
  const { onSave } = setup(SHORT, { client });
  const input = document.querySelector("[data-media-file]") as HTMLInputElement;
  fireEvent.change(input, { target: { files: [picture(), picture()] } });
  await firstWrite;
  await disconnectAroundReply(client);

  expect(writes).toEqual(disconnectFails ? [path, path] : [path]);
  if (disconnectFails) expect(screen.getAllByRole("button", { name: "Remove image" })).toHaveLength(2);
  else expect(onSave).not.toHaveBeenCalled();
});

it.each([
  ["dropped on", (card: Element, data: object) => fireEvent.drop(card, { dataTransfer: data })],
  ["pasted into", (card: Element, data: object) => fireEvent.paste(card, { clipboardData: data })],
])("a picture %s the post goes on it", async (_how, give) => {
  const daemon = withFiles();
  const file = picture();
  give(document.querySelector("[data-card]")!, { types: ["Files"], files: [file] });
  await screen.findByRole("button", { name: "Remove image" });
  expect(daemon.mediaFiles).toEqual([file]);
});

it.each([
  ["a 3 MB photo", "image/jpeg", 3_000_000, 255, "image/jpeg"],
  ["a 3 MB see-through PNG", "image/png", 3_000_000, 0, "image/png"],
  ["a small iPhone HEIC", "image/heic", 1_000_000, 255, "image/jpeg"],
  ["an untyped IMG_1.HEIC", "", 1_000_000, 255, "image/jpeg"],
])("%s is made into a picture every network takes before it is uploaded", async (what, type, size, alpha, sent) => {
  // jsdom neither decodes nor encodes: a 4000x3000 picture. A JPEG is just over the limit at the best quality, and
  // a PNG until its canvas is smaller
  const sides: number[] = [];
  vi.stubGlobal("createImageBitmap", async () => ({ width: 4000, height: 3000, close: () => {} }));
  const paint = { drawImage: () => {}, getImageData: () => ({ data: new Uint8ClampedArray([0, 0, 0, alpha]) }) };
  const context = vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue(paint as never);
  const encode = vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation(function (this: HTMLCanvasElement, done, as, quality = 1) {
    sides.push(Math.max(this.width, this.height));
    const bytes = as === "image/png" ? Math.round(this.width * this.height * 0.65) : quality > 0.85 ? 1_950_000 : 1_000_000;
    done(new Blob([new Uint8Array(bytes)], { type: as }));
  });
  try {
    const daemon = withFiles();
    const file = new File([new Uint8Array(size)], what.split(" ").pop()!, { type });
    fireEvent.drop(document.querySelector("[data-card]")!, { dataTransfer: { types: ["Files"], files: [file] } });
    await screen.findByRole("button", { name: "Remove image" });
    expect(daemon.mediaFiles[0].size).toBeLessThan(1_900_000);
    expect(daemon.mediaFiles[0].type).toBe(sent);
    expect(Math.max(...sides)).toBeLessThanOrEqual(2048);
  } finally {
    context.mockRestore();
    encode.mockRestore();
    vi.unstubAllGlobals();
  }
});

it("every refused file in a batch is named with why, and the good one still goes on", async () => {
  // the HEIC cannot be decoded here, the engine refuses the next picture, and a PDF is no picture at all
  vi.stubGlobal("createImageBitmap", async () => { throw new Error("cannot decode"); });
  const upload = vi.spyOn(DaemonClient.prototype, "addMediaFile").mockRejectedValueOnce(new Error("Too big for the engine."));
  try {
    const daemon = withFiles();
    const file = (name: string, type: string) => new File(["x"], name, { type });
    const jpeg = file("cup.jpg", "image/jpeg");
    const files = [file("notes.pdf", "application/pdf"), file("IMG_1.HEIC", "image/heic"), file("huge.png", "image/png"), jpeg];
    fireEvent.drop(document.querySelector("[data-card]")!, { dataTransfer: { types: ["Files"], files } });
    await screen.findByRole("button", { name: "Remove image" });
    const lines = [...screen.getByRole("alert").children].map((line) => line.textContent!.split(":")[0]);
    expect(lines).toEqual(["notes.pdf", "IMG_1.HEIC", "huge.png"]);
    expect(screen.getByRole("alert").textContent).toContain("Too big for the engine.");
    expect(daemon.mediaFiles).toEqual([jpeg]);
  } finally {
    upload.mockRestore();
    vi.unstubAllGlobals();
  }
});

it("a press outside the Change panel closes it and saves what was changed there", async () => {
  const { onSave } = setup();
  press(screen.getByRole("button", { name: "Change" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "Post to LinkedIn" }));
  expect(onSave).not.toHaveBeenCalled();
  press(document.body);
  expect(screen.queryByRole("checkbox", { name: "Post to LinkedIn" })).toBeNull();
  await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
});

it("Escape on the question about leaving means stay", async () => {
  const { onBack } = setup();
  fireEvent.change(words(), { target: { value: "Winter Blend is back." } });
  fireEvent.click(screen.getByRole("button", { name: /Back to Today/ }));
  await screen.findByRole("alertdialog");
  fireEvent.keyDown(document.body, { key: "Escape" });
  expect(screen.queryByRole("alertdialog")).toBeNull();
  expect(onBack).not.toHaveBeenCalled();
});

it("a file that is not a picture or video is refused in words, and nothing is sent", () => {
  const daemon = withFiles();
  const data = { types: ["Files"], files: [new File(["a"], "notes.pdf", { type: "application/pdf" })] };
  fireEvent.drop(document.querySelector("[data-card]")!, { dataTransfer: data });
  expect(screen.getByRole("alert")).toBeTruthy();
  expect(daemon.mediaFiles).toEqual([]);
});

/* The alt text field, opened from the three dots on a post with a picture. */
const withPicture = (multiple = false) => {
  const onSave = vi.fn<(doc: PostDoc) => Promise<void>>(async () => {});
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  setup(SHORT, {
    client: daemon.client(), onSave,
    doc: doc(SHORT, {
      media: multiple
        ? [{ kind: "image", url: "https://fernhill.coffee/a.jpg", alt: "A cup" }, { kind: "image", url: "https://fernhill.coffee/b.jpg" }]
        : [{ kind: "image", url: "https://fernhill.coffee/a.jpg" }],
      targets: [multiple ? target("x") : { ...target("x"), platform: "instagram", accountId: "ig" }],
    }),
  });
  return onSave;
};
const openAlt = () => {
  press(screen.getByRole("button", { name: "More" }));
  press(screen.getByRole("menuitem", { name: "Add alt text to the picture" }));
  return screen.getByLabelText("Describe the picture");
};

it.each([
  ["alt text", "More", () => { withPicture(); return openAlt(); }],
  ["link", "Add a link", () => { setup(); press(screen.getByRole("button", { name: "Add a link" })); return screen.getByPlaceholderText("https://"); }],
])("the %s field closes on a click outside and on Escape, and focus goes back to its button", (_what, button, open) => {
  const field = open();
  press(document.body);
  expect(field.isConnected).toBe(false);
  cleanup();
  const again = open();
  fireEvent.keyDown(again, { key: "Escape" });
  expect(again.isConnected).toBe(false);
  expect(document.activeElement).toBe(screen.getByRole("button", { name: button }));
});

it("Enter in the alt text and in the title saves them with the post", async () => {
  const onSave = withPicture();
  const alt = openAlt();
  fireEvent.change(alt, { target: { value: "Beans in a sack" } });
  fireEvent.keyDown(alt, { key: "Enter" });
  await waitFor(() => expect(onSave.mock.calls.at(-1)?.[0].media[0].alt).toBe("Beans in a sack"));
  cleanup();

  const saved = vi.fn<(doc: PostDoc) => Promise<void>>(async () => {});
  setup(SHORT, { onSave: saved, doc: doc(SHORT, { targets: [{ ...target("x"), platform: "youtube", accountId: "yt" }] }) });
  const title = screen.getByPlaceholderText("Add a title");
  title.focus();
  fireEvent.change(title, { target: { value: "Roast day" } });
  fireEvent.keyDown(title, { key: "Enter" });
  await waitFor(() => expect(saved.mock.calls.at(-1)?.[0].title).toBe("Roast day"));
});

it("saves descriptions for each picture independently", async () => {
  const onSave = withPicture(true);
  press(screen.getByRole("button", { name: "More" }));
  press(screen.getByRole("menuitem", { name: "Add alt text to the picture" }));
  const second = screen.getByLabelText("Describe picture 2");
  fireEvent.change(second, { target: { value: "Coffee beans" } });
  fireEvent.keyDown(second, { key: "Enter" });
  await waitFor(() => expect(onSave.mock.calls.at(-1)?.[0].media.map((item) => item.alt)).toEqual(["A cup", "Coffee beans"]));
});

it("a post that already has a picture can still take one by its address", async () => {
  const onSave = withPicture();
  press(screen.getByRole("button", { name: "Use an address" }));
  fireEvent.change(screen.getByLabelText("Address of the picture or video"), { target: { value: "https://fernhill.coffee/b.jpg" } });
  press(screen.getByRole("button", { name: "Add" }));
  await waitFor(() => expect(onSave.mock.calls.at(-1)?.[0].media.map((m) => m.url)).toEqual(["https://fernhill.coffee/a.jpg", "https://fernhill.coffee/b.jpg"]));
});

it("Enter keeps what is typed in the link field and closes it", () => {
  setup();
  fireEvent.click(screen.getByRole("button", { name: /link/i }));
  const field = screen.getByPlaceholderText("https://");
  fireEvent.change(field, { target: { value: "https://fernhill.coffee" } });
  fireEvent.keyDown(field, { key: "Enter" });
  expect(screen.queryByPlaceholderText("https://")).toBeNull();
  expect(document.querySelector("[data-card]")!.textContent).toContain("fernhill.coffee");
});

it("schedules a valid Instagram post with a picture through the calendar's own save", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  daemon.mediaCalendar = calendarFixture();
  daemon.mediaSetup = { ...daemon.mediaSetup, accounts: [
    { id: "x", platform: "x", handle: "@fernhill" },
    { id: "instagram", platform: "instagram", handle: "@fernhill.coffee" },
  ] };
  const client = daemon.client();
  function Shell() {
    const calendar = useCalendar(client, true);
    return <CalendarArea view="drafts" calendar={calendar} visit={0} />;
  }
  render(<Shell />);
  fireEvent.click(await screen.findByRole("button", { name: "Write a post" }));
  fireEvent.change(words(), { target: { value: "Winter Blend is back this weekend." } });

  // Instagram is added from Change; it cannot take the post without a picture or video, and says so
  fireEvent.click(screen.getByRole("button", { name: "Change" }));
  fireEvent.click(screen.getByRole("checkbox", { name: "Post to Instagram" }));
  expect(status().textContent).toContain("Instagram needs a picture or video");
  const schedule = () => screen.getByRole("button", { name: /^Schedule/ });
  expect(schedule().getAttribute("aria-disabled")).toBe("true");

  fireEvent.click(screen.getByRole("button", { name: "Use an address" }));
  fireEvent.change(screen.getByLabelText("Address of the picture or video"), { target: { value: "https://fernhill.coffee/img/winter-blend.jpg" } });
  fireEvent.click(screen.getByRole("button", { name: "Add" }));
  fireEvent.click(screen.getByRole("button", { name: "Add a link" }));
  const link = "https://fernhill.coffee/roast";
  fireEvent.change(screen.getByRole("textbox", { name: "Link" }), { target: { value: link } });
  await waitFor(() => expect(status().getAttribute("data-state")).toBe("ok"));
  fireEvent.click(schedule());

  await waitFor(() => expect(daemon.mediaCalendarWrites.some((w) => w.input.status === "scheduled")).toBe(true));
  const sent = daemon.mediaCalendarWrites.find((w) => w.input.status === "scheduled")!.input;
  expect(sent.media).toEqual([{ kind: "image", url: "https://fernhill.coffee/img/winter-blend.jpg" }]);
  expect(sent.slots.map((s) => s.accountId)).toContain("instagram");
  expect(sent.link).toBe(link);
  expect(sent.text).toBe("Winter Blend is back this weekend.");
});
