import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { EditorView } from "@codemirror/view";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { DecisionDTO } from "../../api/schema";
import { SessionsProvider } from "../../store/sessions";
import { createAppStore } from "../../store/store";
import { startSync } from "../../store/sync";
import { StoreContext } from "../../store/useStore";
import { DaemonClient } from "../../api/client";
import { BASE_URL, FakeDaemon, TOKEN, type DaemonData } from "../../test/fakeDaemon";
import { REPO } from "../../test/fixtures";
import { KnowledgeScreen } from ".";
import { MessageRow } from "../Chat/MessageRow";

// These read the Library's list: the person picked List (it opens on its board otherwise, UC-45).
beforeEach(() => localStorage.setItem("brindle.library.view", "list"));
afterEach(() => {
  cleanup();
  localStorage.removeItem("brindle.library.view");
});

const decision = (id: string, topic: string, body: string, scope: string[], rationale = ""): DecisionDTO => ({
  id: id.padEnd(32, "0"),
  repo_key: "proj",
  topic,
  body,
  rationale,
  scope,
  status: "accepted",
  created_at: Date.now() / 1000 - 3600,
});

function setup(data: Partial<DaemonData> = {}, pickFolder?: (title: string) => Promise<string | null>, view: "imported" | "decisions" = "decisions") {
  const daemon = new FakeDaemon({
    repos: [{ repo_root: REPO, name: "proj" }],
    decisions: [decision("aaaaaaaa", "storage", "use sqlite for the cache", ["src/cache/**"], "simple"), decision("bbbbbbbb", "logging", "structured logs only", [])],
    kbSources: [{ id: "f0e1d2c3b4a5968778695a4b3c2d1e0f", kind: "folder", scope: "/home/u/proj/docs", mode: "indexed", visibility: "team", docs: 14, quarantined: true, added_at: Date.now() / 1000 - 86400 }],
    kbHits: [
      { chunk_id: "c1", heading_path: "Deploys > Rollback", text: "Roll back with the previous image tag; the migrations are forward-only.", url: "file:///home/u/proj/docs/deploys.md", title: "Deploys", external_id: "docs/deploys.md", updated_at: Date.now() / 1000 - 400 * 86400, updated: "2025-09-01" },
    ],
    ...data,
  });
  const store = createAppStore();
  /* Paths the daemon refuses with a transport error, for the moment. */
  const failing = new Set<string>();
  const fetch: typeof globalThis.fetch = async (input, init) => {
    const url = new URL(String(input));
    if (url.pathname === "/v1/decisions" || url.pathname.startsWith("/v1/kb/")) {
      const repo = url.pathname === "/v1/decisions" && init?.method === "POST"
        ? JSON.parse(String(init.body)).repo : url.searchParams.get("repo");
      if (repo !== REPO) return new Response(JSON.stringify({ error: { code: "not_found" } }), { status: 404 });
    }
    return [...failing].some((p) => String(input).includes(p)) ? Promise.reject(new Error("index locked")) : daemon.fetch(input, init);
  };
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch });
  const sync = startSync({ client, store, connect: daemon.connect });
  const page = (at: "imported" | "decisions") => (
    <StoreContext.Provider value={store}>
      <SessionsProvider client={client}>
        <KnowledgeScreen client={client} pickFolder={pickFolder} view={at} />
      </SessionsProvider>
    </StoreContext.Provider>
  );
  const { rerender } = render(page(view));
  /* The Library's sidebar picks another view: the same screen follows. */
  return { daemon, failing, show: (at: "imported" | "decisions") => rerender(page(at)), stop: () => sync.stop() };
}

const listed = () => [...screen.getByTestId("decisions").querySelectorAll("li[data-decision]")].map((li) => li.getAttribute("data-topic"));

