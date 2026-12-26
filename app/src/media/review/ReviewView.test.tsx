import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { demoMediaReview, seedDemoEmail } from "../../../demo/mediaEmail";
import { BLEND_PICTURE } from "../art";
import { ACCOUNTS } from "../fixtures";
import { MediaScreen } from "../MediaScreen";
import { FakeDaemon } from "../../test/fakeDaemon";
import { holdMediaWrite } from "../../test/mediaSession";
import { HELD, REPLIES, STORIES } from "./fixtures";
import { FIXTURE_REVIEW, INITIAL_REVIEW, isOver, shorten, useReview } from "./state";
import { RepliesStep } from "./steps";
import type { EmailDraft } from "../email/types";

afterEach(cleanup);

const tab = (name: string) => screen.getByRole("tab", { name: new RegExp(`^${name}`) });
const approve = () => screen.getByRole("button", { name: "Approve" });
const click = (scope: HTMLElement | null, name: string | RegExp) => fireEvent.click(within(scope ?? document.body).getByRole("button", { name }));
/* Which story or step is on screen: a story's byline names where it came from, so it carries the story it is. */
const heading = () => {
  const h = screen.getByRole("heading", { level: 1 });
  return h.querySelector("[data-story]")?.getAttribute("data-story") ?? h.textContent;
};

it.each([false, true])("opens the engine draft and approves the revision returned by Save (failed disconnect during save: %s)", async (disconnectFails) => {
  const daemon = new FakeDaemon({});
  daemon.mediaOn = true;
  daemon.mediaToday.posts = [{ id: "engine-draft", title: "CSV export", body: "CSV export is available.", kind: "text", slots: [{ platform: "x", time: "" }] }];
  daemon.mediaReviewData.stories = [{
    id: "engine-story", title: "Export release", sources: [], versions: [
      { draftId: "engine-draft", revision: 3, platform: "x", time: "", limit: 280, text: "CSV export is available." },
    ],
  }];
  daemon.mediaReviewData.accounts = [{ id: "a-x", platform: "x", handle: "@fernhillcoffee" }];
  daemon.mediaReviewData.omissions = [
    { id: "omitted", storyId: "engine-story", title: "Export release", platform: "tiktok", reason: "TikTok needs a video." },
  ];
  const held = disconnectFails ? holdMediaWrite(daemon, "/v1/media/review/drafts/engine-draft/decision", true) : undefined;
  const client = daemon.client();
  const decide = vi.spyOn(client, "decideMediaReviewDraft");
  render(<MediaScreen enabled client={client} view="today" />);
  fireEvent.click(await screen.findByRole("button", { name: /CSV export/ }));
  // the words are edited where they stand; Approve keeps them as one decision, then approves that revision
  const box = await screen.findByRole("textbox", { name: "Post text for X" });
  expect(screen.getByRole("status").textContent).toContain(daemon.mediaReviewData.omissions[0].reason);
  expect(screen.queryByRole("tab", { name: /TikTok/ })).toBeNull();
  expect(screen.queryByRole("button", { name: /Shorten for/ })).toBeNull();
  const tooLong = "界".repeat(141);
  fireEvent.change(box, { target: { value: tooLong } });
  expect(screen.getByRole("status").getAttribute("data-state")).toBe("problem");
  expect(screen.getByRole("button", { name: /Shorten for X/ })).toBeTruthy();
  expect((box as HTMLTextAreaElement).value).toBe(tooLong);
  // the preview is under the account that will post it, though the engine names accounts by handle alone
  expect(screen.getAllByText("@fernhillcoffee", { exact: false }).length).toBeGreaterThan(0);
  fireEvent.change(box, { target: { value: "CSV export supports headers." } });
  click(null, "Approve");
  if (held) {
    await held.firstWrite;
    await held.disconnectAroundReply(client);
  }

  await waitFor(() => expect(decide).toHaveBeenCalledWith("engine-draft", { action: "approve", revision: 4 }));
  expect(decide).toHaveBeenCalledWith("engine-draft", { action: "edit", text: "CSV export supports headers.", revision: 3 });
  expect((await client.mediaReview()).stories).toHaveLength(0);
});

it.each([false, true])("finishes skipping the story after skipping its email only if the session survives (disconnect fails: %s)", async (disconnectFails) => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  seedDemoEmail(daemon);
  daemon.mediaReviewData = demoMediaReview();
  const story = daemon.mediaReviewData.stories[0];
  const path = `/v1/media/email/drafts/${story.email!.id}/decision`;
  const { firstWrite, writes, disconnectAroundReply } = holdMediaWrite(daemon, path, disconnectFails);
  const client = daemon.client();
  render(<MediaScreen enabled client={client} view="today" />);
  fireEvent.click(await screen.findByRole("button", { name: /Review/ }));
  fireEvent.click(await screen.findByRole("button", { name: "Skip" }));
  await firstWrite;
  await disconnectAroundReply(client);

  if (disconnectFails) expect((await client.mediaReview()).stories.some(({ id }) => id === story.id)).toBe(false);
  else expect(writes).toEqual([path]);
});

