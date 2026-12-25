import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { FakeDaemon } from "../../test/fakeDaemon";
import { holdMediaWrite } from "../../test/mediaSession";
import { INITIAL_REVIEW, reviewReducer, reviewSteps, startStep } from "../review/state";
import type { ReviewData } from "../review/types";
import { EmailEditor } from "./EmailEditor";
import type { EmailAudiences, EmailDraft } from "./types";

afterEach(cleanup);

const DRAFT: EmailDraft = {
  id: "email-1", revision: 1, state: "awaiting_approval", accountId: "mailchimp", provider: "mailchimp", providerName: "Mailchimp",
  sender: { name: "Acme", email: "news@acme.test" }, subject: "What shipped", previewText: "Three things worth a look",
  blocks: [{ type: "heading", text: "Exports now support CSV." }, { type: "paragraph", text: "Headers are included." }, { type: "button", label: "Read it", url: "https://acme.test/post" }],
  audienceId: "L1", audienceName: "Readers", segmentId: null, segmentName: null, canSchedule: true, segments: true, live: false,
  at: null, dueAt: null, sentAt: null, created: "2026-12-15T09:00:00+00:00", delivery: null, note: null, reasons: [], stats: null,
};
const AUDIENCES: EmailAudiences = { canSegment: true, audiences: [{ id: "L1", name: "Readers", size: 120, kind: "list", fromName: "", fromEmail: "", segments: [{ id: "7", name: "Customers", size: 40 }] }] };

type Decide = (id: string, revision: number, decision: { action: string }) => Promise<EmailDraft>;

/* The engine's answer to a decision: the next revision, and the state an approval or a skip leaves it in. */
const kept = (draft: EmailDraft): Decide => async (_id, revision, decision) => ({
  ...draft, revision: revision + 1,
  state: decision.action === "approve" ? "scheduled" : decision.action === "skip" ? "skipped" : draft.state,
});

function setup(draft: EmailDraft = DRAFT, decide?: Decide) {
  const client = {
    mediaEmailAudiences: vi.fn().mockResolvedValue(AUDIENCES),
    decideMediaEmail: vi.fn(decide ?? kept(draft)),
    mediaEmailDraft: vi.fn(), mediaEmailStats: vi.fn(),
  };
  const onDecided = vi.fn();
  render(<EmailEditor client={client as unknown as DaemonClient} draft={draft} backLabel="Calendar" onBack={() => {}} onDecided={onDecided} />);
  return { client, onDecided };
}

