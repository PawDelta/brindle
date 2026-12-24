import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import { FakeDaemon } from "../../test/fakeDaemon";
import { automationData } from "../../test/mediaOutreach";
import { MediaAutomation } from "./AutomationView";
import { MediaReplies } from "./RepliesView";
import type { Draft, Who } from "./types";

afterEach(cleanup);

const tab = (name: RegExp) => screen.getByRole("tab", { name });
const row = (name: RegExp) => screen.getAllByRole("button").find((b) => b.closest("li") && name.test(b.textContent ?? ""))!;
const detail = () => within(screen.getByRole("complementary"));
const count = (name: RegExp) => Number(tab(name).textContent!.replace(/\D/g, ""));

const who: Who = { name: "Mina", handle: "@mina", platform: "x" };
const handoff = (channel: Draft["channel"], url: string): Draft => ({
  text: "There is a free trial.", channel, youSend: true, revision: 3, url,
});

function engine() {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  const reply = { id: "reply-row", target: "post:1", who, when: "09:12", post: "Does it support CSV?",
    draft: { text: "Yes, CSV is supported.", channel: "reply" as const, revision: 3, youSend: false } };
  const next = { ...reply, id: "reply-row-2", target: "post:2", who: { ...who, name: "Jo" },
    draft: { ...reply.draft, text: "Try the Reports page." } };
  daemon.mediaOutreach.replies = [{ ...reply, why: "Mentioned you" }, { ...next, why: "Mentioned you" }];
  daemon.mediaOutreach.leads = [{ ...reply, id: "lead-row", found: "Mentioned you", cold: false, signals: [] }];
  daemon.mediaAutomation = { ...structuredClone(automationData), offers: [] };
  return daemon;
}

it("shows the Replies header and an empty state when nothing is waiting", async () => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  render(<MediaReplies client={daemon.client()} />);
  await screen.findByRole("tab", { name: /^Replies/ });
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Replies");
  expect(document.querySelector("[data-empty]")).not.toBeNull();
});

it("queues an edited reply under its shared target and loads the remaining replies on return", async () => {
  const daemon = engine();
  const view = render(<MediaReplies client={daemon.client()} />);
  await screen.findByText("Yes, CSV is supported.");
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  fireEvent.change(screen.getByLabelText("Edit the draft"), { target: { value: "Yes, on the Reports page." } });
  fireEvent.click(screen.getByRole("button", { name: "Approve" }));
  await screen.findByText("Try the Reports page.");
  expect(daemon.mediaResolvedTargets.get("post:1")?.draft?.text).toBe("Yes, on the Reports page.");
  expect(count(/^Replies/)).toBe(1);
  expect(count(/^Listening/)).toBe(0);

  view.unmount();
  render(<MediaReplies client={daemon.client()} initial="listening" />);
  await screen.findByRole("tab", { name: /^Listening/ });
  expect(count(/^Replies/)).toBe(1);
  expect(count(/^Listening/)).toBe(0);
});

it.each([
  { platform: "x", channel: "reply", from: "listening", url: "https://x.com/jo/status/123" },
  { platform: "x", channel: "dm", from: "outreach", url: "https://x.com/messages/compose?recipient_id=456" },
  { platform: "bluesky", channel: "dm", from: "outreach", url: "https://bsky.app/messages/conversation" },
] as const)("hands a $platform $channel off at its destination and records that it was sent", async ({ platform, channel, from, url }) => {
  const daemon = engine();
  const item = { id: "lead-2", target: "post:other", who: { name: "Taylor", handle: "@taylor", platform },
    when: "09:30", post: "Any tools for this?", draft: handoff(channel, url), cold: true };
  daemon.mediaOutreach.leads.push({ ...item, found: "Tools", signals: [] });
  daemon.mediaOutreach.prospects.push({ ...item, id: "prospect-2", note: "Draft ready", state: "found" });
  const opened: string[] = [];
  render(<MediaReplies client={daemon.client()} initial={from} openUrl={async (url) => { opened.push(url); }} />);
  await screen.findByRole("tab", { name: /^Outreach/ });
  fireEvent.click(row(/Taylor/));
  fireEvent.click(detail().getByRole("button", { name: /You send/ }));
  const sheet = screen.getByRole("dialog");
  fireEvent.click(within(sheet).getByRole("button", { name: /Copy and open/ }));
  expect(opened).toEqual([url]);
  fireEvent.click(within(sheet).getByRole("button", { name: "Sent" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(daemon.mediaResolvedTargets.get("post:other")?.action).toBe("sent");
  expect(count(/^Listening/)).toBe(1);
  expect(count(/^Outreach/)).toBe(0);
});

it("keeps the reply and edit available when the engine refuses a decision", async () => {
  const daemon = engine();
  daemon.mediaFailWrites = true;
  render(<MediaReplies client={daemon.client()} />);
  fireEvent.click(await screen.findByRole("button", { name: "Edit" }));
  fireEvent.change(screen.getByLabelText("Edit the draft"), { target: { value: "CSV is available." } });
  fireEvent.click(screen.getByRole("button", { name: "Approve" }));
  await screen.findByRole("alert");
  expect((screen.getByLabelText("Edit the draft") as HTMLTextAreaElement).value).toBe("CSV is available.");
  expect(count(/^Replies/)).toBe(2);
});

it("loads a decision made elsewhere and shows the newly skipped target in Set aside", async () => {
  const daemon = engine();
  const first = render(<MediaReplies client={daemon.client()} />);
  await screen.findByText("Yes, CSV is supported.");
  first.unmount();
  await daemon.client().decideMediaOutreachTarget("post:1", { action: "skip", revision: 3 });

  render(<MediaReplies client={daemon.client()} initial="listening" />);
  const fold = await screen.findByRole("button", { name: /Set aside/ });
  expect(screen.queryByRole("list", { name: "Set aside" })).toBeNull();
  fireEvent.click(fold);
  expect(within(screen.getByRole("list", { name: "Set aside" })).getByText("Does it support CSV?")).toBeTruthy();
  expect(count(/^Replies/)).toBe(1);
  expect(count(/^Listening/)).toBe(0);
});

it("switches an asking rule off, filters it, and reads it back in a fresh view", async () => {
  const daemon = engine();
  const view = render(<MediaAutomation client={daemon.client()} />);
  const getRule = () => screen.findByRole("switch", { name: "Answer install questions" });
  expect((await getRule()).closest("li")?.dataset.state).toBe("asking");
  fireEvent.click(await getRule());
  await waitFor(() => expect(count(/^Off/)).toBe(1));
  fireEvent.click(tab(/^Off/));
  expect((await getRule()).getAttribute("aria-checked")).toBe("false");
  view.unmount();
  render(<MediaAutomation client={daemon.client()} />);
  expect((await getRule()).getAttribute("aria-checked")).toBe("false");
  fireEvent.click(await getRule());
  await waitFor(() => expect(count(/^On/)).toBe(1));
});