it("saves a changed link with its scheme, and drops the story's title from a link to another page", async () => {
  const daemon = new FakeDaemon({});
  daemon.mediaOn = true;
  daemon.mediaReviewData.stories = [{
    id: "linked", title: "Export release", link: "https://example.com/release", sources: [{ kind: "check", title: "Facts checked", detail: "" }], versions: [
      { draftId: "x-draft", revision: 1, platform: "x", time: "", limit: 280, text: "CSV export is available.\n\nhttps://example.com/release" },
    ],
  }];
  const client = daemon.client();
  const decide = vi.spyOn(client, "decideMediaReviewDraft");
  render(<MediaScreen enabled client={client} view="today" />);
  fireEvent.click(await screen.findByRole("button", { name: /Review/ }));
  await screen.findByRole("textbox", { name: "Post text for X" });
  const card = () => document.querySelector("[data-link-card]");
  expect(card()?.textContent).toContain("Export release");
  expect(document.querySelector("[data-checked]")).not.toBeNull();
  click(null, "Add a link");
  fireEvent.change(screen.getByLabelText("Link"), { target: { value: "example.com/article" } });
  expect(card()).toBeNull();
  expect(screen.getByText("example.com/article")).toBeTruthy();
  // the check was of the words as they came: not of these
  expect(document.querySelector("[data-checked]")).toBeNull();
  click(null, "Approve");

  await waitFor(() => expect(decide).toHaveBeenCalledWith("x-draft", { action: "edit", revision: 1, text: "CSV export is available.\n\nhttps://example.com/article" }));
});

it("drops the facts check once words are saved, even when the old words are saved back", async () => {
  const daemon = new FakeDaemon({});
  daemon.mediaOn = true;
  daemon.mediaReviewData.stories = [{
    id: "checked", title: "Export release", sources: [{ kind: "check", title: "Facts checked", detail: "Against the source" }], versions: [
      { draftId: "x-draft", revision: 1, platform: "x", time: "", limit: 280, text: "CSV export is available." },
    ],
  }];
  const client = daemon.client();
  const decide = vi.spyOn(client, "decideMediaReviewDraft");
  render(<MediaScreen enabled client={client} view="today" />);
  fireEvent.click(await screen.findByRole("button", { name: /Review/ }));
  const box = await screen.findByRole("textbox", { name: "Post text for X" });
  const badge = () => document.querySelector("[data-checked]");
  const tooltip = () => document.querySelector("[data-story]")!.getAttribute("title") ?? "";
  expect(badge()).not.toBeNull();
  expect(tooltip()).toContain("Against the source");
  for (const [i, words] of ["CSV export supports headers.", "CSV export is available."].entries()) {
    fireEvent.change(box, { target: { value: words } });
    fireEvent.blur(box);
    await waitFor(() => expect(decide).toHaveBeenCalledTimes(i + 1));
    await act(async () => { await decide.mock.results[i].value; });
  }
  expect(badge()).toBeNull();
  expect(tooltip()).not.toContain("Against the source");
});

it("saves a held bare link with its scheme though nothing was typed", async () => {
  const daemon = new FakeDaemon({});
  daemon.mediaOn = true;
  daemon.mediaReviewData.stories = [{
    id: "bare", title: "Export release", sources: [], versions: [
      { draftId: "x-draft", revision: 1, platform: "x", time: "", limit: 280, text: "CSV export is available.\n\nexample.com/release" },
    ],
  }];
  const [version] = daemon.mediaReviewData.stories[0].versions;
  render(<MediaScreen enabled client={daemon.client()} view="today" />);
  fireEvent.click(await screen.findByRole("button", { name: /Review/ }));
  await screen.findByRole("textbox", { name: "Post text for X" });
  click(null, "Approve");

  await waitFor(() => expect(daemon.mediaReviewDecision("x-draft")?.state).toBe("scheduled"));
  expect(version.text).toBe("CSV export is available.\n\nhttps://example.com/release");
});

it("gives each account its own card where two on one network drafted a story, so neither takes the other's words", async () => {
  const daemon = new FakeDaemon({});
  daemon.mediaOn = true;
  daemon.mediaReviewData.stories = [{
    id: "two", title: "Winter Blend", sources: [], versions: [
      { draftId: "x-draft", revision: 1, platform: "x", time: "", limit: 280, text: "Winter Blend is back.", accountId: "x-main" },
      { draftId: "x-other", revision: 1, platform: "x", time: "", limit: 280, text: "Our roastery has Winter Blend again.", accountId: "x-second" },
    ],
  }];
  const client = daemon.client();
  const decide = vi.spyOn(client, "decideMediaReviewDraft");
  render(<MediaScreen enabled client={client} view="today" />);
  fireEvent.click(await screen.findByRole("button", { name: /Review/ }));
  const box = () => screen.getByRole("textbox", { name: "Post text for X" }) as HTMLTextAreaElement;
  await screen.findByRole("textbox", { name: "Post text for X" });
  expect(box().value).toBe("Winter Blend is back.");
  click(null, "Approve");
  await waitFor(() => expect(box().value).toBe("Our roastery has Winter Blend again."));
  click(null, "Approve");

  // each draft is approved as it was written: neither is edited into the other's
  await waitFor(() => expect(daemon.mediaReviewDecision("x-other")?.state).toBe("scheduled"));
  expect(decide.mock.calls.map(([id, decision]) => [id, decision.action])).toEqual([["x-draft", "approve"], ["x-other", "approve"]]);
});

