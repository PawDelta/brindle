import { connectDaemon, renderApp } from "../../test/harness";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../../App";
import { ONBOARDED_KEY } from "../../api/providers";
import type { Route } from "../../routes";
import { FakeDaemon } from "../../test/fakeDaemon";
import { REPO, root } from "../../test/fixtures";
import { MEDIA_KEY } from "../enabled";
import { PAUSES, SETUP } from "./fixtures";
import { SetupView, type SetupResult } from "./SetupView";

vi.mock("../../components/PtyTerminal", () => import("../../test/panes"));

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem(ONBOARDED_KEY, "1");
  localStorage.setItem(MEDIA_KEY, "1");
});
afterEach(cleanup);

/* Media open on `route`, against a fake engine: what the screens show is what the engine holds. */
function open(daemon: FakeDaemon, initialRoute: Route = { screen: "media" }) {
  daemon.mediaOn = true;
  const { client, store, sync } = connectDaemon(daemon);
  renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={initialRoute} />);
}

const newDaemon = () => new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [], workspaces: [root] });
const title = () => document.querySelector("[data-media] h1")?.textContent ?? "";
function connect(network: string, handle: string) {
  fireEvent.change(screen.getByLabelText(`${network} handle or page name`), { target: { value: handle } });
  fireEvent.click(screen.getByRole("button", { name: `Connect ${network}` }));
}
const paused = () => document.querySelectorAll("[data-media] [data-state=\"paused\"]").length;

it("saves the whole of Set up in the engine before it lands on Today, and reopening Media finds it saved", async () => {
  const daemon = newDaemon();
  daemon.mediaNoAccounts = true;
  open(daemon);

  await screen.findByRole("heading", { level: 1, name: "Set up" });
  const start = screen.getByRole("button", { name: /Start drafting/ }) as HTMLButtonElement;
  // nothing to draft for until an account is connected
  expect(start.disabled).toBe(true);
  // the person's own handle and address: none of the demo's are offered, and there is no post to preview yet
  expect(screen.getByRole("complementary", { name: "Preview" }).querySelector("[data-empty]")).toBeTruthy();
  connect("Bluesky", "@acme.bsky.social");
  fireEvent.change(screen.getByLabelText("Feed or website address"), { target: { value: "acme.example/feed.xml" } });
  fireEvent.click(within(screen.getByRole("region", { name: "Sources" })).getByRole("button", { name: "Add" }));

  // the engine refuses: Set up stays, and nothing is marked done
  daemon.mediaFailWrites = true;
  fireEvent.click(start);
  expect((await screen.findByRole("alert")).getAttribute("data-state")).toBe("error");
  expect(title()).toBe("Set up");
  expect(daemon.mediaSetup.done).toBe(false);

  daemon.mediaFailWrites = false;
  fireEvent.click(start);
  await waitFor(() => expect(title()).toMatch(/^Today/));
  expect(daemon.mediaSetup).toMatchObject({
    done: true, voice: "Plain", approve: true,
    accounts: [{ id: "bluesky-acme-bsky-social", platform: "bluesky", handle: "@acme.bsky.social" }],
    // only the address is sent: the engine says what it is from what it answers with
    sources: [{ kind: "site", name: "acme.example/feed.xml" }],
    samples: [],
  });

  // "reopen Media": a fresh app against the same engine is not asked to set up again, and Accounts lists what was saved
  cleanup();
  open(daemon);
  fireEvent.click(await screen.findByRole("button", { name: "Accounts" }));
  const list = await screen.findByRole("region", { name: "Bluesky" });
  expect(within(list).getAllByText("@acme.bsky.social").length).toBeGreaterThan(0);
  expect(screen.queryByRole("button", { name: "Set up" })).toBeNull();

  // Add account, on a network that already has one: a second handle is saved beside the first
  fireEvent.click(screen.getByRole("button", { name: "Add account" }));
  fireEvent.click(await screen.findByRole("button", { name: "Add another Bluesky account" }));
  connect("Bluesky", "@acme-beans.bsky.social");
  fireEvent.click(screen.getByRole("button", { name: /Start drafting/ }));
  await waitFor(() => expect(daemon.mediaSetup.accounts.map((a) => a.handle)).toEqual(["@acme.bsky.social", "@acme-beans.bsky.social"]));
});

