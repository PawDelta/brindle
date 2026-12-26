import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { InboxRelatedDTO } from "../../api/schema";
import { FakeDaemon } from "../../test/fakeDaemon";
import { question, REPO, root } from "../../test/fixtures";
import { connectDaemon, inTestContext } from "../../test/harness";
import { IndexedDocument } from "../Knowledge/IndexedDocument";
import { InboxScreen } from "./InboxScreen";

afterEach(() => {
  cleanup();
  localStorage.clear();
});

const snippet = "People choose which teams they join.";
const result: InboxRelatedDTO = {
  kind: "document", title: "Privacy notes", snippet, target: { kind: "document", id: 12, repo: REPO, section: "Teams > Consent" },
};
const guarded: InboxRelatedDTO[] = [
  { kind: "plan", title: "Joining a team", snippet: "Owners invite people.", target: { kind: "shared_plan", id: "ad_7", repo: REPO } },
  { kind: "session", title: "Team sign-up", snippet: "The invite link works.", target: { kind: "session", id: root.id, repo: REPO } },
];
const asked = { ...question, detail: "How do people join a team?", request_id: "1" };

function mount(related?: InboxRelatedDTO[]) {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], workspaces: [root],
    inbox: [{ ...asked, related }] });
  const { client, store, sync } = connectDaemon(daemon, daemon.client());
  store.dispatch({ type: "account", account: { signed_in: true, subject: "reader" } });
  store.dispatch({ type: "chat_state", state: { on: false } });
  const onNavigate = vi.fn();
  render(inTestContext(<InboxScreen client={client} refresh={sync.refresh} onNavigate={onNavigate} />,
    { client, store }, { daemon: true, sessions: true }));
  return { daemon, client, store, sync, onNavigate };
}

it("shows related results on the question and opens the document section", async () => {
  const { onNavigate } = mount([result]);
  const answer = await screen.findByTestId("answer-box");
  const body = within(answer.closest('[data-testid="row-body"]') as HTMLElement);
  expect(body.getByText(snippet)).toBeTruthy();
  fireEvent.click(body.getByRole("button", { name: /Privacy notes/ }));

  expect(onNavigate).toHaveBeenCalledWith({ screen: "knowledge", view: "docs", doc: 12, repo: REPO, section: "Teams > Consent" });
});

it("keeps related results through an incomplete refresh and preserves the focused answer", async () => {
  const { daemon, client, store, sync } = mount();
  const answer = await screen.findByTestId<HTMLTextAreaElement>("answer-box");
  expect(screen.queryByRole("heading", { name: "Related" })).toBeNull();
  answer.focus();
  fireEvent.change(answer, { target: { value: "The unfinished answer" } });
  answer.setSelectionRange(4, 13, "backward");

  daemon.data.inbox = [{ ...asked, related: [result, ...guarded] }];
  await act(async () => { await sync.refresh(); });
  expect(await screen.findByText(snippet)).toBeTruthy();
  for (const { snippet: text } of guarded) expect(screen.getByText(text)).toBeTruthy();

  // Access to a plan or session may be gone, and an incomplete refresh can't say.
  daemon.data.inbox = [asked];
  await act(async () => { await sync.refresh(); });
  expect(screen.getByText(snippet)).toBeTruthy();
  for (const { snippet: text } of guarded) expect(screen.queryByText(text)).toBeNull();
  expect(answer.value).toBe("The unfinished answer");

  daemon.data.inbox = [{ ...asked, related: [] }];
  await act(async () => { await sync.refresh(); });
  expect(screen.queryByText(snippet)).toBeNull();
  expect(screen.getByTestId("answer-box")).toBe(answer);
  expect(document.activeElement).toBe(answer);
  expect(answer.value).toBe("The unfinished answer");
  expect([answer.selectionStart, answer.selectionEnd, answer.selectionDirection]).toEqual([4, 13, "backward"]);

  daemon.data.inbox = [{ ...asked, related: [result] }];
  await act(async () => { await sync.refresh(); });
  expect(screen.getByText(snippet)).toBeTruthy();

  let finish!: () => void;
  vi.spyOn(client, "inbox").mockImplementationOnce(() => new Promise((resolve) => {
    finish = () => resolve([{ ...asked, related: [result] }]);
  }));
  const refresh = sync.refresh();
  act(() => store.dispatch({ type: "account", account: { signed_in: false } }));
  expect(screen.queryByText(snippet)).toBeNull();
  await act(async () => {
    finish();
    await refresh;
  });
  expect(screen.getByTestId("answer-box")).toBeTruthy();
  expect(screen.queryByText(snippet)).toBeNull();
});

it("opens the indexed document at the matching heading path", async () => {
  const client = new FakeDaemon().client();
  vi.spyOn(client, "kbDoc").mockResolvedValue({
    id: 12, url: null, title: "Privacy notes", text: "# Accounts\n## Consent\n\nAccount terms.\n\n# Teams\n## Consent\n\n" + snippet,
  });
  const scrolled: HTMLElement[] = [];
  const original = HTMLElement.prototype.scrollIntoView;
  HTMLElement.prototype.scrollIntoView = function () { scrolled.push(this); };
  try {
    render(<IndexedDocument client={client} repo={REPO} id={12} section="Teams > Consent" onBack={() => {}} />);
    const passage = await screen.findByText(snippet);
    expect(scrolled).toEqual([passage.previousElementSibling]);
  } finally {
    HTMLElement.prototype.scrollIntoView = original;
  }
});