it("brings a held newsletter to the review, where changing its words makes it ready to send", async () => {
  const daemon = new FakeDaemon({});
  daemon.mediaOn = true;
  const held: EmailDraft = {
    id: "email-1", revision: 1, state: "embargoed", accountId: "mailchimp", provider: "mailchimp", providerName: "Mailchimp",
    sender: { name: "Fernhill", email: "hello@fernhill.example" }, subject: "Weekday hours", previewText: "",
    blocks: [{ type: "heading", text: "We open at seven on weekdays from Monday." }], audienceId: "f1", audienceName: "Regulars",
    segmentId: null, segmentName: null, canSchedule: true, segments: false, live: false, at: null, dueAt: null, sentAt: null,
    created: "2026-12-16T09:00:00+00:00", delivery: null, note: null, stats: null,
    reasons: ["A claim could not be verified against quotable sources."],
  };
  daemon.mediaReviewData.emails = [held];
  const client = daemon.client();
  vi.spyOn(client, "mediaEmailAudiences").mockResolvedValue({ canSegment: false, audiences: [] });
  vi.spyOn(client, "decideMediaEmail").mockResolvedValue({ ...held, revision: 2, state: "awaiting_approval", reasons: [] });
  render(<MediaScreen enabled client={client} view="today" />);
  fireEvent.click(await screen.findByRole("button", { name: /Review/ }));
  const body = await screen.findByLabelText("Heading 1");
  const ready = () => !(screen.getByRole("button", { name: "Approve" }) as HTMLButtonElement).disabled;
  expect(ready()).toBe(false);
  fireEvent.change(body, { target: { value: "We open at seven on weekdays." } });
  fireEvent.blur(body);
  await waitFor(() => expect(ready()).toBe(true));
});

it.each([false, true])("reviews email in the story and supports skipping only email (%s)", async (skip) => {
  const daemon = new FakeDaemon({});
  daemon.mediaOn = true;
  seedDemoEmail(daemon);
  daemon.mediaReviewData = demoMediaReview();
  const [story] = daemon.mediaReviewData.stories;
  const emailId = story.email!.id;
  const socialIds = story.versions.map((version) => version.draftId);
  const client = daemon.client();
  expect((await client.mediaReview()).emails ?? []).toHaveLength(0);
  render(<MediaScreen enabled client={client} view="today" />);
  fireEvent.click(await screen.findByRole("button", { name: /Review/ }));
  const emailTab = await screen.findByRole("tab", { name: "Email newsletter" });
  expect(screen.getByRole("status").textContent).toMatch(/LinkedIn.*email/i);
  expect(screen.getByText("Fernhill Coffee")).toBeTruthy();
  expect(screen.getByText("4 versions")).toBeTruthy();
  expect(approve().textContent).toContain("Approve");
  const schedule = document.querySelector<HTMLElement>("[data-when]")!;
  expect(within(schedule).getByRole("img", { name: "Email" })).toBeTruthy();
  expect(schedule.querySelector("time")?.dateTime).toBe(story.email?.at);
  fireEvent.click(emailTab);
  const preview = await screen.findByRole("region", { name: "Email version" });
  const inbox = within(preview).getByRole("region", { name: "Inbox preview" });
  const message = within(preview).getByRole("article", { name: "Opened message" });
  expect(within(message).getByRole("img").getAttribute("src")).toBe(BLEND_PICTURE);
  expect(await within(message).findByText(`to Regulars (${(1204).toLocaleString()})`)).toBeTruthy();
  const subject = within(message).getByRole<HTMLInputElement>("textbox", { name: "Subject" });
  const previewText = within(inbox).getByRole<HTMLInputElement>("textbox", { name: "Preview text" });
  const revisedSubject = "Winter Blend returns this Thursday";
  const revisedPreview = "Dark chocolate and roasted hazelnut.";
  expect(within(inbox).getByText(subject.value)).toBeTruthy();
  if (skip) {
    click(null, "Skip email");
    await screen.findByRole("textbox", { name: "Post text for X" });
    expect(socialIds.every((id) => daemon.mediaReviewDecision(id) === undefined)).toBe(true);
    expect((await client.mediaEmailDraft(emailId)).state).toBe("skipped");
    expect(screen.queryByRole("tab", { name: "Email newsletter" })).toBeNull();
    expect(screen.getByText("3 versions")).toBeTruthy();
    expect(within(schedule).queryByRole("img", { name: "Email" })).toBeNull();
  } else {
    fireEvent.change(subject, { target: { value: revisedSubject } });
    fireEvent.blur(subject);
    expect(within(inbox).getByText(revisedSubject)).toBeTruthy();
    fireEvent.change(previewText, { target: { value: revisedPreview } });
    fireEvent.blur(previewText);
  }
  fireEvent.click(approve());
  await waitFor(() => expect(socialIds.map((id) => daemon.mediaReviewDecision(id)?.state)).toEqual(["scheduled", "scheduled", "scheduled"]));
  const kept = await client.mediaEmailDraft(emailId);
  expect(kept.state).toBe(skip ? "skipped" : "scheduled");
  if (!skip) expect(kept).toMatchObject({ subject: revisedSubject, previewText: revisedPreview });
});

