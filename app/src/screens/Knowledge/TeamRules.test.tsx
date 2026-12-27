import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, expect, it } from "vitest";
import { DaemonClient, type ChatSuggestionCard, type TeamRuleDTO } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { createAppStore } from "../../store/store";
import { StoreContext } from "../../store/useStore";
import { BASE_URL, TOKEN } from "../../test/fakeDaemon";
import { TeamRules, type TeamRulesProps } from "./TeamRules";

afterEach(cleanup);

const signedIn = (sub: string) => ({ on: true, org: "org_a", link: "live" as const, me: { sub }, conversations: [] });

function openRules(client: TeamRulesProps["client"], repos: string[] = []) {
  const store = createAppStore();
  store.dispatch({ type: "chat_state", state: signedIn("usr_a") });
  render(<StrictMode><StoreContext.Provider value={store}><TeamRules client={client} repos={repos} canEdit /></StoreContext.Provider></StrictMode>);
  return store;
}

function library() {
  const rules = new Map<string, TeamRuleDTO>();
  let version = 0;
  const snapshot = () => ({ rules: [...rules.values()], version });
  const client: TeamRulesProps["client"] = {
    chatRules: async () => snapshot(),
    chatPutRule: async (name, rule) => {
      rules.set(name, { name, ...rule });
      version++;
      return snapshot();
    },
    chatDeleteRule: async (name) => {
      rules.delete(name);
      version++;
      return snapshot();
    },
    chatSuggestions: async () => ({ suggestions: [] }),
    chatDecide: async () => ({}),
  };
  return { client, rules, snapshot };
}

const suggestion = (name: string): ChatSuggestionCard => ({
  suggestion: name, text: `Rule ${name}`, repo: "github.com/acme/api", branches: 2, people: ["Maya Chen"], at: 1,
});

// The suggestions still undecided: a decision takes its suggestion off the list, as the server does.
function suggesting(list: ChatSuggestionCard[]) {
  const { client: base } = library();
  const open = new Set(list.map((s) => s.suggestion));
  const decisions: [string, unknown][] = [];
  const client: TeamRulesProps["client"] = {
    ...base,
    chatSuggestions: async () => ({ suggestions: list.filter((s) => open.has(s.suggestion)) }),
    chatDecide: async (name, body) => {
      decisions.push([name, body]);
      open.delete(name);
      return {};
    },
  };
  return { client, decisions };
}

// The row of one suggestion, once it is listed.
const suggested = (name: string) => waitFor(() => {
  const row = document.querySelector<HTMLElement>(`[data-suggestion="${name}"]`);
  if (!row) throw new Error(`${name} not listed yet`);
  return row;
});

it("suggested rules: each is listed with its repository and the people who saw it", async () => {
  const { client } = suggesting([suggestion("s1"), { ...suggestion("s2"), repo: null }]);
  openRules(client);
  const row = await suggested("s1");
  expect(row.textContent).toContain("github.com/acme/api");
  expect(row.textContent).toContain("Maya Chen");
  expect(within(await suggested("s2")).queryByRole("combobox")).toBeNull();
});

it("suggested rules: Add decides it for the team with the scope picked, and the list drops it", async () => {
  const { client, decisions } = suggesting([suggestion("s1")]);
  openRules(client);
  const row = await suggested("s1");
  const scope = within(row).getByRole<HTMLSelectElement>("combobox", { name: "Applies to" });
  // A suggestion offers the repository and org scopes only: the channel choice is the chat card's.
  expect([...scope.options].map((o) => o.value)).toEqual(["repo", "org"]);
  fireEvent.change(scope, { target: { value: "org" } });
  await act(async () => { fireEvent.click(within(row).getByRole("button", { name: "Add" })); });
  expect(decisions).toEqual([["s1", { action: "add", scope: "org", text: "Rule s1", expect_undecided: true }]]);
  await waitFor(() => expect(document.querySelector('[data-suggestion="s1"]')).toBeNull());
});

