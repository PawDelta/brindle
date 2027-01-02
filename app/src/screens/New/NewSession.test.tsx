import { connectDaemon, inTestContext } from "../../test/harness";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { SessionDTO } from "../../api/schema";
import { FakeDaemon, freshProviders, TOKEN } from "../../test/fakeDaemon";
import { REPO, root, worker } from "../../test/fixtures";
import { NewSession } from ".";
import { WarnContext } from "../../stay";
import { createNewDraft, NewDraftContext } from "./draft";

afterEach(cleanup);

const OTHER = "/home/u/other";
const live: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: 0, goal: "Ship ls --json" };

function setup(daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }, { repo_root: OTHER, name: "other" }], sessions: [live], workspaces: [root, worker] }), client = daemon.client()) {
  const { store, sync } = connectDaemon(daemon, client);
  const onOpen = vi.fn();
  const onSignIn = vi.fn();
  const warn = vi.fn();
  render(
    inTestContext(<WarnContext.Provider value={warn}><NewSession client={client} onOpen={onOpen} onSignIn={onSignIn} /></WarnContext.Provider>, { client, store }, { daemon: true, sessions: true }),
  );
  return { daemon, store, onOpen, onSignIn, warn, stop: () => sync.stop() };
}

const posts = (daemon: FakeDaemon) => daemon.requests.filter((r) => r.method === "POST" && !r.path.startsWith("/active-ping/"));

// Start stays disabled until the repo's usable CLIs are known; a click before then does nothing.
const startButton = () => screen.findByRole("button", { name: "Send" }).then((b) => waitFor(() => expect(b).toHaveProperty("disabled", false)).then(() => b));