it("skips the replacement email when the whole story is skipped after adding email again", async () => {
  const daemon = new FakeDaemon({});
  daemon.mediaOn = true;
  seedDemoEmail(daemon);
  daemon.mediaReviewData = demoMediaReview();
  const [story] = daemon.mediaReviewData.stories;
  const emailId = story.email!.id;
  const client = daemon.client();
  render(<MediaScreen enabled client={client} view="today" />);
  fireEvent.click(await screen.findByRole("button", { name: /Review/ }));
  fireEvent.click(await screen.findByRole("tab", { name: "Email newsletter" }));
  click(null, "Skip email");
  await screen.findByRole("textbox", { name: "Post text for X" });
  click(null, "Add network");
  fireEvent.click(await screen.findByRole("menuitem", { name: "Email newsletter" }));
  await screen.findByRole("region", { name: "Email version" });
  expect((await client.mediaEmailDraft(emailId)).state).toBe("awaiting_approval");
  fireEvent.click(tab("X"));
  click(null, "Skip");
  await waitFor(async () => expect((await client.mediaEmailDraft(emailId)).state).toBe("skipped"));
});

it("approves an Instagram story with the picture the engine drafted it with, as it is", async () => {
  const daemon = new FakeDaemon({});
  daemon.mediaOn = true;
  daemon.mediaReviewData.stories = [{
    id: "engine-story", title: "Winter Blend", sources: [], versions: [
      { draftId: "ig-draft", revision: 2, platform: "instagram", time: "", limit: 2200, text: "Winter Blend is back.", media: [{ kind: "image", url: "https://fernhill.coffee/winter.jpg", width: 1080, height: 1350 }] },
    ],
  }];
  const client = daemon.client();
  const decide = vi.spyOn(client, "decideMediaReviewDraft");
  render(<MediaScreen enabled client={client} view="today" />);
  fireEvent.click(await screen.findByRole("button", { name: /Review/ }));
  // the picture the engine holds counts: nothing says the post needs one, and Approve is ready
  await screen.findByRole("textbox", { name: "Post text for Instagram" });
  expect(screen.getByRole("status").textContent).not.toContain("needs a picture");
  expect(approve().getAttribute("aria-disabled")).toBe("false");
  click(null, "Approve");
  await waitFor(() => expect(decide).toHaveBeenCalledWith("ig-draft", { action: "approve", revision: 2 }));
});

it("a version drafted without its picture is repaired in the review, kept by the engine, and approved on the revision that kept it", async () => {
  const daemon = new FakeDaemon({});
  daemon.mediaOn = true;
  daemon.mediaReviewData.accounts = [{ id: "ig-main", platform: "instagram", handle: "@fernhill" }, { id: "bsky", platform: "bluesky", handle: "@fernhill.bsky.social" }];
  daemon.mediaReviewData.stories = [{
    id: "mixed", title: "Winter Blend", sources: [], versions: [
      { draftId: "x-draft", revision: 1, platform: "x", time: "", limit: 280, text: "Winter Blend is back." },
      { draftId: "ig-draft", revision: 1, platform: "instagram", time: "", limit: 2200, text: "Winter Blend is back.", accountId: "ig-main" },
    ],
  }];
  const client = daemon.client();
  const decide = vi.spyOn(client, "decideMediaReviewDraft");
  render(<MediaScreen enabled client={client} view="today" />);
  fireEvent.click(await screen.findByRole("button", { name: /Review/ }));
  fireEvent.click(await screen.findByRole("tab", { name: /^Instagram/ }));
  expect(screen.getByRole("status").textContent).toContain("needs a picture");
  expect(approve().getAttribute("aria-disabled")).toBe("true");
  // Change offers the networks of this story only: an account on another network would be dropped on save
  click(null, "Change");
  expect(screen.queryByLabelText("Post to Bluesky")).toBeNull();
  click(null, "Change");

  // the words are changed too: saved with the picture, and not refused for the picture that is still missing
  fireEvent.change(screen.getByRole("textbox", { name: "Post text for Instagram" }), { target: { value: "Winter Blend is back on Thursday." } });
  fireEvent.click(screen.getAllByRole("button", { name: "Add a picture or video" })[0]);
  fireEvent.click(screen.getByRole("button", { name: "Use an address" }));
  fireEvent.change(screen.getByLabelText("Address of the picture or video"), { target: { value: "https://fernhill.coffee/img/winter-blend.jpg" } });
  fireEvent.click(screen.getByRole("button", { name: "Add" }));
  await waitFor(() => expect(daemon.mediaReviewData.stories[0].versions[1].media?.[0]?.url).toBe("https://fernhill.coffee/img/winter-blend.jpg"));
  // only the Instagram version got a picture: X stays as it was drafted
  expect(daemon.mediaReviewData.stories[0].versions[0].media ?? []).toHaveLength(0);

  // away and back: the engine's picture is what Instagram opens with
  fireEvent.click(screen.getByRole("button", { name: /Back to Today/ }));
  fireEvent.click(await screen.findByRole("button", { name: /Review/ }));
  fireEvent.click(await screen.findByRole("tab", { name: /^Instagram/ }));
  expect(screen.getByRole("status").textContent).not.toContain("needs a picture");
  click(null, "Approve");
  // the approval carries the revision the picture was kept at, and both versions are scheduled
  await waitFor(() => expect(daemon.mediaReviewDecision("ig-draft")?.state).toBe("scheduled"));
  expect(decide).toHaveBeenCalledWith("ig-draft", expect.objectContaining({ action: "approve", revision: daemon.mediaReviewDecision("ig-draft")!.revision }));
  expect(daemon.mediaReviewDecision("x-draft")?.state).toBe("scheduled");
});