it("suggested rules: Not now decides it without a scope, and the list drops it", async () => {
  const { client, decisions } = suggesting([suggestion("s1")]);
  openRules(client);
  const row = await suggested("s1");
  await act(async () => { fireEvent.click(within(row).getByRole("button", { name: "Not now" })); });
  expect(decisions).toEqual([["s1", { action: "not_now", expect_undecided: true }]]);
  await waitFor(() => expect(document.querySelector('[data-suggestion="s1"]')).toBeNull());
});

it("keeps a conflicting Add visible with an actionable error", async () => {
  const { client } = suggesting([suggestion("s1")]);
  openRules({ ...client, chatDecide: async () => { throw new DaemonError("version_conflict", "version_conflict", 409); } });
  const row = await suggested("s1");
  await act(async () => { fireEvent.click(within(row).getByRole("button", { name: "Add" })); });
  expect(screen.getByRole("alert")).toBeTruthy();
  expect(row.isConnected).toBe(true);
  expect((within(row).getByRole("button", { name: "Add" }) as HTMLButtonElement).disabled).toBe(false);
});

it("suggested rules: nothing is shown when there are none", async () => {
  openRules(suggesting([]).client);
  await waitFor(() => expect(screen.getByTestId("team-rules").getAttribute("data-state")).toBe("loaded"));
  expect(screen.queryByTestId("team-rules-suggested")).toBeNull();
});

it("keeps Add unavailable during a delayed read and after failure", async () => {
  const { client, snapshot } = library();
  let fail!: () => void;
  const pending = new Promise<ReturnType<typeof snapshot>>((_, reject) => { fail = reject; });
  openRules({ ...client, chatRules: () => pending });
  const add = screen.getByRole<HTMLButtonElement>("button", { name: "Add a rule" });
  expect(add.disabled).toBe(true);
  await act(async () => fail());
  expect(screen.getByTestId("team-rules").getAttribute("data-state")).toBe("failed");
  expect(add.disabled).toBe(true);
});

it("adds without overwriting a colliding name missing from the list and undoes only the new rule", async () => {
  const { client, rules } = library();
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  openRules({ ...client, chatPutRule: async (...args) => {
    await pending;
    return client.chatPutRule(...args);
  } });
  await waitFor(() => expect(screen.getByTestId("team-rules").dataset.state).toBe("loaded"));
  await client.chatPutRule("check-tests", { text: "Original", scope: { kind: "org" } });
  fireEvent.click(screen.getByRole("button", { name: "Add a rule" }));
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Check tests" } });
  fireEvent.click(screen.getByRole("button", { name: "Save rule" }));
  expect((screen.getByRole("textbox") as HTMLTextAreaElement).readOnly).toBe(true);
  release();
  const undo = await screen.findByRole("button", { name: "Undo" });
  expect([...rules.values()].map(r => r.text)).toEqual(["Original", "Check tests"]);
  fireEvent.click(undo);
  await waitFor(() => expect(screen.queryByTestId("team-rules-undo")).toBeNull());
  expect([...rules.values()].map(r => r.text)).toEqual(["Original"]);
});

it.each(["unchanged", "replaced", "absent"])("reconciles an uncertain Add when the rule is %s", async scenario => {
  const { client, rules, snapshot } = library();
  const cached = snapshot();
  openRules({
    ...client,
    chatRules: async (_, options) => options?.fresh ? snapshot() : cached,
    chatPutRule: async (name, rule) => {
      const got = await client.chatPutRule(name, rule);
      if (got.version === 1) throw new Error("Readback failed");
      return got;
    },
  });
  await waitFor(() => expect(screen.getByTestId("team-rules").dataset.state).toBe("loaded"));
  fireEvent.click(screen.getByRole("button", { name: "Add a rule" }));
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Check tests" } });
  const save = screen.getByRole("button", { name: "Save rule" });
  fireEvent.click(save);
  await screen.findByRole("alert");
  const [name] = rules.keys();
  if (scenario === "replaced") {
    await client.chatPutRule(name, { text: "Replacement", scope: { kind: "org" } });
  } else if (scenario === "absent") {
    await client.chatDeleteRule(name);
  }
  const committed = snapshot();
  await act(async () => { fireEvent.click(save); });
  if (scenario === "absent") expect([...rules.keys()]).toEqual([name]);
  else expect(snapshot()).toEqual(committed);
  if (scenario === "replaced") {
    expect(screen.getByText("Replacement")).toBeTruthy();
    expect(screen.getByRole("alert")).toBeTruthy();
    expect(screen.queryByTestId("team-rules-undo")).toBeNull();
  } else {
    expect(screen.queryByRole("textbox")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(rules.size).toBe(0));
  }
});