describe("NewSession", () => {
  it("keeps start attempts increasing when a sent draft is emptied", () => {
    const draft = createNewDraft();
    draft.set({ attempt: 3, prompt: "Done" });
    draft.sent(REPO);
    expect(draft.get()).toMatchObject({ attempt: 3, prompt: "", start: null, outcome: null });
  });

  it("starts with the files dropped on the window and picked with Attach, without one taken off", async () => {
    const { daemon, onOpen } = setup();
    const prompt = await screen.findByLabelText("What should brindle work on?");
    const file = (name: string, type = "") => new File(["hi"], name, { type });
    const files = [file("spec.pdf", "application/pdf"), file("shot.png", "image/png")];
    fireEvent.drop(screen.getByRole("heading", { name: "Start a session" }), { dataTransfer: { types: ["Files"], files, items: [] } });
    expect(await screen.findAllByTestId("attachment-chip")).toHaveLength(2);
    fireEvent.change(screen.getByTestId("new-session-files"), { target: { files: [file("notes.md")] } });
    // Still being read: nothing starts without it.
    expect(screen.getByRole("button", { name: "Send" })).toHaveProperty("disabled", true);
    fireEvent.keyDown(prompt, { key: "Enter", metaKey: true });
    await waitFor(() => expect(screen.getAllByTestId("attachment-chip")).toHaveLength(3));
    fireEvent.click(screen.getByRole("button", { name: "Remove shot.png" }));
    fireEvent.change(prompt, { target: { value: "Build the spec" } });
    fireEvent.click(await startButton());
    await waitFor(() => expect(onOpen).toHaveBeenCalled());
    const sent = posts(daemon).find((r) => r.path === "/sessions")!.body as { attachments: unknown };
    expect(sent.attachments).toEqual([{ name: "spec.pdf", data_base64: btoa("hi") }, { name: "notes.md", data_base64: btoa("hi") }]);
  });

  it("a start held for a git identity goes on with the prompt and files as they are by then", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], workspaces: [root], sessions: [] });
    daemon.gitIdentityMissing.add(REPO);
    const { onOpen } = setup(daemon);
    const prompt = await screen.findByLabelText("What should brindle work on?");
    fireEvent.change(prompt, { target: { value: "Fix login" } });
    fireEvent.change(screen.getByTestId("new-session-files"), { target: { files: [new File(["a"], "keep.md"), new File(["b"], "drop.md")] } });
    const remove = await screen.findByRole("button", { name: "Remove drop.md" });
    fireEvent.click(await startButton());
    const form = await screen.findByRole("region", { name: "Git identity" });
    fireEvent.change(within(form).getByLabelText("Name"), { target: { value: "A Person" } });
    fireEvent.change(within(form).getByLabelText("Email"), { target: { value: "person@example.com" } });
    fireEvent.change(prompt, { target: { value: "Fix login and logout" } });
    fireEvent.click(within(form).getByRole("button", { name: "Save and start" }));
    // While the identity is being saved: one taken off, one added, and one too big to take.
    fireEvent.click(remove);
    const big = new File(["c"], "big.mov");
    Object.defineProperty(big, "size", { value: 11 * 1024 * 1024 });
    fireEvent.change(screen.getByTestId("new-session-files"), { target: { files: [new File(["d"], "late.md"), big] } });
    await waitFor(() => expect(onOpen).toHaveBeenCalled());
    const sent = posts(daemon).filter((r) => r.path === "/sessions").at(-1)!.body as { prompt: string; attachments: { name: string }[] };
    expect(sent.prompt).toBe("Fix login and logout");
    expect(sent.attachments.map((a) => a.name)).toEqual(["keep.md", "late.md"]);
  });

  // The fallback project is shown every time: the pick names one the list doesn't have, yet or any more.
  it.each(["a project is added", "the picked project is gone", "the picked project is gone and added again"])("a start held for a git identity, when %s, goes on only if the pick is the same", async (which) => {
    const added = which.includes("added");
    const again = which.endsWith("again");
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], workspaces: [root], sessions: [] });
    daemon.gitIdentityMissing.add(REPO);
    const fetch = daemon.fetch;
    let save!: () => void;
    const saving = new Promise<void>((resolve) => (save = resolve));
    daemon.fetch = async (input, init) => {
      const path = new URL(String(input)).pathname;
      if (path.endsWith("/repos/git-identity")) await saving;
      // The list is not read again once a project is added, so it never has it.
      else if (daemon.opened.length && (init?.method ?? "GET") === "GET" && path.endsWith("/repos")) return new Promise<Response>(() => {});
      return fetch(input, init);
    };
    const { client, store } = connectDaemon(daemon);
    const draft = createNewDraft();
    if (!added || again) draft.set({ picked: again ? "/home/u/site" : "/home/u/gone" });
    render(inTestContext(
      <NewDraftContext.Provider value={draft}><NewSession client={client} onOpen={vi.fn()} initialRepo={again ? REPO : undefined} pickFolder={() => Promise.resolve("/home/u/site")} /></NewDraftContext.Provider>,
      { client, store }, { daemon: true, sessions: true }));
    const prompt = await screen.findByLabelText("What should brindle work on?");
    // Typing writes the pick down afresh: not done where the old one is to stay.
    const type = (value: string) => again || fireEvent.change(prompt, { target: { value } });
    type("Fix login");
    fireEvent.click(await startButton());
    const form = await screen.findByRole("region", { name: "Git identity" });
    fireEvent.change(within(form).getByLabelText("Name"), { target: { value: "A Person" } });
    fireEvent.change(within(form).getByLabelText("Email"), { target: { value: "person@example.com" } });
    fireEvent.click(within(form).getByRole("button", { name: "Save and start" }));
    if (added) {
      fireEvent.click(screen.getByRole("button", { name: "Project: proj" }));
      fireEvent.click(screen.getByRole("menuitem", { name: "Open a folder…" }));
      await waitFor(() => expect(screen.queryByRole("region", { name: "Add a project" })).toBeNull());
    }
    type("Fix login and logout");
    await act(async () => save());
    await waitFor(() => expect(draft.get().start).toBeNull());
    expect(posts(daemon).filter((r) => r.path === "/sessions")).toHaveLength(added ? 1 : 2);   // the one refused for the identity, then the held one
  });

  it("a sign-in re-check that answers after a project was added doesn't enable the old project's Start", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], workspaces: [root], sessions: [], preflight: { claude: [{ id: "consent", kind: "consent", label: "Agree to Claude Code's terms", done: false }] } });
    const fetch = daemon.fetch;
    let answer!: () => void;
    const checking = new Promise<void>((resolve) => (answer = resolve));
    daemon.fetch = async (input, init) => {
      const path = new URL(String(input)).pathname;
      if (path.endsWith("/preflight/consent")) await checking;
      else if (daemon.opened.length && (init?.method ?? "GET") === "GET" && path.endsWith("/repos")) return new Promise<Response>(() => {});
      return fetch(input, init);
    };
    const { client, store } = connectDaemon(daemon);
    render(inTestContext(
      <NewDraftContext.Provider value={createNewDraft()}><NewSession client={client} onOpen={vi.fn()} pickFolder={() => Promise.resolve("/home/u/site")} /></NewDraftContext.Provider>,
      { client, store }, { daemon: true, sessions: true }));
    fireEvent.change(await screen.findByLabelText("What should brindle work on?"), { target: { value: "Fix login" } });
    fireEvent.click(await startButton());
    const card = await screen.findByTestId("preflight");
    fireEvent.click(within(card).getByRole("checkbox", { name: /Agree/ }));
    fireEvent.click(screen.getByRole("button", { name: "Project: proj" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Open a folder…" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: "Add a project" })).toBeNull());
    await act(async () => answer());
    await waitFor(() => expect(within(card).getByRole("checkbox", { name: /Agree/ })).toHaveProperty("disabled", false));   // the answer is in
    expect(within(card).getByRole("button", { name: "Start" })).toHaveProperty("disabled", true);
  });

  it("a sign-in card for one project does nothing to another's draft", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }, { repo_root: OTHER, name: "other" }], workspaces: [root], sessions: [], providers: freshProviders({ claude: { path: "/bin/claude", version: "1" }, codex: { path: "/bin/codex", version: "1" } }) });
    const fetch = daemon.fetch;
    const starts: { repo?: string; prompt?: string; provider?: string }[] = [];
    daemon.fetch = async (input, init) => {
      const path = new URL(String(input)).pathname;
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (path.endsWith("/sessions") && init?.method === "POST") {
        starts.push(body);
        if (body.repo === REPO) {
          return Response.json({ error: { code: "preflight", message: "Sign in" }, preflight: [{ id: "claude.signin", provider: "claude", kind: "signin", title: "Sign in", detail: "", action: { method: "POST", path: "/v1/providers/claude/login" } }] }, { status: 409 });
        }
        return Response.json({ error: { code: "busy", message: "No room to start yet." } }, { status: 503 });
      }
      return fetch(input, init);
    };
    setup(daemon);
    fireEvent.change(await screen.findByLabelText("What should brindle work on?"), { target: { value: "Project A work" } });
    await waitFor(() => expect(screen.getByRole("button", { name: /^Session runs on:/ })).toHaveProperty("disabled", false));
    fireEvent.click(screen.getByRole("button", { name: /^Session runs on:/ }));
    fireEvent.click(screen.getByRole("menuitemradio", { name: /^Claude Code/ }));
    fireEvent.click(await startButton());
    const card = await screen.findByTestId("preflight");
    expect(card).toBeTruthy();
    const oversized = new File(["x"], "too-big.bin");
    Object.defineProperty(oversized, "size", { value: 11 * 1024 * 1024 });
    fireEvent.change(screen.getByTestId("new-session-files"), { target: { files: [oversized] } });
    expect(screen.getByTestId("preflight")).toBeTruthy();
    expect(screen.getByRole("alert")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Project: proj" }));
    fireEvent.click(within(screen.getByRole("menu", { name: "Project" })).getByRole("menuitemradio", { name: /^other/ }));
    expect(screen.queryByTestId("preflight")).toBeNull();
    // What is said of a file here leaves the other project's card alone.
    fireEvent.change(screen.getByTestId("new-session-files"), { target: { files: [oversized] } });
    expect(screen.getByRole("alert")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Project: other" }));
    fireEvent.click(within(screen.getByRole("menu", { name: "Project" })).getByRole("menuitemradio", { name: /^proj/ }));
    expect(screen.getByTestId("preflight")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Project: proj" }));
    fireEvent.click(within(screen.getByRole("menu", { name: "Project" })).getByRole("menuitemradio", { name: /^other/ }));
    expect(screen.queryByTestId("preflight")).toBeNull();
    const prompt = screen.getByLabelText("What should brindle work on?");
    fireEvent.change(prompt, { target: { value: "Project B work" } });
    expect(prompt).toHaveProperty("value", "Project B work");
    await waitFor(() => expect(screen.getByRole("button", { name: /^Session runs on:/ })).toHaveProperty("disabled", false));
    fireEvent.click(screen.getByRole("button", { name: /^Session runs on:/ }));
    fireEvent.click(screen.getByRole("menuitemradio", { name: /^Codex/ }));
    fireEvent.click(await startButton());
    expect(await screen.findByRole("alert")).toBeTruthy();
    const sent = starts.at(-1)!;
    expect(sent).toMatchObject({ repo: OTHER, prompt: "Project B work", provider: "codex" });
    expect(screen.queryByTestId("preflight")).toBeNull();
    for (const name of ["too-big.bin", "also-too-big.bin"]) {
      const oversized = new File(["x"], name);
      Object.defineProperty(oversized, "size", { value: 11 * 1024 * 1024 });
      fireEvent.change(screen.getByTestId("new-session-files"), { target: { files: [oversized] } });
      expect(screen.getByRole("alert")).toBeTruthy();
    }
    fireEvent.change(screen.getByTestId("new-session-files"), { target: { files: [new File(["ok"], "notes.md")] } });
    await screen.findByRole("button", { name: "Remove notes.md" });
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("a start that goes through after another project was picked leaves an empty draft", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }, { repo_root: OTHER, name: "other" }], workspaces: [root], sessions: [] });
    daemon.holdLaunch = true;
    const { onOpen } = setup(daemon);
    const prompt = await screen.findByLabelText("What should brindle work on?");
    fireEvent.change(prompt, { target: { value: "Fix login" } });
    fireEvent.click(await startButton());
    await waitFor(() => expect(daemon.data.sessions).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Project: proj" }));
    fireEvent.click(within(screen.getByRole("menu", { name: "Project" })).getByRole("menuitemradio", { name: /^other/ }));
    daemon.finishLaunch();
    await startButton();
    expect(prompt).toHaveProperty("value", "");
    expect(onOpen).not.toHaveBeenCalled();
  });

  it.each(["was picked, then another's New session was opened", "was added, and the page left before the list had it"])("comes back to the project that %s", async (which) => {
    const added = which.startsWith("was added");
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }, { repo_root: OTHER, name: "other" }], workspaces: [root], sessions: [] });
    const fetch = daemon.fetch;
    let list!: () => void;
    const held = new Promise<void>((resolve) => (list = resolve));
    daemon.fetch = async (input, init) => {
      if (daemon.opened.length && (init?.method ?? "GET") === "GET" && new URL(String(input)).pathname.endsWith("/repos")) await held;
      return fetch(input, init);
    };
    const { client, store } = connectDaemon(daemon);
    const draft = createNewDraft();
    // Each visit is a composer of its own, as going elsewhere and back makes it.
    const visit = (n: number, initialRepo?: string) => inTestContext(
      <NewDraftContext.Provider value={draft}><NewSession key={n} client={client} onOpen={vi.fn()} initialRepo={initialRepo} pickFolder={() => Promise.resolve("/home/u/site")} /></NewDraftContext.Provider>,
      { client, store }, { daemon: true, sessions: true });
    const { rerender } = render(visit(1));
    fireEvent.click(await screen.findByRole("button", { name: "Project: proj" }));
    if (added) {
      fireEvent.click(screen.getByRole("menuitem", { name: "Open a folder…" }));
      await waitFor(() => expect(daemon.opened).toHaveLength(1));
      await waitFor(() => expect(screen.queryByRole("region", { name: "Add a project" })).toBeNull());
    } else {
      fireEvent.click(screen.getByRole("menuitemradio", { name: /^other/ }));
      rerender(visit(2, REPO));
    }
    expect(screen.getByRole("button", { name: "Project: proj" })).toBeTruthy();
    rerender(visit(3));
    list();
    expect(await screen.findByRole("button", { name: added ? "Project: site" : "Project: other" })).toBeTruthy();
  });

  it("the prompt and files cannot change once the start is sent", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], workspaces: [root], sessions: [] });
    daemon.gitIdentityMissing.add(REPO);   // the held request comes back asking, so the composer stays
    const fetch = daemon.fetch;
    let answer!: () => void;
    const held = new Promise<void>((resolve) => (answer = resolve));
    let asked = false;
    daemon.fetch = async (input, init) => {
      if (new URL(String(input)).pathname.endsWith("/sessions") && init?.method === "POST") {
        asked = true;
        await held;
      }
      return fetch(input, init);
    };
    const { warn } = setup(daemon);
    const prompt = await screen.findByLabelText("What should brindle work on?");
    const pick = (name: string) => fireEvent.change(screen.getByTestId("new-session-files"), { target: { files: [new File(["a"], name)] } });
    pick("keep.md");
    const remove = await screen.findByRole("button", { name: "Remove keep.md" });
    fireEvent.click(await startButton());
    await waitFor(() => expect(asked).toBe(true));
    fireEvent.change(prompt, { target: { value: "Typed too late" } });
    expect(prompt).toHaveProperty("value", "");
    pick("picked.md");
    fireEvent.drop(screen.getByRole("heading", { name: "Start a session" }), { dataTransfer: { types: ["Files"], files: [new File(["b"], "dropped.md")], items: [] } });
    fireEvent.paste(prompt, { clipboardData: { files: [new File(["c"], "pasted.md")], getData: () => "" } });
    fireEvent.click(remove);
    for (const name of ["picked.md", "dropped.md", "pasted.md"]) expect(warn).toHaveBeenCalledWith([{ text: expect.stringContaining(name), tone: "warn" }]);
    answer();
    await screen.findByRole("region", { name: "Git identity" });
    // Files are read in the order given: with this one shown, any taken during the wait would be too.
    pick("after.md");
    await screen.findByRole("button", { name: "Remove after.md" });
    expect(screen.getAllByTestId("attachment-chip").map((c) => c.textContent)).toEqual(["keep.md", "after.md"]);
  });

  it("asks for a git identity when the repo has none", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], workspaces: [root], sessions: [] });
    daemon.gitIdentityMissing.add(REPO);
    const fetch = daemon.fetch;
    let busy = true;
    daemon.fetch = async (input, init) => {
      if (new URL(String(input)).pathname.endsWith("/sessions") && init?.method === "POST" && !daemon.gitIdentityMissing.has(REPO) && busy) {
        busy = false;
        return Response.json({ error: { code: "busy", message: "No room to start yet." } }, { status: 503 });
      }
      return fetch(input, init);
    };
    const { onOpen } = setup(daemon);
    fireEvent.change(await screen.findByLabelText("What should brindle work on?"), { target: { value: "Fix login" } });
    fireEvent.click(await startButton());
    let form = await screen.findByRole("region", { name: "Git identity" });
    fireEvent.click(within(form).getByRole("button", { name: "Cancel" }));
    expect(onOpen).not.toHaveBeenCalled();
    expect(daemon.data.sessions).toHaveLength(0);
    expect(screen.queryByRole("status")).toBeNull();
    fireEvent.click(await startButton());
    form =await screen.findByRole("region", { name: "Git identity" });
    fireEvent.change(within(form).getByLabelText("Name"), { target: { value: "A Person" } });
    fireEvent.change(within(form).getByLabelText("Email"), { target: { value: "person@example.com" } });
    fireEvent.click(within(form).getByRole("button", { name: "Save and start" }));
    await screen.findByRole("alert");
    expect(screen.queryByRole("region", { name: "Git identity" })).toBeNull();
    fireEvent.click(await startButton());
    await waitFor(() => expect(onOpen).toHaveBeenCalledWith("new1", REPO));
    expect(daemon.gitIdentityMissing.has(REPO)).toBe(false);
  });

  it.each([["claude", false, false], ["antigravity", false, false], ["antigravity", true, false], ["claude", false, true], ["claude", false, "manual"]] as const)("unblocks %s sign-in using unresolved preflight items (API key: %s, cloud: %s)", async (provider, key, cloud) => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], workspaces: [root], sessions: [] });
    let signed = false;
    let agreed = !!cloud || provider !== "claude";
    let checked = !cloud;
    const context = cloud ? { repo: REPO, profile: "company-developer" } : undefined;
    const fetch = daemon.fetch;
    daemon.fetch = async (input, init) => {
      const path = new URL(String(input)).pathname;
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      const selected = body.repo === REPO && body.profile === "company-developer";
      if (cloud && path.endsWith("/login")) {
        if (!selected) return Response.json({ error: { code: "invalid", message: "Missing identity" } }, { status: 400 });
        signed = true;
      }
      if (cloud && path.endsWith("/preflight") && init?.method === "POST" && selected) checked = signed;
      if (path.endsWith("/consent") && JSON.parse(String(init?.body)).accept) {
        agreed = true;
        return Response.json({ recorded: true });
      }
      const items = (signed && checked) || (key && daemon.keysStored.includes("GEMINI_API_KEY"))
        ? agreed ? [] : [{ id: "claude.onboarding", provider, kind: "consent", title: "Security notes", detail: "", action: { method: "POST", path: "/v1/providers/claude/consent", body: { id: "claude.onboarding" } } }]
        : key ? [{ id: "key.GEMINI_API_KEY", provider, kind: "key", title: "Add your Gemini API key", detail: "", action: { name: "set_key", method: "PUT", path: "/v1/keys/GEMINI_API_KEY" } }]
        : [{ id: `${provider}.signin`, provider, kind: "signin", title: "Sign in", detail: "", action: { name: cloud === "manual" ? "check" : "login", method: "POST", path: `/v1/providers/${provider}/${cloud === "manual" ? "preflight" : "login"}`, body: context } }];
      if (path.endsWith("/preflight")) return Response.json(items);
      if (path.endsWith("/sessions") && init?.method === "POST" && items.length) return Response.json({ error: { code: "preflight", message: "Sign in" }, preflight: items }, { status: 409 });
      return fetch(input, init);
    };
    const { onOpen } = setup(daemon);
    fireEvent.change(await screen.findByLabelText("What should brindle work on?"), { target: { value: "Fix login" } });
    // Start stays disabled until the usable CLIs are known.
    await waitFor(() => expect(screen.getByRole("button", { name: "Send" })).toHaveProperty("disabled", false));
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    const card = await screen.findByTestId("preflight");
    expect(within(card).getByRole("button", { name: "Start" })).toHaveProperty("disabled", true);
    if (key) {
      fireEvent.change(within(card).getByLabelText(/ value$/), { target: { value: "fixture-key" } });
      fireEvent.click(within(card).getByRole("button", { name: "Save" }));
    } else if (cloud === "manual") {
      signed = true;
      fireEvent.click(within(card).getByRole("button", { name: "Check again" }));
    } else {
      vi.useFakeTimers();
      try {
        await act(async () => { fireEvent.click(within(card).getByRole("button", { name: /Sign in to/ })); });
        if (!cloud) signed = true;
        await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
        expect(within(card).getByRole("button", { name: "Start" })).toHaveProperty("disabled", !agreed);
      } finally {
        vi.useRealTimers();
      }
    }
    if (!agreed) fireEvent.click(within(card).getByRole("checkbox", { name: /Consent/ }));
    await waitFor(() => expect(within(card).getByRole("button", { name: "Start" })).toHaveProperty("disabled", false));
    fireEvent.click(within(card).getByRole("button", { name: "Start" }));
    await waitFor(() => expect(onOpen).toHaveBeenCalledWith("new1", REPO));
  });

  it.each([
    ["installs Claude Code, checks again", undefined],
    ["starts on Codex instead", "codex"],
    // Codex's own preflight answers before the earlier check of Claude does: Codex's card stays.
    ["checks again, starts on Codex before that check answers", "race"],
    // The start on Codex fails outright: Claude Code's card stays, and its checks still count.
    ["starts on Codex, which fails, then installs Claude Code", "fail"],
    // Another project is picked and its usable-CLI lookup fails: the earlier project's alternatives don't carry over.
    ["switches project, whose usable lookup fails, then starts on Codex once a later one answers", "switch"],
  ] as const)("gets past a CLI that isn't installed: %s", async (_, instead) => {
    // Claude Code neither installed nor signed in, Codex installed: the engine's own 409 for a start on Claude.
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }, { repo_root: OTHER, name: "other" }], workspaces: [root], sessions: [], providers: freshProviders({ codex: { path: "/opt/homebrew/bin/codex", version: "0.48.0" } }) });
    let installed = false;
    let answerCheck: (() => void) | null = null;
    let usableLookup: "ok" | "hold" | "fail" = "ok";
    let failLookup: (() => void) | null = null;
    const started: (string | undefined)[] = [];
    const startBodies: { repo?: string; prompt?: string; provider?: string }[] = [];
    const missing = [{ kind: "setup", id: "claude.install", provider: "claude", title: "Install Claude Code", detail: "Claude Code (`claude`) isn't on PATH.", action: null, link: null }];
    const codexSignIn = [{ kind: "signin", id: "codex.signin", provider: "codex", title: "Sign in to Codex", detail: "", action: { name: "check", method: "POST", path: "/v1/providers/codex/preflight" } }];
    const fetch = daemon.fetch;
    daemon.fetch = async (input, init) => {
      const path = new URL(String(input)).pathname;
      if (path.endsWith("/providers/usable") && usableLookup !== "ok") {
        if (usableLookup === "hold") await new Promise<void>((r) => (failLookup = r));
        return Response.json({ error: { code: "internal", message: "down" } }, { status: 500 });
      }
      if (path.endsWith("/providers/claude/preflight")) {
        if (instead === "race") await new Promise<void>((r) => (answerCheck = r));
        return Response.json(installed ? [] : missing);
      }
      if (path.endsWith("/sessions") && init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as { repo?: string; prompt?: string; provider?: string };
        const provider = body.provider;
        started.push(provider);
        startBodies.push(body);
        if (!provider && !installed) return Response.json({ preflight: missing }, { status: 409 });
        if (instead === "race") return Response.json({ preflight: codexSignIn }, { status: 409 });
        if (instead === "fail" && provider) return Response.json({ error: { code: "internal", message: "Codex didn't start" } }, { status: 500 });
      }
      return fetch(input, init);
    };
    const { onOpen, stop } = setup(daemon);
    fireEvent.change(await screen.findByLabelText("What should brindle work on?"), { target: { value: "Fix login" } });
    await waitFor(() => expect(screen.getByRole("button", { name: "Send" })).toHaveProperty("disabled", false));
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    const card = await screen.findByTestId("preflight");
    expect(within(card).getByRole("button", { name: "Start" })).toHaveProperty("disabled", true);
    if (instead === "race") {
      installed = true;
      fireEvent.click(within(card).getByRole("button", { name: "Check again" }));
      await waitFor(() => expect(answerCheck).not.toBeNull());
      fireEvent.click(await within(card).findByRole("button", { name: "Start on Codex instead" }));
      await screen.findByRole("region", { name: "Before Codex can start" });
      await act(async () => answerCheck?.());
      // The late answer about Claude neither replaces Codex's card nor readies a start on Claude.
      const now = screen.getByTestId("preflight");
      expect(now.getAttribute("aria-label")).toBe("Before Codex can start");
      expect(within(now).getByRole("button", { name: "Start" })).toHaveProperty("disabled", true);
      expect(started).toEqual([undefined, "codex"]);
      stop();
      return;
    }
    if (instead === "switch") {
      usableLookup = "hold";
      fireEvent.click(screen.getByRole("button", { name: /^Project:/ }));
      fireEvent.click(screen.getByRole("menuitemradio", { name: /^other/ }));
      await waitFor(() => expect(failLookup).not.toBeNull());
      expect(screen.queryByRole("button", { name: "Start on Codex instead" })).toBeNull();
      usableLookup = "fail";
      await act(async () => failLookup?.());
      await screen.findByText("Couldn't check which CLIs can run here.");
      expect(screen.queryByRole("button", { name: "Start on Codex instead" })).toBeNull();
      expect(started).toEqual([undefined]);
      // A later lookup for the other project cannot revive the first project's sign-in choices.
      usableLookup = "ok";
      fireEvent.click(screen.getByRole("button", { name: "Try again" }));
      await waitFor(() => expect(screen.getByRole("button", { name: "Send" })).toHaveProperty("disabled", false));
      expect(screen.queryByRole("button", { name: "Start on Codex instead" })).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
      await waitFor(() => expect(startBodies.at(-1)?.repo).toBe(OTHER));
      expect(startBodies.at(-1)).toMatchObject({ repo: OTHER, prompt: "Fix login" });
      expect(startBodies.at(-1)?.provider).not.toBe("claude");
      stop();
      return;
    } else if (instead === "fail") {
      fireEvent.click(await within(card).findByRole("button", { name: "Start on Codex instead" }));
      expect((await screen.findByRole("alert")).textContent).toContain("Codex didn't start");
    }
    if (instead === "codex") {
      // Without Claude Code: the same start on the CLI this Mac has.
      fireEvent.click(await within(card).findByRole("button", { name: "Start on Codex instead" }));
    } else {
      // Installed meanwhile: asked again, the card lets the start go.
      installed = true;
      const current = screen.getByTestId("preflight");
      fireEvent.click(within(current).getByRole("button", { name: "Check again" }));
      await waitFor(() => expect(within(current).getByRole("button", { name: "Start" })).toHaveProperty("disabled", false));
      fireEvent.click(within(current).getByRole("button", { name: "Start" }));
    }
    await waitFor(() => expect(onOpen).toHaveBeenCalledWith("new1", REPO));
    expect(started).toEqual(instead === "fail" ? [undefined, "codex", undefined] : [undefined, instead]);
  });

  it.each(["off", "unavailable", "live"] as const)("starts a session from the composer past a running one, and opens it (Team chat: %s)", async (link) => {
    const chatOn = link === "live";
    const { daemon, store, onOpen } = setup();
    const prompt = await screen.findByLabelText("What should brindle work on?");
    // As App's useChatSync would, once Team chat is on for the signed-in account.
    if (link !== "off") act(() => store.dispatch({ type: "chat_state", state: { on: true, link, org: "o_team", me: { sub: "u_me", notify: "all" }, conversations: [] } }));
    fireEvent.change(prompt, { target: { value: "Add a cache" } });
    // Branch and session name wait behind Options; so does privacy, only with Team chat on.
    fireEvent.click(screen.getByRole("button", { name: /Options/ }));
    expect(screen.queryByLabelText("Autopilot")).toBeNull();
    if (chatOn) {
      fireEvent.click(screen.getByRole("checkbox", { name: /private/i }));
      // The server turns out to have no Team chat: the box goes, the choice made is still sent.
      act(() => store.dispatch({ type: "chat_state", state: { on: true, link: "unavailable", org: "o_team" } }));
    }
    expect(screen.queryByRole("checkbox", { name: /private/i })).toBeNull();
    fireEvent.change(screen.getByLabelText("Branch"), { target: { value: "feat/cache" } });
    await startButton();
    // sup1 is running here: the chevron's other way pauses it and starts here, in this checkout, whatever Branch says.
    fireEvent.click(screen.getByRole("button", { name: "Other ways to start" }));
    fireEvent.click(within(screen.getByRole("menu")).getAllByRole("menuitemradio", { checked: false })[0]);
    await waitFor(() => expect(onOpen).toHaveBeenCalledWith("new1", REPO));
    const fields = { repo: REPO, autopilot: true, ...(chatOn ? { chat_private: true } : {}), prompt: "Add a cache" };
    expect(posts(daemon).map((r) => r.body)).toEqual([fields, { ...fields, choice: "p", session_id: "sup1" }]);
    expect(daemon.data.sessions.find((s) => s.id === "sup1")?.status).toBe("paused");
    expect(daemon.data.sessions.find((s) => s.id === "new1")?.workspace_id).toBe("proj");
  });

  it("sends past a named running session onto a new worktree without asking, and a name given at creation goes in the start request and is kept", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [{ ...live, name: "Login fix" }], workspaces: [root, worker] });
    const { onOpen } = setup(daemon);
    fireEvent.change(await screen.findByLabelText("What should brindle work on?"), { target: { value: "Add a cache" } });
    fireEvent.click(screen.getByRole("button", { name: /Options/ }));
    fireEvent.change(screen.getByLabelText("Session name"), { target: { value: "Cache" } });
    expect(screen.getByTestId("send-hint").textContent).toContain("Login fix");
    fireEvent.click(await startButton());
    await waitFor(() => expect(onOpen).toHaveBeenCalledWith("new1", REPO));
    // The chosen start carries the name too, and the engine lists the new session by it.
    expect(posts(daemon).at(-1)!.body).toMatchObject({ choice: "n", name: "Cache" });
    expect(daemon.data.sessions.find((s) => s.id === "new1")?.name).toBe("Cache");
  });

  it("keeps the project it first showed when a later read orders the list another way", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj", last_used: 2 }, { repo_root: OTHER, name: "other", last_used: 1 }], sessions: [], workspaces: [root] });
    setup(daemon);
    fireEvent.click(await screen.findByRole("button", { name: "Project: proj" }));
    // Used elsewhere meanwhile: it leads the picker on the next read.
    daemon.data.repos[1].last_used = 3;
    act(() => void daemon.publish("providers.usable", { repo_root: OTHER }));
    await waitFor(() => expect(screen.getAllByRole("menuitemradio")[0].textContent).toMatch(/^other/));
    expect(screen.getByRole("button", { name: "Project: proj" })).toBeTruthy();
  });

  it("hides the demo repo from the project options", async () => {
    const demo = { repo_root: "/home/u/.brindle/demo/textkit-1", name: "textkit-1", demo: true };
    setup(new FakeDaemon({ repos: [demo, { repo_root: REPO, name: "proj" }, { repo_root: OTHER, name: "other" }], sessions: [live], workspaces: [root, worker] }));
    fireEvent.click(await screen.findByRole("button", { name: "Project: proj" }));
    const items = screen.getAllByRole("menuitemradio");
    expect(items).toHaveLength(2);
    expect(items[0].textContent).toMatch(/^proj/);
    expect(items[1].textContent).toMatch(/^other/);
  });

  it("picks a project from its menu with the keyboard, and closes the menu on an outside click, Escape or Tab", async () => {
    setup();
    fireEvent.click(await screen.findByRole("button", { name: "Project: proj" }));
    expect(within(screen.getByRole("menu", { name: "Project" })).getAllByRole("menuitemradio")).toHaveLength(2);
    // Opened on the search box: one down is the first project, two the other, and Enter picks it.
    fireEvent.keyDown(screen.getByRole("menu"), { key: "ArrowDown" });
    fireEvent.keyDown(screen.getByRole("menu"), { key: "ArrowDown" });
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Enter" });
    expect(screen.queryByRole("menu")).toBeNull();
    const chip = screen.getByRole("button", { name: "Project: other" });

    fireEvent.click(chip);
    expect(screen.getByRole("menu")).toBeTruthy();
    fireEvent.mouseDown(document.body);
    expect(screen.queryByRole("menu")).toBeNull();
    fireEvent.click(chip);
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });
    expect(screen.queryByRole("menu")).toBeNull();

    // Tabbing away closes it.
    fireEvent.click(chip);
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Tab" });
    expect(screen.queryByRole("menu")).toBeNull();
  });

  it("finds a project by typing part of its name, keeps the actions listed, and Enter picks it", async () => {
    setup();
    fireEvent.click(await screen.findByRole("button", { name: "Project: proj" }));
    const menu = screen.getByRole("menu", { name: "Project" });
    const search = within(menu).getByRole("searchbox");
    expect(document.activeElement).toBe(search);
    fireEvent.change(search, { target: { value: "OTH" } });
    const left = within(menu).getAllByRole("menuitemradio");
    expect(left).toHaveLength(1);
    expect(left[0].textContent).toMatch(/^other/);
    expect(within(menu).getAllByRole("menuitem")).toHaveLength(2);
    fireEvent.keyDown(search, { key: "Enter" });
    expect(screen.queryByRole("menu")).toBeNull();
    expect(screen.getByRole("button", { name: "Project: other" })).toBeTruthy();
  });

  it("says a start is under way the moment Start is pressed, and until its session opens", async () => {
    // A start the engine is slow to answer (a busy machine) left the screen looking frozen.
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [], workspaces: [{ ...root, agents: [] }] });
    const fetch = daemon.fetch;
    let answer!: () => void;
    const held = new Promise<void>((resolve) => (answer = resolve));
    daemon.fetch = async (input, init) => {
      if (new URL(String(input)).pathname.endsWith("/sessions") && init?.method === "POST") await held;
      return fetch(input, init);
    };
    const { onOpen } = setup(daemon);
    fireEvent.click(await startButton());
    const form = screen.getByRole("form", { name: "Start a session" });
    expect(within(form).getByRole("status")).toBeTruthy();
    answer();
    await waitFor(() => expect(onOpen).toHaveBeenCalledWith("new1", REPO));
    expect(within(form).queryByRole("status")).toBeNull();
  });

  it("opens the new session on the id the start returns, without waiting for the sessions list to reload", async () => {
    // The window used to wait for the list and the snapshot to be read again before it moved.
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [], workspaces: [{ ...root, agents: [] }] });
    const fetch = daemon.fetch;
    let started = false;
    daemon.fetch = async (input, init) => {
      const path = new URL(String(input)).pathname;
      const res = await fetch(input, init);
      if (path.endsWith("/sessions") && init?.method === "POST") started = true;
      // Once the engine has answered the start, reading the lists again never finishes.
      else if (started && path.endsWith("/sessions")) await new Promise(() => undefined);
      return res;
    };
    const { onOpen } = setup(daemon);
    fireEvent.change(await screen.findByLabelText("What should brindle work on?"), { target: { value: "Fix the flaky test" } });
    fireEvent.click(await startButton());
    await waitFor(() => expect(onOpen).toHaveBeenCalledWith("new1", REPO));
    expect(onOpen).toHaveBeenCalledTimes(1);
  });

  it("shows the engine's preflight as native UI when the CLI needs setting up, and starts once it is settled", async () => {
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      workspaces: [root],
      config: { user: {}, repo: {}, local: {}, keys: [] },
      preflight: {
        claude: [
          { id: "key", kind: "key", label: "An Anthropic API key", detail: "Claude Code runs on the console's billing here.", done: false, key_name: "ANTHROPIC_API_KEY" },
          { id: "consent", kind: "consent", label: "Agree to Claude Code's terms", done: false },
        ],
      },
    });
    const { onOpen } = setup(daemon);
    fireEvent.change(await screen.findByLabelText("What should brindle work on?"), { target: { value: "Add a cache" } });
    fireEvent.click(await startButton());
    // Refused with 409 {preflight}: no launch, the items as a card, Start disabled until they are done.
    const card = await screen.findByTestId("preflight");
    expect(card.textContent).toContain("Claude Code asks for 2 things first");
    expect(within(card).getByRole("button", { name: "Start" })).toHaveProperty("disabled", true);
    expect(onOpen).not.toHaveBeenCalled();
    // The key goes in a password field, to PUT /keys/{name}; the value never shows again.
    const key = within(card).getByLabelText("ANTHROPIC_API_KEY value");
    expect(key.getAttribute("type")).toBe("password");
    fireEvent.change(key, { target: { value: "sk-ant-test-0000" } });
    fireEvent.click(within(card).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(daemon.keysStored).toEqual(["ANTHROPIC_API_KEY"]));
    expect(screen.queryByDisplayValue("sk-ant-test-0000")).toBeNull();
    // The consent is a checkbox you click; the fake settles the key with the stored key.
    daemon.data.preflight.claude[0].done = true;
    fireEvent.click(within(card).getByRole("checkbox", { name: /Agree to Claude Code's terms/ }));
    await waitFor(() => expect(within(card).getByRole("button", { name: "Start" })).toHaveProperty("disabled", false));
    fireEvent.click(within(card).getByRole("button", { name: "Start" }));
    await waitFor(() => expect(onOpen).toHaveBeenCalledWith("new1", REPO));
    expect(posts(daemon).map((r) => r.path)).toEqual(["/sessions", "/providers/claude/preflight/consent", "/sessions"]);
  });

  it("starts the demo again from New session, past the preflight its launch asks for, and opens its session", async () => {
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      workspaces: [root],
      preflight: { claude: [{ id: "consent", kind: "consent", label: "Agree to Claude Code's terms", done: false }] },
    });
    const { onOpen } = setup(daemon);
    const practice = await screen.findByRole("region", { name: "Practice run" });
    fireEvent.click(within(practice).getByRole("button"));
    const card = await screen.findByTestId("preflight");
    expect(daemon.demos).toEqual([]);
    fireEvent.click(within(card).getByRole("checkbox", { name: /Agree to Claude Code's terms/ }));
    await waitFor(() => expect(within(card).getByRole("button", { name: "Start the demo" })).toHaveProperty("disabled", false));
    // While that start is under way, every way to start the demo waits: a double click sends one request.
    daemon.holdLaunch = true;
    const launch = within(card).getByRole("button", { name: "Start the demo" });
    fireEvent.click(launch);
    fireEvent.click(launch);
    await waitFor(() => expect(launch).toHaveProperty("disabled", true));
    expect(within(practice).getAllByRole("button")[0]).toHaveProperty("disabled", true);
    await waitFor(() => expect(posts(daemon).filter((r) => r.path === "/demo")).toHaveLength(2));
    daemon.finishLaunch();
    await waitFor(() => expect(onOpen).toHaveBeenCalledWith("new1", "/home/u/.brindle/demo/textkit-1"));
    expect(posts(daemon).map((r) => r.path)).toEqual(["/demo", "/providers/claude/preflight/consent", "/demo"]);
  });

  it("shows a failed load with a retry, and welcomes a first-time user with no repo yet", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [live] });
    const client = daemon.client();
    daemon.token = "rotated";
    const { stop } = setup(daemon, client);
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("missing or wrong token");
    daemon.token = TOKEN;
    fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findByLabelText("What should brindle work on?")).toBeTruthy();
    stop();
    cleanup();

    const { stop: stop2 } = setup(new FakeDaemon());
    expect(await screen.findByRole("region", { name: "Welcome" })).toBeTruthy();
    expect(screen.queryByLabelText("What should brindle work on?")).toBeNull();
    stop2();
  });

  it("adds a project as onboarding does: with none yet the welcome opens a folder, after it Add a project… clones one, and the composer starts in it", async () => {
    const daemon = new FakeDaemon();
    const { client, store } = connectDaemon(daemon);
    const pickFolder = vi.fn(() => Promise.resolve(REPO));
    render(
      inTestContext(<><NewSession client={client} onOpen={vi.fn()} pickFolder={pickFolder} /></>, { client, store }, { daemon: true, sessions: true }),
    );
    const welcome = await screen.findByRole("region", { name: "Welcome" });
    expect(welcome.textContent).not.toContain("In a terminal");
    fireEvent.click(within(welcome).getByRole("button", { name: "Open a folder…" }));
    expect(await screen.findByLabelText("What should brindle work on?")).toBeTruthy();
    expect(daemon.opened).toEqual([REPO]);

    // Another, cloned: it is listed and selected.
    fireEvent.click(screen.getByRole("button", { name: /^Project:/ }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Clone a repository…" }));
    const adding = screen.getByRole("region", { name: "Add a project" });
    fireEvent.change(within(adding).getByRole("textbox", { name: "Repository URL" }), { target: { value: "git@github.com:sam/site.git" } });
    fireEvent.click(within(adding).getByRole("button", { name: "Clone" }));
    await screen.findByRole("button", { name: "Project: site" });
    expect(screen.queryByRole("region", { name: "Add a project" })).toBeNull();
    // Switch away, then reopen the same project: each pick is a fresh selection.
    fireEvent.click(screen.getByRole("button", { name: /^Project:/ }));
    fireEvent.click(screen.getByRole("menuitemradio", { name: /^proj/ }));
    expect(screen.getByRole("button", { name: "Project: proj" })).toBeTruthy();
    pickFolder.mockResolvedValue("~/Projects/site");
    fireEvent.click(screen.getByRole("button", { name: /^Project:/ }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Open a folder…" }));
    await screen.findByRole("button", { name: "Project: site" });
    // Start waits for the new project's usable CLIs.
    await waitFor(() => expect((screen.getByRole("button", { name: "Send" }) as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(posts(daemon).at(-1)?.body).toMatchObject({ repo: "~/Projects/site" }));
  });

  it("lists only usable CLIs, makes a first session pick one, remembers it and links to adding more", async () => {
    localStorage.clear();
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [], workspaces: [root], providers: freshProviders({ claude: { path: "/bin/claude", version: "2" }, codex: { path: "/bin/codex", version: "1" }, antigravity: { path: "/bin/agy", version: "1", signed_in: false } }) });
    const { onSignIn } = setup(daemon);
    const cli = await screen.findByRole("button", { name: /^Session runs on:/ });
    await waitFor(() => expect(cli).toHaveProperty("disabled", false));
    fireEvent.click(cli);
    const clis = within(screen.getByRole("menu", { name: "Session runs on" })).getAllByRole("menuitemradio");
    expect(clis.map((o) => [o.textContent?.startsWith("Claude Code") || o.textContent?.startsWith("Codex"), o.getAttribute("aria-checked")])).toEqual([[true, "false"], [true, "false"]]);
    expect((screen.getByRole("button", { name: "Send" }) as HTMLButtonElement).disabled).toBe(true);
    // ⌘↵ in the prompt doesn't get past the pick either.
    fireEvent.keyDown(screen.getByRole("textbox", { name: "What should brindle work on?" }), { key: "Enter", metaKey: true });
    expect(posts(daemon)).toHaveLength(0);
    fireEvent.click(screen.getByRole("menuitem", { name: /^Add a model or a CLI…/ }));
    expect(onSignIn).toHaveBeenCalled();
    fireEvent.click(within(screen.getByText("Which CLI should run your sessions?").parentElement!).getByRole("button", { name: "Codex" }));
    expect(screen.getByRole("button", { name: "Session runs on: Codex" })).toBeTruthy();
    expect(screen.queryByText("Which CLI should run your sessions?")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(posts(daemon).at(-1)?.body).toMatchObject({ provider: "codex" }));
    expect(localStorage.getItem("brindle.supervisorCli")).toBe("codex");
  });

  it("asks for the usable CLIs again when the engine says its answer changed, keeping the list meanwhile", async () => {
    localStorage.clear();
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [], workspaces: [root], providers: freshProviders({ claude: { path: "/bin/claude", version: "2" }, codex: { path: "/bin/codex", version: "1", signed_in: false } }) });
    setup(daemon);
    await screen.findByRole("button", { name: "Session runs on: Claude Code" });
    // Signed in to Codex meanwhile: the engine's re-check finds it and says so.
    daemon.data.providers.find((p) => p.provider === "codex")!.signed_in = true;
    act(() => void daemon.publish("providers.usable", { repo_root: REPO }));
    const cli = await screen.findByRole("button", { name: /^Session runs on:/ });
    fireEvent.click(cli);
    await waitFor(() => expect(within(screen.getByRole("menu", { name: "Session runs on" })).getAllByRole("menuitemradio")).toHaveLength(2));
  });

  it("won't start on an earlier answer: a repo's usable CLIs are asked again each time it is selected", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }, { repo_root: OTHER, name: "other" }], sessions: [], workspaces: [root] });
    const fetch = daemon.fetch;
    let hold = false;
    const held: (() => void)[] = [];
    daemon.fetch = async (input, init) => {
      if (hold && new URL(String(input)).pathname.endsWith("/providers/usable")) await new Promise<void>((r) => held.push(r));
      return fetch(input, init);
    };
    setup(daemon);
    const start = () => screen.getByRole("button", { name: "Send" }) as HTMLButtonElement;
    await waitFor(() => expect(start().disabled).toBe(false));
    hold = true;
    for (const name of ["other", "proj"]) {
      fireEvent.click(screen.getByRole("button", { name: /^Project:/ }));
      fireEvent.click(screen.getByRole("menuitemradio", { name: new RegExp(`^${name}`) }));
    }
    // Back on the first repo, whose earlier answer is gone: nothing starts until it is asked again.
    await waitFor(() => expect(held).toHaveLength(2));
    expect(start().disabled).toBe(true);
    fireEvent.keyDown(screen.getByRole("textbox", { name: "What should brindle work on?" }), { key: "Enter", metaKey: true });
    expect(posts(daemon)).toHaveLength(0);
    act(() => held.forEach((r) => r()));
    await waitFor(() => expect(start().disabled).toBe(false));
  });

  it("starts nothing until the usable CLIs are known, and offers to look again when they couldn't be read", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [], workspaces: [root] });
    const fetch = daemon.fetch;
    let down = true;
    daemon.fetch = async (input, init) => (down && new URL(String(input)).pathname.endsWith("/providers/usable") ? Response.json({ error: { code: "internal", message: "down" } }, { status: 500 }) : fetch(input, init));
    setup(daemon);
    await screen.findByText("Couldn't check which CLIs can run here.");
    fireEvent.keyDown(screen.getByRole("textbox", { name: "What should brindle work on?" }), { key: "Enter", metaKey: true });
    expect(posts(daemon)).toHaveLength(0);
    down = false;
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect((screen.getByRole("button", { name: "Send" }) as HTMLButtonElement).disabled).toBe(false));
  });

  it("with nothing set up (no CLI, no model brindle can run), shows Finish setting up in place of the composer", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [], workspaces: [root], providers: freshProviders() });
    const { onSignIn } = setup(daemon);
    fireEvent.click(await screen.findByRole("button", { name: "Set up a model" }));
    expect(onSignIn).toHaveBeenCalled();
    expect(screen.queryByRole("form", { name: "Start a session" })).toBeNull();
  });

  it("with only an API key, offers its models In brindle and starts the lead on the native loop with the one picked", async () => {
    localStorage.clear();
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [], workspaces: [root], providers: freshProviders(), nativeLeads: LEADS, nativeLeadDefault: "anthropic/claude-sonnet-5-5" });
    setup(daemon);
    // Nothing picked yet: the engine's default, said as running in brindle.
    const chip = await screen.findByRole("button", { name: "Session runs on: Claude Sonnet 5.5" });
    fireEvent.click(chip);
    const menu = screen.getByRole("menu", { name: "Session runs on" });
    expect(within(menu).queryByText("In its own terminal")).toBeNull();
    expect(within(menu).getByText("In brindle")).toBeTruthy();
    fireEvent.click(within(menu).getByRole("menuitemradio", { name: /^Claude Opus 5\.5/ }));
    fireEvent.click(await startButton());
    await waitFor(() => expect(posts(daemon).at(-1)?.body).toMatchObject({ provider: "native", model: "anthropic/claude-opus-5-5" }));
  });

  it("with a signed-in CLI and a key, keeps the CLI picked and lists the key's models under it", async () => {
    localStorage.clear();
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [], workspaces: [root], providers: freshProviders({ claude: { path: "/bin/claude", version: "2" } }), nativeLeads: LEADS });
    setup(daemon);
    fireEvent.click(await screen.findByRole("button", { name: "Session runs on: Claude Code" }));
    const menu = screen.getByRole("menu", { name: "Session runs on" });
    expect(within(menu).getAllByRole("menuitemradio").map((o) => o.getAttribute("aria-checked"))).toEqual(["true", "false", "false"]);
    fireEvent.keyDown(menu, { key: "Escape" });
    fireEvent.click(await startButton());
    await waitFor(() => expect(posts(daemon)).toHaveLength(1));
    expect(posts(daemon)[0].body).not.toMatchObject({ provider: "native" });
  });
});

const LEADS = [
  { model: "anthropic/claude-opus-5-5", label: "Claude Opus 5.5", pays: "Anthropic key", profile: null },
  { model: "anthropic/claude-sonnet-5-5", label: "Claude Sonnet 5.5", pays: "Anthropic key", profile: null },
];