it("keeps each network's picture to its own version, and a time chosen in Change reaches the engine for the version it was chosen on", async () => {
  const daemon = new FakeDaemon({});
  daemon.mediaOn = true;
  daemon.mediaReviewData.stories = [{
    id: "mixed", title: "Winter Blend", sources: [], versions: [
      { draftId: "x-draft", revision: 1, platform: "x", time: "", limit: 280, text: "Winter Blend is back." },
      { draftId: "ig-draft", revision: 1, platform: "instagram", time: "", limit: 2200, text: "Winter Blend is back.", media: [{ kind: "image", url: "https://fernhill.coffee/winter.jpg", width: 1080, height: 1350 }] },
    ],
  }];
  const client = daemon.client();
  render(<MediaScreen enabled client={client} view="today" />);
  fireEvent.click(await screen.findByRole("button", { name: /Review/ }));
  await screen.findByRole("textbox", { name: "Post text for X" });
  // X has no picture of its own; Instagram's is not shown on it, and X is not held up for lacking one
  expect(document.querySelector("[data-media-item]")).toBeNull();
  expect(tab("X").querySelector("[data-dot]")!.getAttribute("data-dot")).toBe("ok");
  fireEvent.click(tab("Instagram"));
  expect(document.querySelector("[data-media-item=image]")).not.toBeNull();

  click(null, "Change");
  fireEvent.change(screen.getByLabelText("X date"), { target: { value: "2026-12-18" } });
  click(null, "X time");
  fireEvent.change(within(screen.getByRole("dialog", { name: "X time" })).getByRole("textbox"), { target: { value: "17:30" } });
  click(null, "Approve");

  await waitFor(() => expect(daemon.mediaReviewTimes.has("x-draft")).toBe(true));
  // the time belongs to X alone: Instagram goes out when the engine picks
  expect(new Date(daemon.mediaReviewTimes.get("x-draft")!).getTime()).toBe(new Date("2026-12-18T17:30").getTime());
  expect(daemon.mediaReviewTimes.has("ig-draft")).toBe(false);
});