describe("knowledge screen", () => {
  it("searches knowledge and replaces a conflicting decision", async () => {
    const { daemon, failing, show, stop } = setup();
    await waitFor(() => expect(listed()).toEqual(["storage", "logging"]));
    show("imported");
    expect(screen.getByTestId("sources").querySelector('li[data-source="f0e1d2c3b4a5968778695a4b3c2d1e0f"]')).toBeTruthy();
    show("decisions");
    // Search matches a decision's topic, text or rationale, as the engine's --query does, and asks
    // the engine for the documents' best passages: here a rollback note no decision mentions.
    const box = screen.getByRole("searchbox", { name: "Search the Library" });
    fireEvent.change(box, { target: { value: "SIMPLE" } });
    expect(listed()).toEqual(["storage"]);
    await waitFor(() => expect(screen.getByTestId("hits").querySelector("p:not([role])")).not.toBeNull());
    fireEvent.change(box, { target: { value: "rollback" } });
    expect(listed()).toEqual([]);
    await waitFor(() => expect(screen.getByTestId("hits").querySelector('li[data-hit="c1"]')).toBeTruthy());
    // A search the engine refuses is said, not hidden.
    failing.add("/kb/search");
    fireEvent.change(box, { target: { value: "rollback image" } });
    await within(screen.getByTestId("hits")).findByRole("alert");
    failing.clear();
    fireEvent.change(box, { target: { value: "" } });
    await waitFor(() => expect(screen.queryByTestId("hits")).toBeNull());

    // Recording on a topic already decided for these paths is refused, naming the decision in the way; one click supersedes it.
    fireEvent.click(screen.getByRole("button", { name: "Record a decision" }));
    const form = screen.getByRole("form", { name: "Record a decision" });
    fireEvent.change(within(form).getByLabelText("Topic"), { target: { value: "Storage" } });
    fireEvent.change(within(form).getByLabelText("Decision"), { target: { value: "use postgres for the cache" } });
    fireEvent.change(within(form).getByLabelText("Why"), { target: { value: "it outgrew sqlite" } });
    fireEvent.change(within(form).getByLabelText("Paths"), { target: { value: "src/cache/**, src/db/**" } });
    fireEvent.click(within(form).getByRole("button", { name: "Record" }));
    await within(form).findByRole("alert");
    fireEvent.click(within(form).getByRole("button", { name: "Replace aaaaaaaa" }));
    await screen.findByRole("status");
    expect(daemon.requests.filter((r) => r.method === "POST" && r.path === "/decisions").at(-1)?.body).toMatchObject({ supersedes: "aaaaaaaa" });
    // The list is fetched again: the new decision in, the superseded one out.
    await waitFor(() => expect(listed()).toEqual(["logging", "Storage"]));
    expect(daemon.data.decisions.find((d) => d.topic === "Storage")).toMatchObject({
      repo_key: REPO, body: "use postgres for the cache", rationale: "it outgrew sqlite",
      scope: ["src/cache/**", "src/db/**"],
    });
    expect(screen.queryByRole("form", { name: "Record a decision" })).toBeNull();
    stop();
  });

  it("records the first decision from the empty state", async () => {
    const { daemon, show, stop } = setup({ decisions: [], kbSources: [] });
    const empty = await screen.findByTestId("empty-state");
    expect(within(empty).getByRole("button", { name: "Add folder" })).toBeTruthy();
    expect(screen.queryByRole("searchbox", { name: "Search the Library" })).toBeNull();
    expect(screen.queryByTestId("decisions")).toBeNull();
    fireEvent.click(within(empty).getByRole("button", { name: "Record a decision" }));
    expect(screen.queryByTestId("empty-state")).toBeNull();
    const form = screen.getByRole("form", { name: "Record a decision" });
    fireEvent.change(within(form).getByLabelText("Topic"), { target: { value: "logging" } });
    fireEvent.change(within(form).getByLabelText("Decision"), { target: { value: "structured logs only" } });
    fireEvent.click(within(form).getByRole("button", { name: "Record" }));
    await waitFor(() => expect(listed()).toEqual(["logging"]));
    expect(daemon.data.decisions).toHaveLength(1);
    expect(screen.queryByTestId("empty-state")).toBeNull();
    expect(screen.getByRole("searchbox", { name: "Search the Library" })).toBeTruthy();
    show("imported");
    expect(screen.getByTestId("sources").textContent).toContain("No documents yet");
    stop();
  });

  it("adds a folder from the native picker, re-indexes and removes one in a click, each through the engine's routes", async () => {
    const picker = vi.fn(() => Promise.resolve("/home/sam/Notes/runbooks"));
    const { daemon, stop } = setup({}, picker, "imported");
    const sources = await screen.findByTestId("sources");
    await waitFor(() => expect(sources.querySelector('li[data-source="f0e1d2c3b4a5968778695a4b3c2d1e0f"]')).toBeTruthy());
    // Add: the picker fills the path; Add posts it, as the team's; the job ends and the folder is listed, indexed.
    fireEvent.click(within(sources).getByRole("button", { name: "Add folder" }));
    const form = within(sources).getByRole("form", { name: "Add a folder" });
    fireEvent.click(within(form).getByRole("button", { name: "Choose folder…" }));
    await waitFor(() => expect(within(form).getByLabelText("Folder path")).toHaveProperty("value", "/home/sam/Notes/runbooks"));
    fireEvent.click(within(form).getByRole("button", { name: "Add" }));
    await waitFor(() => expect(daemon.requests.filter((r) => r.method === "POST" && r.path === "/kb/sources")).toHaveLength(1));
    await waitFor(() => expect(sources.textContent).toContain("runbooks"));
    await waitFor(() => expect(screen.queryByTestId("source-pending")).toBeNull());
    expect(screen.queryByRole("form", { name: "Add a folder" })).toBeNull();
    // Re-index: the engine's job for that folder; the row says so until it ends.
    fireEvent.click(within(sources).getByRole("button", { name: "Re-index docs" }));
    await waitFor(() => expect(daemon.kbSyncs).toEqual(["f0e1d2c3b4a5968778695a4b3c2d1e0f"]));
    await waitFor(() => expect(screen.queryByTestId("source-pending")).toBeNull());
    // Remove: one click, no confirmation, the folder gone.
    fireEvent.click(within(sources).getByRole("button", { name: "Remove docs" }));
    await waitFor(() => expect(daemon.kbRemovals).toEqual(["f0e1d2c3b4a5968778695a4b3c2d1e0f"]));
    await waitFor(() => expect(sources.querySelector('li[data-source="f0e1d2c3b4a5968778695a4b3c2d1e0f"]')).toBeNull());
    expect(screen.queryByRole("dialog")).toBeNull();
    stop();
  });

  it("takes a typed path without a picker, keeps the form and its path up with the engine's refusal under it, even in a repo with nothing yet", async () => {
    const { daemon, failing, stop } = setup({ decisions: [], kbSources: [] });
    const empty = await screen.findByTestId("empty-state");
    fireEvent.click(within(empty).getByRole("button", { name: "Add folder" }));
    const sources = screen.getByTestId("sources");
    const form = within(sources).getByRole("form", { name: "Add a folder" });
    expect(within(form).queryByRole("button", { name: "Choose folder…" })).toBeNull();
    fireEvent.change(within(form).getByLabelText("Folder path"), { target: { value: "~/Notes/design" } });
    fireEvent.click(within(form).getByLabelText("Just for me"));
    failing.add("/kb/sources?");
    fireEvent.click(within(form).getByRole("button", { name: "Add" }));
    // Refused: the error shows, the form stays with the path typed, and the empty state doesn't come back over it.
    await screen.findByTestId("source-error");
    expect(screen.getByRole("form", { name: "Add a folder" })).toBe(form);
    expect(within(form).getByLabelText("Folder path")).toHaveProperty("value", "~/Notes/design");
    expect(screen.queryByTestId("empty-state")).toBeNull();
    // Taken: the form goes, the folder is listed as this person's own.
    failing.clear();
    fireEvent.click(within(form).getByRole("button", { name: "Add" }));
    await waitFor(() => expect(daemon.requests.filter((r) => r.method === "POST" && r.path === "/kb/sources")).toHaveLength(1));
    expect(daemon.requests.find((r) => r.method === "POST" && r.path === "/kb/sources")?.body).toEqual({ path: "~/Notes/design", private: true });
    await waitFor(() => expect(screen.queryByRole("form", { name: "Add a folder" })).toBeNull());
    expect(screen.queryByTestId("source-error")).toBeNull();
    stop();
  });
});