it("keeps Add usable when Undo refreshes away the rule being edited", async () => {
  const { client, rules } = library();
  openRules(client);
  await waitFor(() => expect(screen.getByTestId("team-rules").dataset.state).toBe("loaded"));
  fireEvent.click(screen.getByRole("button", { name: "Add a rule" }));
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Check tests" } });
  fireEvent.click(screen.getByRole("button", { name: "Save rule" }));
  const undo = await screen.findByRole("button", { name: "Undo" });
  const [name] = rules.keys();
  fireEvent.click(screen.getByRole("button", { name: `Edit ${name}` }));
  expect(screen.getByRole("textbox")).toBeTruthy();
  await client.chatDeleteRule(name);
  fireEvent.click(undo);
  await screen.findByRole("alert");
  fireEvent.click(screen.getByRole("button", { name: "Discard my draft" }));
  fireEvent.click(screen.getByRole("button", { name: "Add a rule" }));
  expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe("");
});

it.each(["replacement before the write response", "later revision with the rule absent", "another rule being edited"])("reconciles Remove and Undo after a teammate changes %s", async (scenario) => {
  const { client, rules } = library();
  const editing = scenario === "another rule being edited";
  if (editing) await client.chatPutRule("draft", { text: "Initial", scope: { kind: "org" } });
  await client.chatPutRule("first", { text: "Original", scope: { kind: "org" } });
  openRules({
    ...client,
    chatDeleteRule: async name => {
      const removed = await client.chatDeleteRule(name);
      // The daemon reads the library again after pushing the deletion.
      if (scenario === "later revision with the rule absent") return removed;
      return client.chatPutRule(editing ? "draft" : name, { text: "Replacement", scope: { kind: "org" } });
    },
    chatPutRule: async (name, rule) => {
      const restored = await client.chatPutRule(name, rule);
      return editing ? client.chatDeleteRule("draft") : restored;
    },
  }, ["team/repo"]);
  if (editing) {
    fireEvent.click(await screen.findByRole("button", { name: "Edit draft" }));
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "My draft" } });
    fireEvent.click(screen.getAllByRole("radio")[1]);
    fireEvent.click(screen.getByRole("checkbox"));
  }
  fireEvent.click(await screen.findByRole("button", { name: "Remove first" }));
  if (editing) {
    await screen.findByText("Replacement");
    expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe("My draft");
    expect(screen.getByRole<HTMLInputElement>("checkbox").checked).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Keep my draft" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Undo" })); });
    expect(rules.has("first")).toBe(true);
    expect(rules.has("draft")).toBe(false);
    expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe("My draft");
    expect(screen.getByRole<HTMLInputElement>("checkbox").checked).toBe(true);
    expect(screen.getByRole("button", { name: "Discard my draft" })).toBeTruthy();
  } else if (scenario === "later revision with the rule absent") {
    const undo = await screen.findByRole("button", { name: "Undo" });
    await client.chatPutRule("other", { text: "Other", scope: { kind: "org" } });
    await act(async () => { fireEvent.click(undo); });
    expect(rules.has("first")).toBe(false);
  } else {
    await screen.findByText("Replacement");
  }
  expect(screen.queryByTestId("team-rules-undo")).toBeNull();
  expect(screen.getByRole("alert")).toBeTruthy();
});