it("keeps what Change decided: leaving and opening the review again shows the time and account, and approval uses them", async () => {
  const daemon = new FakeDaemon({});
  daemon.mediaOn = true;
  daemon.mediaReviewData.accounts = [
    { id: "x-main", platform: "x", handle: "@fernhill" }, { id: "x-second", platform: "x", handle: "@fernhillcafe" },
    { id: "ig-main", platform: "instagram", handle: "@fernhill" },
  ];
  daemon.mediaReviewData.stories = [{
    id: "mixed", title: "Winter Blend", sources: [], versions: [
      { draftId: "x-draft", revision: 1, platform: "x", time: "", limit: 280, text: "Winter Blend is back.", accountId: "x-main" },
      { draftId: "ig-draft", revision: 1, platform: "instagram", time: "", limit: 2200, text: "Winter Blend is back.", accountId: "ig-main", media: [{ kind: "image", url: "https://fernhill.coffee/winter.jpg", width: 1080, height: 1350 }] },
    ],
  }];
  const client = daemon.client();
  render(<MediaScreen enabled client={client} view="today" />);
  fireEvent.click(await screen.findByRole("button", { name: /Review/ }));
  await screen.findByRole("textbox", { name: "Post text for X" });
  click(null, "Change");
  fireEvent.change(screen.getByLabelText("X date"), { target: { value: "2026-12-18" } });
  click(null, "X time");
  const entry = within(screen.getByRole("dialog", { name: "X time" })).getByRole("textbox");
  fireEvent.change(entry, { target: { value: "17:30" } });
  fireEvent.keyDown(entry, { key: "Enter" });
  fireEvent.change(screen.getByLabelText("X account"), { target: { value: "x-second" } });
  // closing Change keeps it, without approving anything
  click(null, "Change");
  await waitFor(() => expect(daemon.mediaReviewPlans.some((p) => p.id === "x-draft" && p.accountId === "x-second")).toBe(true));
  expect(daemon.mediaReviewTimes.size).toBe(0);

  // away and back: the engine's plan is what the story opens with
  fireEvent.click(screen.getByRole("button", { name: /Back to Today/ }));
  fireEvent.click(await screen.findByRole("button", { name: /Review/ }));
  await screen.findByRole("textbox", { name: "Post text for X" });
  click(null, "Change");
  expect((screen.getByLabelText("X date") as HTMLInputElement).value).toBe("2026-12-18");
  expect((screen.getByLabelText("X account") as HTMLSelectElement).value).toBe("x-second");
  click(null, "X time");
  const reopened = within(screen.getByRole("dialog", { name: "X time" })).getByRole("textbox") as HTMLInputElement;
  const expected = new Date("2026-12-18T17:30");
  expect(reopened.value).toBe(expected.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" }));
  fireEvent.keyDown(reopened, { key: "Escape" });

  click(null, "Approve");
  await waitFor(() => expect(daemon.mediaReviewTimes.has("x-draft")).toBe(true));
  expect(new Date(daemon.mediaReviewTimes.get("x-draft")!).getTime()).toBe(expected.getTime());
});

it("a network switched off in Change is skipped without its words being sent, so the others can be approved", async () => {
  const daemon = new FakeDaemon({});
  daemon.mediaOn = true;
  daemon.mediaReviewData.stories = [{
    id: "mixed", title: "Winter Blend", sources: [], versions: [
      { draftId: "x-draft", revision: 1, platform: "x", time: "", limit: 280, text: "Winter Blend is back." },
      { draftId: "ig-draft", revision: 1, platform: "instagram", time: "", limit: 2200, text: "Winter Blend is back.", media: [{ kind: "image", url: "https://fernhill.coffee/winter.jpg", width: 1080, height: 1350 }] },
    ],
  }];
  const client = daemon.client();
  render(<MediaScreen enabled client={client} view="today" />);
  fireEvent.click(await screen.findByRole("button", { name: /Review/ }));
  fireEvent.change(await screen.findByRole("textbox", { name: "Post text for X" }), { target: { value: "x".repeat(300) } });
  click(null, "Change");
  fireEvent.click(screen.getByLabelText("Post to X"));
  fireEvent.click(tab("Instagram"));
  click(null, "Approve");

  // the engine refuses words over the limit, so the story only finishes if the switched-off X words were never sent:
  // X is skipped, Instagram is scheduled, and nothing is left to review
  await waitFor(() => expect(daemon.mediaReviewDecision("ig-draft")?.state).toBe("scheduled"));
  expect(daemon.mediaReviewDecision("x-draft")?.state).toBe("skipped");
  expect(screen.queryByRole("alert")).toBeNull();
});

it.each([
  ["an untouched Media draft", false, false],
  ["words the person saved", true, true],
])("warns about length only for words the person changed: %s over the limit", async (_what, own, warns) => {
  const daemon = new FakeDaemon({});
  daemon.mediaOn = true;
  daemon.mediaReviewData.stories = [{
    id: "long", title: "Winter Blend", sources: [], versions: [
      { draftId: "x-draft", revision: 1, platform: "x", time: "", limit: 280, text: "Winter Blend. ".repeat(25), own },
    ],
  }];
  render(<MediaScreen enabled client={daemon.client()} view="today" />);
  fireEvent.click(await screen.findByRole("button", { name: /Review/ }));
  await screen.findByRole("textbox", { name: "Post text for X" });
  expect(screen.getByRole("status").getAttribute("data-state")).toBe(warns ? "problem" : "ok");
  expect(tab("X").querySelector("[data-dot]")!.getAttribute("data-dot")).toBe(warns ? "over" : "ok");
  expect(screen.queryByRole("button", { name: /Shorten for/ }) !== null).toBe(warns);
});

it("puts Today's too-long dot only on words the person changed or saved", () => {
  const [story] = FIXTURE_REVIEW.stories;
  const long = { platform: "x" as const, time: "", limit: 280, text: "Winter Blend. ".repeat(25) };
  expect(isOver(story, long, INITIAL_REVIEW)).toBe(false);
  expect(isOver(story, { ...long, own: true }, INITIAL_REVIEW)).toBe(true);
  expect(isOver(story, long, { ...INITIAL_REVIEW, texts: { [story.id]: { x: `${long.text}And more.` } } })).toBe(true);
});

it("opens a story with a tab per platform, fitted to each, and approving it moves on", async () => {
  render(<MediaScreen enabled />);
  fireEvent.click(screen.getByRole("button", { name: /Cupping night, Friday/ }));
  expect(heading()).toContain("Cupping night, Friday");
  // every connected network has a tab; the story was drafted for two of them
  const drafted = () => screen.getAllByRole("tab").filter((t) => t.getAttribute("data-state") === "on");
  expect(drafted()).toHaveLength(2);

  // back to Today, then the Review button opens the first story: three platforms
  click(null, "Back to Today");
  click(null, /Review/);
  expect(heading()).toContain(STORIES[0].title);
  expect(drafted()).toHaveLength(3);
  // the post is previewed as the connected account's, not under the story's own title
  expect(document.querySelector("[data-avatar=account]")!.textContent).toBe(ACCOUNTS[0].name[0]);
  // with the picture it was drafted with, and Ask Media to change it under it
  expect(document.querySelector("[data-media-item=image]")).not.toBeNull();
  expect(screen.getByRole("textbox", { name: "Ask Encore to change it" })).toBeTruthy();
  expect(within(screen.getByRole("group", { name: "Suggestions" })).getAllByRole("button")).toHaveLength(3);
  // the link the words end with is drawn as its card, not left in the words
  expect(document.querySelector("[data-link-card]")).not.toBeNull();
  expect((screen.getByRole("textbox", { name: "Post text for X" }) as HTMLTextAreaElement).value).not.toContain("fernhill.coffee/");
  expect(tab("Bluesky").querySelector("[data-dot]")!.getAttribute("data-dot")).toBe("ok");
  // the network left off is said with the engine's reason
  expect(screen.getByRole("status").textContent).toContain(FIXTURE_REVIEW.omissions![0].reason);
  expect(approve().getAttribute("aria-disabled")).toBe("false");
  click(null, "Approve");
  // the story is approved and the review moves on to the next one
  await waitFor(() => expect(heading()).toContain(STORIES[1].title));
});

it("walks the whole morning: every story, the replies, the held post, then the all-clear, and Today shows the posts scheduled", async () => {
  render(<MediaScreen enabled />);
  click(null, /Review/);
  for (const story of FIXTURE_REVIEW.stories) {
    await waitFor(() => expect(heading()).toContain(story.title));
    click(null, "Approve");
  }
  await screen.findByText("Replies");

  // the replies: Approve all, then on
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Replies");
  click(null, /Approve all 3/);
  click(null, /Continue/);

  // the held post: the suggested way out
  expect(screen.getByRole("heading", { level: 1 }).textContent).toContain(HELD.title);
  expect((screen.getByRole("radio", { name: /Post it without the name/ }) as HTMLInputElement).checked).toBe(true);
  click(null, /Continue/);

  expect(document.querySelector("[data-all-clear]")).toBeTruthy();
  click(null, "Back to Today");
  const posts = within(screen.getByRole("region", { name: "Posts" })).getAllByRole("button");
  // beside the one that had already gone out
  expect(posts.filter((p) => !p.hasAttribute("data-sent")).map((p) => p.hasAttribute("data-scheduled"))).toEqual([true, true, true, true, true]);
  expect(document.querySelector("[data-held]")).toBeNull();
  expect(document.querySelectorAll("[data-flag]")).toHaveLength(0);
});

it("after entering from a later row, the next step is the first one still waiting, not the all-clear", () => {
  render(<MediaScreen enabled />);
  fireEvent.click(screen.getByRole("button", { name: new RegExp(HELD.title) }));
  expect(screen.getByRole("heading", { level: 1 }).textContent).toContain(HELD.title);
  click(null, /Continue/);
  expect(document.querySelector("[data-all-clear]")).toBeNull();
  expect(heading()).toContain(STORIES[0].title);
});

it("shortens the words as they stand now, not the fixture's, and only offers Shorten while a version is over", () => {
  render(<MediaScreen enabled />);
  click(null, /Review/);
  expect(screen.queryByRole("button", { name: /Shorten for/ })).toBeNull();

  fireEvent.click(tab("Bluesky"));
  const box = () => screen.getByRole("textbox", { name: "Post text for Bluesky" }) as HTMLTextAreaElement;
  fireEvent.change(box(), { target: { value: "Custom copy that is mine. ".repeat(14) } });
  // 364 characters, the last a space the engine strips before it counts
  expect(screen.getByRole("status").textContent).toContain("63 characters too long");
  click(null, /Shorten for Bluesky/);
  expect(box().value).toContain("Custom copy that is mine.");
  expect(box().value.length).toBeLessThanOrEqual(300);
  click(null, "Keep");
  expect(screen.queryByRole("button", { name: /Shorten for/ })).toBeNull();
});

it("holds a post, offers its ways out as words to change plus Write your own, and what is typed is what goes out", () => {
  render(<MediaScreen enabled />);
  fireEvent.click(screen.getByRole("button", { name: new RegExp(HELD.title) }));
  // the suggested way out opens with its words, editable
  const box = () => screen.getByRole("textbox", { name: "The post" }) as HTMLTextAreaElement;
  expect(box().value).toBe(HELD.options[0].post);
  expect(box().value).not.toContain(HELD.name);

  // no source holds a public post of the customer's, so linking it isn't offered (and the private draft can't go that way)
  expect(HELD.publicPost).toBeUndefined();
  expect(screen.queryByRole("radio", { name: /Link their own public post/ })).toBeNull();
  // the suggested way out can't carry the private ticket's draft (and its customer) either
  fireEvent.change(box(), { target: { value: `Thanks to the ${HELD.name} team for the first order.` } });
  expect((screen.getByRole("button", { name: /Continue/ }) as HTMLButtonElement).disabled).toBe(true);

  fireEvent.click(screen.getByRole("radio", { name: /Write your own/ }));
  expect(box().value).toBe("");
  expect((screen.getByRole("button", { name: /Continue/ }) as HTMLButtonElement).disabled).toBe(true);
  // the customer's name from the private ticket can't be typed back in
  fireEvent.change(box(), { target: { value: `Thanks ${HELD.name}!` } });
  expect(screen.getByRole("status").textContent).toContain(HELD.name);
  expect((screen.getByRole("button", { name: /Continue/ }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.change(box(), { target: { value: "Gift boxes are ready to send. Thanks for waiting." } });
  expect(document.querySelector("[data-preview=x]")!.textContent).toContain("Gift boxes are ready to send.");
  click(null, /Continue/);

  // the post on Today is released with the typed words, not the held draft
  click(null, "Back to Today");
  const row = screen.getByRole("button", { name: new RegExp(HELD.title) });
  expect(row.hasAttribute("data-scheduled")).toBe(true);
  expect(row.textContent).toContain("Gift boxes are ready to send. Thanks for waiting.");
  expect(row.textContent).not.toContain(HELD.name);
});

function Replies() {
  const [state, dispatch] = useReview();
  // "remount" leaves the step and comes back to it, as Back to Today and Review do, with the review state kept above
  const [visit, setVisit] = useState(0);
  return (
    <>
      <button type="button" data-remount onClick={() => setVisit((v) => v + 1)}>remount</button>
      <RepliesStep key={visit} state={state} dispatch={dispatch} onBack={() => {}} onNext={() => {}} />
    </>
  );
}

it("opens the row's own conversation in a sheet, says Copied only once the clipboard took the words, and a refused write leaves the button usable", async () => {
  const write = vi.fn().mockRejectedValueOnce(new Error("refused")).mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { value: { writeText: write }, configurable: true });
  render(<Replies />);
  const button = (n: number) => within(screen.getByRole("region", { name: "You send" })).getAllByRole("button")[n];
  const sheet = () => screen.getByRole("dialog");

  // the original messages are literals here, so a row that opened another's conversation would not pass
  const rows = [
    { name: "Ruth Okafor", original: "We need coffee for a 40-person office. Which bag should we start with?" },
    { name: "Jonas Weber", original: "the Winter Blend made our whole kitchen smell like Christmas" },
  ];

  await act(async () => { fireEvent.click(button(0)); });
  expect(sheet().getAttribute("aria-label")).toContain(rows[0].name);
  expect(sheet().querySelector("[data-original]")!.textContent).toBe(rows[0].original);
  // the write was refused: the sheet says so, and the button is as it was
  expect(sheet().textContent).toContain("Not copied yet");
  expect(button(0).textContent).toContain("Copy and open");

  await act(async () => { fireEvent.click(button(0)); });
  expect(button(0).textContent).toContain("Copied");
  expect(sheet().textContent).not.toContain("Not copied yet");

  fireEvent.click(within(sheet()).getByRole("button", { name: "Close sheet" }));
  expect(screen.queryByRole("dialog")).toBeNull();

  await act(async () => { fireEvent.click(button(1)); });
  expect(sheet().getAttribute("aria-label")).toContain(rows[1].name);
  expect(sheet().querySelector("[data-original]")!.textContent).toBe(rows[1].original);
  expect(sheet().textContent).not.toContain(rows[0].original);
  expect(within(sheet()).getByRole("link").getAttribute("href")).toBe(REPLIES.find((r) => r.name === rows[1].name)!.url);
  expect(sheet().textContent).toContain("Copied");

  // back to Ruth after Jonas, the write refused: the clipboard still holds Jonas's reply, so Ruth's earlier success is
  // not "Copied" now, and Copy stays there to try again
  fireEvent.click(within(sheet()).getByRole("button", { name: "Close sheet" }));
  write.mockRejectedValueOnce(new Error("refused"));
  await act(async () => { fireEvent.click(button(0)); });
  expect(sheet().getAttribute("aria-label")).toContain(rows[0].name);
  expect(sheet().textContent).toContain("Not copied yet");
  expect(button(0).textContent).toContain("Copy and open");
  await act(async () => { fireEvent.click(within(sheet()).getByRole("button", { name: "Copy" })); });
  expect(sheet().textContent).not.toContain("Not copied yet");
  expect(write).toHaveBeenLastCalledWith(REPLIES.find((r) => r.name === rows[0].name)!.copy);

  // one write at a time: while Ruth's is pending, Jonas's row cannot start another
  let settle: () => void = () => {};
  write.mockImplementationOnce(() => new Promise<void>((resolve) => { settle = resolve; }));
  const before = write.mock.calls.length;
  await act(async () => { fireEvent.click(button(0)); });
  expect(write).toHaveBeenCalledTimes(before + 1);
  expect((button(1) as HTMLButtonElement).disabled).toBe(true);
  await act(async () => { fireEvent.click(button(1)); });
  expect(write).toHaveBeenCalledTimes(before + 1);
  // leaving and coming back to the step does not unlock the others while that write is still pending
  fireEvent.click(document.querySelector("[data-remount]")!);
  expect((button(1) as HTMLButtonElement).disabled).toBe(true);
  await act(async () => { fireEvent.click(button(1)); });
  expect(write).toHaveBeenCalledTimes(before + 1);
  await act(async () => { settle(); });
  expect((button(1) as HTMLButtonElement).disabled).toBe(false);
  // the answer to that write was kept for the step that came back
  expect(button(0).textContent).toContain("Copied");
});

it("keeps a trailing command only while it leaves room, else shortens the whole text within the limit, and stays put on a second pass", () => {
  const long = { platform: "bluesky" as const, time: "11:00", limit: 300, text: `Short note before it. ${"More words here. ".repeat(6)}\n\nbrew ${"x".repeat(320)}` };
  const once = shorten(long, long.text)!;
  expect(once.text.length).toBeLessThanOrEqual(300);
  expect(once.text.startsWith("Short note before it.")).toBe(true);
  expect(shorten(long, once.text)).toBeNull();

  // a command that fits is kept whole beside the prose
  const fits = { ...long, text: `${"Words go on. ".repeat(30)}\n\nbrew upgrade coldframe` };
  expect(shorten(fits, fits.text)!.text.endsWith("\n\nbrew upgrade coldframe")).toBe(true);
});

it("takes back a reply's approval when its words are changed", () => {
  render(<Replies />);
  const detail = () => screen.getByRole("complementary", { name: /reply$/ });
  const ade = () => screen.getByRole("button", { name: /Ade Bankole/ });
  click(detail(), "Approve");
  expect(ade().textContent).toContain("Approved");
  // Approve moved on to the next reply: come back to the approved one
  fireEvent.click(ade());
  expect(within(detail()).getByRole("button", { name: "Approved" })).toBeTruthy();
  click(detail(), "Edit");
  fireEvent.change(screen.getByRole("textbox", { name: "Edit the reply" }), { target: { value: "@adebankole Changed words." } });
  click(detail(), "Save");
  expect(within(detail()).getByRole("button", { name: "Approve" })).toBeTruthy();
  expect(ade().textContent).not.toContain("Approved");
});