describe("team rules", () => {
  function suggestionStore() {
    const store = createAppStore();
    store.dispatch({ type: "chat_state", state: { on: true, org: "org_a", link: "live", me: { sub: "u_me" },
      conversations: [{ conv: "c-search", type: "channel", name: "search" }] } });
    return store;
  }

  it("r2 a suggestion card adds a team rule with a scope", async () => {
    // The daemon's routes, as the server answers them: deciding adds the rule to the org library.
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], decisions: [], kbSources: [] });
    const rules: { name: string; text: string; scope: { kind: "org" } | { kind: "repos"; repos: string[] } }[] = [];
    let decision: string | null = null;
    const answer = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
    const fetch: typeof globalThis.fetch = async (input, init) => {
      const path = new URL(String(input)).pathname;
      if (path === "/v1/chat/rules") return answer({ rules, version: rules.length, updated_by: "Maya" });
      if (/^\/v1\/chat\/suggestions\/[0-9a-f]+$/.test(path)) return answer({ decision, rule: decision ? rules.at(-1) : null, waiting: !decision });
      const decide = path.match(/^\/v1\/chat\/suggestions\/([0-9a-f]+)\/decide$/);
      if (decide) {
        const body = JSON.parse(String(init?.body));
        if (body.action !== "add") return answer({ decided: "not_now" });
        const scope = body.scope === "org" ? { kind: "org" as const } : { kind: "repos" as const, repos: ["github.com/acme/search"] };
        rules.push({ name: `suggested-${decide[1].slice(0, 12)}`, text: body.text, scope });
        decision = `add:${body.scope}`;
        return answer({ decided: "added", rule: { name: rules.at(-1)!.name, version: rules.length } });
      }
      return daemon.fetch(input, init);
    };
    const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch });
    const store = suggestionStore();
    const message = { id: "c-search:41", seq: 41, kind: "suggestion", by: { kind: "brindle" }, text: "Set a timeout on every HTTP call.",
      rule: { suggestion: "ab".repeat(16), text: "Set a timeout on every HTTP call.", repo: "github.com/acme/search", branches: 3, people: 2 } };
    render(<StoreContext.Provider value={store}><MessageRow message={message} me="u_me" client={client} navigate={() => undefined} /></StoreContext.Provider>);

    await waitFor(() => expect(screen.getByTestId("rule-suggestion").getAttribute("data-state")).toBe("open"));   // read
    const card = within(screen.getByTestId("rule-suggestion"));
    fireEvent.click(card.getByRole("button", { name: "Add as a team rule" }));   // opens the text for editing
    fireEvent.change(card.getByLabelText("Rule text"),{ target: { value: "Set a timeout on every outbound HTTP call." } });
    fireEvent.change(card.getByRole("combobox", { name: "Applies to" }), { target: { value: "org" } });
    fireEvent.click(card.getByRole("button", { name: "Add as a team rule" }));
    await waitFor(() => expect(screen.getByTestId("rule-suggestion").getAttribute("data-state")).toBe("added"));
    cleanup();

    // Team rules lists it, with its text as edited and the scope picked.
    render(<StoreContext.Provider value={store}><SessionsProvider client={client}><KnowledgeScreen client={client} view="rules" /></SessionsProvider></StoreContext.Provider>);
    await waitFor(() => expect(screen.getByTestId("team-rules").getAttribute("data-state")).toBe("loaded"));
    const listed = within(screen.getByTestId("team-rules")).getAllByRole("listitem");
    expect(listed).toHaveLength(1);
    expect(within(listed[0]).getByText("Set a timeout on every outbound HTTP call.")).toBeTruthy();
    expect(within(listed[0]).getByText("every repository the team works in")).toBeTruthy();
  });

  it("UC-85 an outside agent's proposed learning is the suggestion card, marked with its name, accepted as proposed", async () => {
    const decided: [string, unknown][] = [];
    const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: async (input, init) => {
      const decide = new URL(String(input)).pathname.match(/^\/v1\/chat\/suggestions\/([^/]+)\/decide$/);
      decided.push([decide?.[1] ?? "", JSON.parse(String(init?.body))]);
      return new Response(JSON.stringify({ decided: "accepted", committed: "/w/search/.brindle/rules/learned.md" }), { headers: { "content-type": "application/json" } });
    } });
    // The server's card for a proposal: its sender names the agent by id alone; `proposed_by` is its name.
    const message = { id: "c-search:42", seq: 42, kind: "suggestion", by: { kind: "agent", agent: "ag_1" }, text: "planner-bot proposed a learning",
      rule: { proposal: "wr_learn", area: "learnings" as const, proposed_by: "planner-bot", repo: "github.com/acme/search", text: "Pin the parser version.", untrusted: true } };
    render(<StoreContext.Provider value={suggestionStore()}><MessageRow message={message} me="u_me" client={client} navigate={() => undefined} /></StoreContext.Provider>);

    const card = screen.getByTestId("rule-suggestion");
    expect(within(card).getByText("Pin the parser version.").dataset.remote).toBe("proposal-text");   // the agent's words, as data
    expect(within(card).queryByLabelText("Rule text")).toBeNull();                                    // nothing to edit or rescope
    expect(card.querySelector("[data-field=proposed-by]")?.textContent).toContain("planner-bot");
    fireEvent.click(within(card).getByRole("button", { name: "Add the learning" }));
    await waitFor(() => expect(card.getAttribute("data-state")).toBe("added"));
    expect(decided).toEqual([["wr_learn", { action: "add", conv: "c-search" }]]);
  });
});