it("lets the person write their own first post and change a sample, and hands back what they typed", async () => {
  const onFinish = vi.fn<(result: SetupResult) => Promise<void>>(async () => {});
  render(<SetupView data={SETUP} onFinish={onFinish} onLater={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "Connect X" }));

  // the link card keeps its own words over its photo
  const card = SETUP.preview!.card;
  const shown = within(screen.getByRole("complementary", { name: "Preview" })).getByRole("img", { name: card.photo!.alt }).closest("[data-card]")!;
  expect(shown.textContent).toContain(card.big);
  for (const line of card.lines) expect(shown.textContent).toContain(line);

  // a sample is changed in place
  fireEvent.click(screen.getByRole("button", { name: /^Edit Our roaster runs/ }));
  fireEvent.change(screen.getByLabelText("Edit this post"), { target: { value: "We roast every Monday." } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  // and Escape leaves an edit without keeping it
  fireEvent.click(screen.getByRole("button", { name: /^Edit We roast every Monday/ }));
  fireEvent.change(screen.getByLabelText("Edit this post"), { target: { value: "Half a thought" } });
  fireEvent.keyDown(screen.getByLabelText("Edit this post"), { key: "Escape" });
  expect(screen.queryByLabelText("Edit this post")).toBeNull();

  // Write your own starts from the voice shown, and the preview follows the typing
  fireEvent.click(screen.getByRole("radio", { name: "Write your own" }));
  const box = screen.getByLabelText("Write the first post") as HTMLTextAreaElement;
  expect(box.value).toContain("Winter Blend is back");
  // cleared, there is nothing to apply: Start drafting waits for words
  fireEvent.change(box, { target: { value: "  " } });
  expect((screen.getByRole("button", { name: /Start drafting/ }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.change(box, { target: { value: "2.14 is out. Per-host metrics, finally." } });
  expect((screen.getByRole("button", { name: /Start drafting/ }) as HTMLButtonElement).disabled).toBe(false);
  expect(screen.getByRole("complementary", { name: "Preview" }).textContent).toContain("39 / 280");

  fireEvent.click(screen.getByRole("button", { name: /Start drafting/ }));
  await waitFor(() => expect(onFinish).toHaveBeenCalled());
  const result = onFinish.mock.calls[0][0];
  expect(result.voice).toBe("Plain");
  expect(result.samples.slice(0, 2).map((s) => s.text)).toEqual(["2.14 is out. Per-host metrics, finally.", "We roast every Monday."]);
});

it("keeps a banned phrase being typed when Enter is pressed in the emoji picker's search, which sits inside its form", async () => {
  const daemon = newDaemon();
  daemon.mediaNoAccounts = true;
  open(daemon);
  await screen.findByRole("heading", { level: 1, name: "Set up" });
  fireEvent.click(screen.getByRole("button", { name: "Advanced" }));
  const phrase = screen.getByLabelText("Add a phrase") as HTMLInputElement;
  fireEvent.change(phrase, { target: { value: "game" } });
  fireEvent.click(screen.getByRole("button", { name: "Add an emoji to the phrase" }));

  // the Enter is cancelled before the form behind the picker can take it as its own
  expect(fireEvent.keyDown(screen.getByLabelText("Search emoji"), { key: "Enter" })).toBe(false);
  expect(phrase.value).toBe("game");
  expect(screen.queryByRole("button", { name: "Remove game" })).toBeNull();
});

it("resumes a paused account in the engine, and leaves it paused when the engine can't save", async () => {
  const daemon = newDaemon();
  daemon.mediaPauses = { a6: PAUSES.a6 };       // the demo pause, seeded here only
  open(daemon, { screen: "media", view: "accounts", item: "a6" });

  await waitFor(() => expect(paused()).toBeGreaterThan(0));
  fireEvent.click(screen.getByRole("button", { name: "Resume" }));
  await waitFor(() => expect(title()).toMatch(/paused/));

  // choosing another account from the list opens that account's page (not a blank one), and back again
  const accountList = () => screen.getByRole("complementary", { name: "Accounts" });
  fireEvent.click(within(accountList()).getByRole("button", { name: /^X@fernhillcoffeeSending/ }));
  await waitFor(() => expect(title()).toBe("X is sending"));
  fireEvent.click(within(accountList()).getByRole("button", { name: /^LinkedInFernhill CoffeePaused/ }));
  await waitFor(() => expect(title()).toMatch(/LinkedIn is paused/));

  daemon.mediaFailWrites = true;
  fireEvent.click(screen.getByRole("button", { name: "Reconnect LinkedIn" }));
  expect((await screen.findByRole("alert")).getAttribute("data-state")).toBe("error");
  expect(title()).toMatch(/paused/);
  expect(daemon.mediaPauses.a6).toBeTruthy();

  daemon.mediaFailWrites = false;
  fireEvent.click(screen.getByRole("button", { name: "Reconnect LinkedIn" }));
  await waitFor(() => expect(title()).toBe("Accounts"));
  // the pause is gone from the engine, the choices went with it, and Accounts lists the account as connected
  expect(daemon.mediaPauses).toEqual({});
  expect(daemon.mediaPauseWrites.at(-1)).toMatchObject({ id: "a6", paused: false, mode: "one", askAgain: true });
  expect(paused()).toBe(0);

  // pausing it again from the same pane is written to the engine before it shows
  fireEvent.click(screen.getByRole("button", { name: "Pause" }));
  fireEvent.click(await screen.findByRole("button", { name: "Pause LinkedIn" }));
  await waitFor(() => expect(title()).toMatch(/paused/));
  expect(daemon.mediaPauses.a6).toBeTruthy();
});

it("keeps the alert when Pause all stops part-way, and shows what was saved", async () => {
  const daemon = newDaemon();
  daemon.mediaFailPauseAfter = 1;       // Pause all pauses a1 (the account on this page) first, then the second write fails
  open(daemon, { screen: "media", view: "pause", item: "a1" });

  const status = async () => (await screen.findByRole("region", { name: "Fernhill Coffee status" })).getAttribute("data-state");
  expect(await status()).toBe("sending");
  fireEvent.click(screen.getByRole("button", { name: "Pause all" }));
  expect((await screen.findByRole("alert")).getAttribute("data-state")).toBe("error");
  expect(Object.keys(daemon.mediaPauses)).toEqual(["a1"]);
  // this page's account was saved as paused, so the page is rebuilt as paused, and the alert is still on it
  await waitFor(async () => expect(await status()).toBe("paused"));
  expect(screen.getByRole("alert").getAttribute("data-state")).toBe("error");
});

it("keeps Team in the engine: coverage is saved per person, a person who can't approve is refused, an invite is pending", async () => {
  const daemon = newDaemon();
  open(daemon, { screen: "media", view: "team" });
  const job = async (name: string) => (await screen.findByText(name)).closest("li")!;

  expect((await job("Posts from private sources")).getAttribute("data-covered")).toBe("no");
  fireEvent.click(screen.getByRole("button", { name: "Save coverage" }));      // the suggested choice: Noor approves
  await waitFor(() => expect(daemon.mediaTeam.coverage).toMatchObject({ choice: "approver", personId: "p2" }));
  // the launch shows who has it, and Saved belongs to that choice; the whole private-posts job is not covered by it
  await waitFor(() => expect(document.querySelector('[data-state="assigned"]')?.textContent).toContain("Noor Haddad"));
  expect(document.querySelector('[data-state="saved"]')).toBeTruthy();
  expect((await job("Posts from private sources")).getAttribute("data-covered")).toBe("no");
  fireEvent.click(screen.getByRole("radio", { name: /approves from the phone/ }));
  expect(document.querySelector('[data-state="saved"]')).toBeNull();
  fireEvent.click(screen.getByRole("radio", { name: /Let Noor approve/ }));
  expect(document.querySelector('[data-state="saved"]')).toBeTruthy();

  // an invite is recorded as pending, and no one pending can cover a launch
  fireEvent.click(screen.getByRole("button", { name: "Invite" }));
  // Escape puts the form away, and nothing is invited
  fireEvent.change(screen.getByLabelText("Email to invite"), { target: { value: "kit@coldframe.dev" } });
  fireEvent.keyDown(screen.getByLabelText("Email to invite"), { key: "Escape" });
  expect(screen.queryByLabelText("Email to invite")).toBeNull();
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "Invite" }));
  // so does a click outside it
  fireEvent.click(screen.getByRole("button", { name: "Invite" }));
  fireEvent.click(document.body);
  expect(screen.queryByLabelText("Email to invite")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Invite" }));
  fireEvent.change(screen.getByLabelText("Email to invite"), { target: { value: "sam@coldframe.dev" } });
  fireEvent.click(screen.getByRole("button", { name: "Add" }));
  expect(await screen.findByText("Invite pending")).toBeTruthy();
  expect(daemon.mediaTeam.people.at(-1)).toMatchObject({ name: "sam@coldframe.dev", pending: true });

  // the engine checks the person on save: Noor steps down, and covering with her is refused
  fireEvent.change(screen.getByLabelText("Role for Noor Haddad"), { target: { value: "Viewer" } });
  await waitFor(() => expect(daemon.mediaTeam.people.find((p) => p.id === "p2")!.role).toBe("Viewer"));
  daemon.mediaTeam.coverage = null;
  fireEvent.click(screen.getByRole("radio", { name: /Let Noor approve/ }));
  fireEvent.click(screen.getByRole("button", { name: "Save coverage" }));
  expect((await screen.findByRole("alert")).getAttribute("data-state")).toBe("error");
  expect(daemon.mediaTeam.coverage).toBeNull();
});