it("shows the email as it will sit in an inbox, and approving sends the revision on screen", async () => {
  const { client, onDecided } = setup();
  expect((screen.getByLabelText("Subject") as HTMLInputElement).value).toBe("What shipped");
  expect((screen.getByLabelText("Preview text") as HTMLInputElement).value).toBe("Three things worth a look");
  expect(within(screen.getByRole("region", { name: "Inbox preview" })).getByText("Acme")).toBeTruthy();
  expect(screen.getByLabelText("Heading 1")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Approve" }));
  await waitFor(() => expect(onDecided).toHaveBeenCalledWith("approved"));
  expect(client.decideMediaEmail).toHaveBeenCalledWith("email-1", 1, { action: "approve", expectedLive: false });
});

it("will not approve until it is clear who it goes to and who it is from", () => {
  setup({ ...DRAFT, audienceId: null, audienceName: null });
  expect((screen.getByRole("button", { name: "Approve" }) as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByRole("status").getAttribute("data-state")).toBe("problem");
  cleanup();
  setup({ ...DRAFT, sender: { name: "", email: "" } });
  expect((screen.getByRole("button", { name: "Approve" }) as HTMLButtonElement).disabled).toBe(true);
});

it("can cancel an email while Media still holds the queued send", async () => {
  const { onDecided } = setup({ ...DRAFT, linked: true, state: "scheduled", delivery: "queued" });
  fireEvent.click(screen.getByRole("button", { name: "Cancel email" }));
  await waitFor(() => expect(onDecided).toHaveBeenCalledWith("skipped"));
  expect(screen.queryByRole("button", { name: "Cancel email" })).toBeNull();
  expect((screen.getByLabelText("Subject") as HTMLInputElement).readOnly).toBe(true);
});

it.each([["Subject", "subject"], ["Preview text", "previewText"]])("Enter in %s saves it", async (label, key) => {
  const { client } = setup();
  const field = screen.getByLabelText(label);
  field.focus();
  fireEvent.change(field, { target: { value: "Roast day" } });
  fireEvent.keyDown(field, { key: "Enter" });
  await waitFor(() => expect(client.decideMediaEmail).toHaveBeenCalledWith("email-1", 1, expect.objectContaining({ action: "edit", [key]: "Roast day" })));
});

it("puts back what the engine holds when it refuses a change, and approves nothing the person no longer sees", async () => {
  const { client, onDecided } = setup(DRAFT, async () => { throw new DaemonError("conflict", "A claim could not be verified against quotable sources.", 409); });
  const subject = screen.getByLabelText("Subject") as HTMLInputElement;
  fireEvent.change(subject, { target: { value: "Something we made up" } });
  fireEvent.blur(subject);
  fireEvent.click(screen.getByRole("button", { name: "Approve" }));     // the click that follows the edit at once
  await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("could not be verified"));
  expect(client.decideMediaEmail).toHaveBeenCalledWith("email-1", 1, expect.objectContaining({ action: "edit", subject: "Something we made up" }));
  expect(subject.value).toBe("What shipped");
  await act(async () => {});
  expect(client.decideMediaEmail).toHaveBeenCalledTimes(1);
  expect(onDecided).not.toHaveBeenCalled();
});

it("keeps the edited email when saving cannot reach the engine", async () => {
  let offline = true;
  const { onDecided } = setup(DRAFT, async (_id, revision, decision) => {
    if (offline) throw new DaemonError("unreachable", "Offline", 0);
    return { ...DRAFT, subject: "My revised newsletter", revision: revision + 1,
      state: decision.action === "approve" ? "scheduled" : "awaiting_approval" };
  });
  const subject = screen.getByLabelText("Subject") as HTMLInputElement;
  fireEvent.change(subject, { target: { value: "My revised newsletter" } });
  fireEvent.blur(subject);
  await screen.findByRole("alert");
  expect(subject.value).toBe("My revised newsletter");
  const approve = screen.getByRole("button", { name: "Approve" }) as HTMLButtonElement;
  expect(approve.disabled).toBe(true);
  expect(onDecided).not.toHaveBeenCalled();
  offline = false;
  await act(async () => fireEvent.blur(subject));
  expect(approve.disabled).toBe(false);
  await act(async () => fireEvent.click(approve));
  expect(onDecided).toHaveBeenCalledWith("approved");
});

it("keeps the step open and shows the reason when the engine answers a refusal as an ordinary answer", async () => {
  const note = "Mailchimp says this email is not ready: Add a subject line.";
  const { onDecided } = setup(DRAFT, async (_id, revision) => ({ ...DRAFT, revision, note }));
  fireEvent.click(screen.getByRole("button", { name: "Approve" }));
  await waitFor(() => expect(screen.getByRole("status").textContent).toContain(note));
  expect(screen.getByRole("status").getAttribute("data-state")).toBe("problem");
  expect(onDecided).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Approve" })).toBeTruthy();       // it can be approved again
});

it("takes a second click on Approve as the same decision, so a refusal is seen before anything is asked again", async () => {
  const note = "Mailchimp says this email is not ready: Add a subject line.";
  const asked: ((d: EmailDraft) => void)[] = [];
  const { client, onDecided } = setup(DRAFT, () => new Promise<EmailDraft>((answer) => { asked.push(answer); }));
  const approve = screen.getByRole("button", { name: "Approve" });
  fireEvent.click(approve);
  fireEvent.click(approve);
  await waitFor(() => expect(asked.length).toBe(1));
  await act(async () => asked[0]({ ...DRAFT, revision: 1, note }));           // refused, in an ordinary answer
  await waitFor(() => expect(screen.getByRole("status").textContent).toContain(note));
  await act(async () => {});
  expect(client.decideMediaEmail).toHaveBeenCalledTimes(1);
  expect(onDecided).not.toHaveBeenCalled();
});

it("sends one decision at a time, each for the revision the one before it left", async () => {
  const asked: { revision: number; decision: { action: string }; answer(d: EmailDraft): void }[] = [];
  const { onDecided } = setup(DRAFT, (_id, revision, decision) => new Promise<EmailDraft>((answer) => { asked.push({ revision, decision, answer }); }));
  // an edit is on its way when Approve is clicked: the blur that saves the words and the click are one gesture
  const subject = screen.getByLabelText("Subject") as HTMLInputElement;
  fireEvent.change(subject, { target: { value: "Edited" } });
  fireEvent.blur(subject);
  fireEvent.click(screen.getByRole("button", { name: "Approve" }));
  await waitFor(() => expect(asked.length).toBe(1));
  await act(async () => {});
  expect(asked.length).toBe(1);                                   // the approval waits for the edit
  await act(async () => asked[0].answer({ ...DRAFT, revision: 2, subject: "Edited" }));
  await waitFor(() => expect(asked.length).toBe(2));
  expect([asked[1].decision.action, asked[1].revision]).toEqual(["approve", 2]);
  await act(async () => asked[1].answer({ ...DRAFT, revision: 3, subject: "Edited", state: "scheduled" }));
  await waitFor(() => expect(onDecided).toHaveBeenCalledWith("approved"));
  expect(subject.value).toBe("Edited");
});

it.each([false, true])("finishes a queued email approval only if the Encore session survives (disconnect fails: %s)", async (disconnectFails) => {
  const daemon = new FakeDaemon();
  daemon.mediaOn = true;
  daemon.mediaReviewData.emails = [structuredClone(DRAFT)];
  const path = "/v1/media/email/drafts/email-1/decision";
  const { firstWrite, writes, disconnectAroundReply } = holdMediaWrite(daemon, path, disconnectFails);
  const client = daemon.client();
  const onDecided = vi.fn();
  render(<EmailEditor client={client} draft={DRAFT} backLabel="Calendar" onBack={() => {}} onDecided={onDecided} />);

  const subject = screen.getByLabelText("Subject");
  fireEvent.change(subject, { target: { value: "Edited" } });
  fireEvent.blur(subject);
  fireEvent.click(screen.getByRole("button", { name: "Approve" }));
  await firstWrite;
  await disconnectAroundReply(client);

  expect(writes).toEqual(disconnectFails ? [path, path] : [path]);
  expect(onDecided).toHaveBeenCalledTimes(disconnectFails ? 1 : 0);
});

it("keeps words typed while a decision was on its way", async () => {
  const asked: ((d: EmailDraft) => void)[] = [];
  setup(DRAFT, () => new Promise<EmailDraft>((answer) => { asked.push(answer); }));
  fireEvent.click(screen.getByRole("button", { name: "Change" }));
  fireEvent.change(screen.getByLabelText("Send date"), { target: { value: "2026-12-20" } });
  fireEvent.click(screen.getByRole("button", { name: "Send time" }));
  const time = within(screen.getByRole("dialog", { name: "Send time" })).getByRole("textbox");
  fireEvent.change(time, { target: { value: "905" } });
  fireEvent.keyDown(time, { key: "Enter" });
  await waitFor(() => expect(asked.length).toBe(1));
  fireEvent.change(screen.getByLabelText("Subject"), { target: { value: "Typed meanwhile" } });
  await act(async () => asked[0]({ ...DRAFT, revision: 2, at: new Date("2026-12-20T09:05").toISOString() }));
  expect((screen.getByLabelText("Subject") as HTMLInputElement).value).toBe("Typed meanwhile");
});

it("is a step of the morning review until it is decided", () => {
  const data = { stories: [], replies: [], emails: [DRAFT], held: [], total: 0 } as unknown as ReviewData;
  const steps = reviewSteps(data);
  const at = steps.findIndex((s) => s.kind === "email");
  expect(at).toBeGreaterThanOrEqual(0);
  // before it is decided the review starts on it; after, the review moves past it
  expect(startStep(steps, data, INITIAL_REVIEW)).toBe(at);
  const after = reviewReducer(INITIAL_REVIEW, { type: "email", id: DRAFT.id, status: "approved" });
  expect(startStep(steps, data, after)).not.toBe(at);
});

it("offers no time for a tool that cannot schedule, and is read-only once decided", () => {
  setup({ ...DRAFT, canSchedule: false, state: "scheduled", delivery: "previewed", note: "Preview only. Nothing was sent." });
  expect(screen.queryByRole("button", { name: "Change" })).toBeNull();
  expect((screen.getByLabelText("Subject") as HTMLInputElement).readOnly).toBe(true);
  expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
});