describe("a design opened in the Library", () => {
  it("is the author's own reader for a design shared from here: live Editing and Freeze, with Back to the Library", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], libraryDocs: [{ doc_id: "lib-1", title: "Workers", kind: "design" }] });
    const visual = { id: "v_plan", session: "boss", title: "Workers", by: "supervisor", kind: "plan" as const, rev: 1, kept: false, unread: false, created_at: 1 };
    const plan = { id: "v_plan", session: "boss", title: "Workers", rev: 1, state: "open" as const, markdown: "", lede: "", decisions: [], split: [], queued: 0, created_at: 1,
      sections: [{ id: "summary", title: "Summary", markdown: "Workers run here." }],
      gate: { state: "waiting" as const, required: 1, signed: 0, waiting_on: ["Bo"], reviewers: [{ sub: "Bo", required: true, status: "waiting" as const }] } };
    daemon.visualRows.push(visual);
    daemon.libraryPlans.set("lib-1", "v_plan");
    daemon.seedLive("v_plan", { summary: "Workers run here." }, { plan, me: "Ann", author: "Ann" });
    const store = createAppStore();
    const client = daemon.client();
    const sync = startSync({ client, store, connect: daemon.connect });
    // Settle the initial repo lookup before interacting with its Library list.
    await act(async () => {
      render(
        <StoreContext.Provider value={store}>
          <SessionsProvider client={client}>
            <KnowledgeScreen client={client} view="docs" />
          </SessionsProvider>
        </StoreContext.Provider>,
      );
    });
    fireEvent.click(screen.getByRole("button", { name: /Workers/ }));
    await screen.findByTestId("plan-reader");
    expect(screen.getByTestId("visual-back").textContent).toContain("Back");
    await settle();
    fireEvent.click(screen.getByRole("radio", { name: "Editing" }));
    fireEvent.click(screen.getByRole("button", { name: "Edit Summary" }));
    await settle();
    const text = EditorView.findFromDOM((await screen.findByLabelText("Text of Summary")).closest<HTMLElement>(".cm-editor")!)!;
    await act(async () => text.dispatch({ changes: { from: 0, insert: "Our " } }));
    await settle();
    fireEvent.click(screen.getByRole("button", { name: "Freeze for approval" }));
    await settle();
    expect(screen.getByTestId("doc-lock-strip").dataset.state).toBe("sign_off");
    expect(screen.getByTestId("doc-version").dataset.version).toBe("1");
    expect(daemon.liveText("v_plan", "summary")).toBe("Our Workers run here.");
    fireEvent.click(screen.getByTestId("visual-back"));
    await waitFor(() => expect(screen.getByTestId("docs").querySelector('li[data-doc="lib-1"]')).toBeTruthy());
    sync.stop();
  });
});