it.each([
  ["Edit", "replacement"], ["Remove", "replacement"], ["Edit", "deletion"],
])("preserves a teammate's change during %s after %s", async (action, change) => {
  const { client, rules } = library();
  const scope = { kind: "org" } as const;
  await client.chatPutRule("first", { text: "Original", scope });
  openRules(client, ["team/repo"]);
  const button = await screen.findByRole("button", { name: `${action} first` });
  if (change === "deletion") await client.chatDeleteRule("first");
  else await client.chatPutRule("first", { text: "Replacement", scope });
  await act(async () => {
    fireEvent.click(button);
  });
  if (action === "Edit") {
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "Local edit" } });
    fireEvent.click(screen.getAllByRole("radio")[1]);
    fireEvent.click(screen.getByRole("checkbox"));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Save rule" })); });
  }
  const latest = change === "deletion" ? undefined : "Replacement";
  expect(rules.get("first")?.text).toBe(latest);
  expect(screen.getByRole("alert")).toBeTruthy();
  if (action === "Edit") {
    expect(screen.getByRole<HTMLTextAreaElement>("textbox").value).toBe("Local edit");
    expect(screen.getByRole<HTMLInputElement>("checkbox").checked).toBe(true);
    await act(async () => { fireEvent.submit(screen.getByRole("form")); });
    expect(rules.get("first")?.text).toBe(latest);
    if (change === "deletion") {
      fireEvent.click(screen.getByRole("button", { name: "Discard my draft" }));
      expect(screen.queryByRole("textbox")).toBeNull();
      expect(rules.has("first")).toBe(false);
      return;
    }
    expect(screen.getByText("Replacement")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Keep my draft" }));
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Save rule" })); });
    expect(rules.get("first")).toMatchObject({ text: "Local edit", scope: { kind: "repos", repos: ["team/repo"] } });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Undo" })); });
    expect(rules.get("first")).toMatchObject({ text: "Replacement", scope });
  }
});

it.each(["Create", "Undo"])("preserves an intervening edit during %s", async action => {
  let version = 0;
  let rules: TeamRuleDTO[] = [];
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: async (input, init) => {
    const url = new URL(String(input));
    if (url.pathname.endsWith("/chat/suggestions")) return Response.json({ suggestions: [] });
    const snapshot = () => Response.json({ rules, version });
    if (init?.method === "PUT" || init?.method === "DELETE") {
      const name = url.pathname.split("/").pop()!;
      if (action === "Create" || init.method === "DELETE") {
        // A teammate wins just before commit, after any fresh read.
        rules = [{ name, text: "Teammate", scope: { kind: "org" } }];
        version++;
      }
      const expected = url.searchParams.get("if_version");
      if (expected !== null && Number(expected) !== version) {
        return Response.json({ error: { code: "version_conflict", message: "Changed" } }, { status: 409 });
      }
      rules = init.method === "DELETE" ? [] : [{ name, ...JSON.parse(String(init.body)) }];
      version++;
    }
    return snapshot();
  } });
  openRules(client);
  await waitFor(() => expect(screen.getByTestId("team-rules").dataset.state).toBe("loaded"));
  fireEvent.click(screen.getByRole("button", { name: "Add a rule" }));
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Mine" } });
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Save rule" })); });
  if (action === "Undo") {
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Undo" })); });
  }
  expect(rules.map(rule => rule.text)).toEqual(["Teammate"]);
  expect(screen.getByRole("alert")).toBeTruthy();
  expect(screen.queryByTestId("team-rules-undo")).toBeNull();
});