const settle = async () => {
  for (let i = 0; i < 10; i++) await act(async () => {});
};

describe("library kept visuals", () => {
  it("opens a kept visual in the page's whole content area, the Library header giving its space back", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }] });
    const client = daemon.client();
    vi.spyOn(client, "keptVisuals").mockResolvedValue([{ id: "k_1", title: "Release flow", from_session_name: "Ship it", repo: REPO, answer: null, kept_at: Date.now() / 1000 }]);
    const store = createAppStore();
    const onReading = vi.fn();
    render(
      <StoreContext.Provider value={store}>
        <SessionsProvider client={client}>
          <div className="flex h-[600px] flex-col">
            <KnowledgeScreen client={client} view="kept" onReading={onReading} />
          </div>
        </SessionsProvider>
      </StoreContext.Provider>,
    );
    const page = await screen.findByRole("region", { name: "Library" });
    expect(screen.getByRole("heading", { name: "Library" })).toBeTruthy();
    fireEvent.click(await screen.findByTestId("kept-k_1"));
    // The section and the reader both stretch (flex-1, min-h-0) down the bounded layout; nothing sits above them.
    expect(screen.queryByRole("heading", { name: "Library" })).toBeNull();
    expect(page.className).toContain("flex-1");
    expect(page.firstElementChild).toBe(screen.getByTestId("kept-reader"));
    expect(screen.getByTestId("kept-reader").className).toContain("flex-1");
    // The frame has no padding or inset border box around it, and the page is told a reader is open.
    expect(screen.getByTestId("visual-sandbox").className).not.toContain("rounded");
    expect(screen.getByTestId("visual-sandbox").parentElement!.className).not.toContain("p-s2");
    expect(onReading).toHaveBeenLastCalledWith(true);
    fireEvent.click(screen.getByTestId("visual-back"));
    expect(await screen.findByRole("heading", { name: "Library" })).toBeTruthy();
    expect(onReading).toHaveBeenLastCalledWith(false);
    // Esc goes back to the list too.
    fireEvent.click(await screen.findByTestId("kept-k_1"));
    expect(screen.queryByRole("heading", { name: "Library" })).toBeNull();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(await screen.findByRole("heading", { name: "Library" })).toBeTruthy();
  });
});