it("does not restore a removed rule when only a cached snapshot is available", async () => {
  const rule = { name: "first", text: "Original", scope: { kind: "org" } };
  let present = true;
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: async (input, init) => {
    if (new URL(String(input)).pathname.endsWith("/chat/suggestions")) return Response.json({ suggestions: [] });
    if (init?.method === "DELETE") present = false;
    else if (init?.method === "PUT") present = true;
    else if (!present && new URL(String(input)).searchParams.get("fresh") === "1") {
      return Response.json({ error: { code: "library_unavailable", message: "offline" } }, { status: 502 });
    }
    return Response.json({ rules: present ? [rule] : [], version: present ? 1 : 2 });
  } });
  openRules(client);
  fireEvent.click(await screen.findByRole("button", { name: "Remove first" }));
  const undo = await screen.findByRole("button", { name: "Undo" });
  await act(async () => { fireEvent.click(undo); });
  expect(present).toBe(false);
  expect(screen.getByRole("alert")).toBeTruthy();
});

it.each(["read", "write"])("drops rules, the editor and Undo across account changes during the Undo %s", async (stage) => {
  const rule = (name: string) => ({ name, text: name, scope: { kind: "org" } });
  let finish!: (response: Response) => void;
  const pending = new Promise<Response>((resolve) => { finish = resolve; });
  let removed = false;
  let writes = 0;
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: async (input, init) => {
    if (new URL(String(input)).pathname.endsWith("/chat/suggestions")) return Response.json({ suggestions: [] });
    if (init?.method === "PUT") {
      writes++;
      return pending;
    }
    const second = new URL(String(input)).searchParams.get("expected_sub") === "usr_b";
    if (!second && removed && stage === "read") return pending;
    if (init?.method === "DELETE") removed = true;
    const rules = second ? [rule("second")] : removed ? [rule("first")] : [rule("first"), rule("removed")];
    return Response.json({ rules, version: 1 });
  } });
  const store = openRules(client);
  fireEvent.click(await screen.findByRole("button", { name: "Remove removed" }));
  const undo = await screen.findByTestId("team-rules-undo");
  fireEvent.click(screen.getByRole("button", { name: "Edit first" }));
  await act(async () => { fireEvent.click(undo.querySelector("button")!); });
  act(() => store.dispatch({ type: "chat_state", state: signedIn("usr_b") }));
  expect(screen.queryByRole("textbox")).toBeNull();
  expect(screen.queryByTestId("team-rules-undo")).toBeNull();
  await screen.findByRole("button", { name: "Edit second" });
  await act(async () => finish(Response.json({ rules: [rule("first")], version: 1 })));
  expect(writes).toBe(stage === "read" ? 0 : 1);
  expect(screen.getByRole("button", { name: "Edit second" })).toBeTruthy();
  act(() => store.dispatch({ type: "chat_state", state: { on: true, org: "org_a", link: "connecting" } }));
  expect(screen.queryByRole("listitem")).toBeNull();
  expect(screen.queryByRole("button")).toBeNull();
});

it("says an offline copy is stale, and that a server without Team chat isn't a missing sign-in", async () => {
  const { client } = library();
  const store = openRules({ ...client, chatRules: async () => ({ rules: [], version: 3, stale: true }) });
  await waitFor(() => expect(screen.getByTestId("team-rules").querySelector('[data-state="stale"]')).toBeTruthy());
  act(() => store.dispatch({ type: "chat_state", state: { on: true, org: "org_a", link: "unavailable" } }));
  expect(document.querySelector('[data-state="unavailable"]')).toBeTruthy();
});

it("F-library-rules-8 one open reads the rules once, though Strict Mode replays its effects", async () => {
  let reads = 0;
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: async (input) => {
    if (new URL(String(input)).pathname.endsWith("/chat/suggestions")) return Response.json({ suggestions: [] });
    reads++;
    return new Response(JSON.stringify({ rules: [], version: 0 }), { headers: { "content-type": "application/json" } });
  } });
  openRules(client);
  await waitFor(() => expect(screen.getByTestId("team-rules").getAttribute("data-state")).toBe("loaded"));
  expect(reads).toBe(1);
});
