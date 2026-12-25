import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DaemonClient } from "../../api/client";
import { BASE_URL, FakeDaemon, TOKEN, type DaemonData, type RoutingProfile } from "../../test/fakeDaemon";
import { REPO } from "../../test/fixtures";
import { AgentDrawer } from "./AgentDrawer";

afterEach(cleanup);

const profile = (name: string, fields: Partial<RoutingProfile> = {}): RoutingProfile => ({
  name,
  provider: "claude",
  model: null,
  kind: "agent",
  builtin: false,
  role: "developer",
  cost_tier: "medium",
  installed: true,
  signed_in: true,
  ...fields,
});

const INSTRUCTIONS = "Keep commits small. Ask for approval before every step. Run the tests.";

function open(agent: string | null, more: Partial<DaemonData> = {}, wrap?: (fetch: typeof globalThis.fetch) => typeof globalThis.fetch, locked: Record<string, string> = {}) {
  const daemon = new FakeDaemon({
    routingProfiles: [
      profile("developer-opus", { kind: "pinned", model: "opus", display: "Opus 5.5", description: "Research" }),
      profile("careful-dev", { description: "Careful features" }),
    ],
    profileDetails: { "careful-dev": { instructions: INSTRUCTIONS } },
    ...more,
  });
  daemon.protectedDefinitions = locked;
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: wrap?.(daemon.fetch) ?? daemon.fetch });
  render(<AgentDrawer client={client} repo={REPO} agent={agent} onClose={vi.fn()} onSaved={vi.fn()} />);
  return daemon;
}

const saves = (daemon: FakeDaemon) => daemon.requests.filter((r) => r.method === "PUT" && r.path.startsWith("/definitions/"));
const button = (name: string) => screen.getByRole("button", { name }) as HTMLButtonElement;
const press = (name: string) => fireEvent.click(button(name));
const instructions = () => screen.getByRole("textbox", { name: "Instructions" }) as HTMLTextAreaElement;

describe("agent drawer", () => {
  it("clears a pin on Save and Undo puts it back", async () => {
    const daemon = open("developer-opus");
    const pin = await screen.findByTestId("pin");
    fireEvent.click(within(pin).getByRole("button"));
    expect(pin.dataset.state).toBe("clearing");
    expect(saves(daemon)).toHaveLength(0);

    press("Save");
    const toast = await screen.findByTestId("agent-saved");
    expect((saves(daemon)[0].body as { definition: { model: string | null } }).definition.model).toBeNull();
    expect(daemon.data.routingProfiles[0].kind).toBe("agent");

    // Undo asks for the replaced file back, rather than rebuilding it from fields.
    fireEvent.click(within(toast).getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(screen.getByTestId("agent-saved").dataset.state).toBe("undone"));
    expect(daemon.data.routingProfiles[0]).toMatchObject({ kind: "pinned", model: "opus" });
  });

  it("removes a personal agent, and Undo re-creates it", async () => {
    const daemon = open("careful-dev");
    await screen.findByTestId("suggestions");
    press("Remove");
    const toast = await screen.findByTestId("agent-saved");
    expect(toast.dataset.state).toBe("removed");
    expect(daemon.data.routingProfiles.map((p) => p.name)).toEqual(["developer-opus"]);

    fireEvent.click(within(toast).getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(screen.getByTestId("agent-saved").dataset.state).toBe("undone"));
    expect(daemon.data.routingProfiles.map((p) => p.name)).toEqual(["developer-opus", "careful-dev"]);
    expect(daemon.data.profileDetails["careful-dev"].instructions).toBe(INSTRUCTIONS);
  });

  it("Undo after an edit or a create takes it back", async () => {
    const daemon = open(null);
    fireEvent.change(await screen.findByRole("textbox", { name: "Name" }), { target: { value: "notes" } });
    fireEvent.change(screen.getByRole("textbox", { name: "What it's for" }), { target: { value: "Notes" } });
    press("Create");
    fireEvent.click(within(await screen.findByTestId("agent-saved")).getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(screen.getByTestId("agent-saved").dataset.state).toBe("undone"));
    expect(daemon.data.routingProfiles.map((p) => p.name)).not.toContain("notes");
  });

  it("an agent that can't be changed here opens read-only with its reason", async () => {
    const daemon = open("careful-dev", {}, undefined, { "careful-dev": "This repository owns this agent." });
    await screen.findByTestId("protected");
    expect(instructions().value).toBe(INSTRUCTIONS);
    expect(instructions().disabled).toBe(true);
    expect(screen.queryByRole("button", { name: "Remove" })).toBeNull();
    expect(screen.queryByTestId("markdown")).toBeNull();
    expect(button("Save").disabled).toBe(true);
    expect(saves(daemon)).toHaveLength(0);
  });

  it("fields are locked while a save is in flight", async () => {
    let release = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    open("careful-dev", {}, (fetch) => async (input, init) => {
      if (init?.method === "PUT") await held;
      return fetch(input, init);
    });
    await screen.findByTestId("suggestions");
    press("Save");
    expect(instructions().matches(":disabled")).toBe(true);
    release();
    await screen.findByTestId("agent-saved");
  });

  it("the pin shown follows the agent's row, then an applied file", async () => {
    open("developer-opus");
    const pin = await screen.findByTestId("pin");
    // The file says claude-opus-5-5 where the agent's row says opus: the same, runnable model.
    expect(pin.querySelector("[data-pinned]")?.getAttribute("data-runnable")).toBe("true");

    const markdown = screen.getByRole("textbox", { name: "Agent definition in Markdown", hidden: true });
    fireEvent.change(markdown, { target: { value: "---\nname: developer-opus\nextends: developer\ndescription: Research\nmodel: claude-sonnet-5-5\n---\nDig." } });
    fireEvent.click(screen.getByRole("button", { name: "Apply to draft", hidden: true }));
    await waitFor(() => expect(pin.querySelector("[data-pinned]")?.getAttribute("data-pinned")).toBe("claude-sonnet-5-5"));
  });

  it("discarding a chosen file empties the file input", async () => {
    open(null);
    const input = (await screen.findByLabelText("Markdown file")) as HTMLInputElement;
    // A file input's value can't be set in jsdom: watch what the drawer writes to it.
    const written = vi.fn();
    Object.defineProperty(input, "value", { get: () => "C:\\fakepath\\notes.md", set: written });
    fireEvent.change(input, { target: { files: [new File(["x"], "notes.md")] } });
    fireEvent.click(await screen.findByRole("button", { name: "Discard pending import", hidden: true }));
    expect(written).toHaveBeenCalledWith("");
  });

  it("focuses a field on open and returns focus to what opened it", async () => {
    const opener = document.body.appendChild(document.createElement("button"));
    opener.focus();
    open(null);
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("textbox", { name: "Name" })));
    press("Cancel");
    expect(document.activeElement).toBe(opener);
    opener.remove();
  });

  it("a built-in agent's pin clears with no definition to save, and Undo restores it", async () => {
    const pins = { "backend-auditor": { light: ["developer-opus"] } };
    const daemon = open("backend-auditor", {
      routingProfiles: [profile("backend-auditor", { builtin: true, role: "reviewer" }), profile("developer-opus", { kind: "pinned", model: "dev.claude-opus" })],
      routingConfig: { user: { agent_models: pins }, repo: {}, local: {} },
    });
    fireEvent.click(within(await screen.findByTestId("pin")).getByRole("button"));
    press("Save");
    fireEvent.click(within(await screen.findByTestId("agent-saved")).getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(screen.getByTestId("agent-saved").dataset.state).toBe("undone"));
    expect(daemon.requests.filter((r) => r.method === "PUT").map((r) => r.path)).toEqual(["/routing", "/routing"]);
    expect(daemon.data.routingConfig.user.agent_models).toEqual(pins);
  });

  it("Undo leaves a pin set since in another window alone", async () => {
    const newer = { "backend-auditor": { light: ["dev.claude-haiku"] } };
    const daemon = open("backend-auditor", {
      routingProfiles: [profile("backend-auditor", { builtin: true, role: "reviewer" }), profile("developer-opus", { kind: "pinned", model: "dev.claude-opus" })],
      routingConfig: { user: { agent_models: { "backend-auditor": { light: ["developer-opus"] } } }, repo: {}, local: {} },
    });
    fireEvent.click(within(await screen.findByTestId("pin")).getByRole("button"));
    press("Save");
    const toast = await screen.findByTestId("agent-saved");
    daemon.data.routingConfig.user.agent_models = newer;
    fireEvent.click(within(toast).getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(within(screen.getByTestId("agent-saved")).getByRole("alert")).toBeTruthy());
    expect(daemon.data.routingConfig.user.agent_models).toEqual(newer);
  });

  it("Undo leaves the pins alone when the definition changed in another window", async () => {
    const daemon = open("careful-dev", { routingConfig: { user: { agent_models: { "careful-dev": { light: ["developer-opus"] } } }, repo: {}, local: {} } });
    fireEvent.click(within(await screen.findByTestId("pin")).getByRole("button"));
    press("Save");
    const toast = await screen.findByTestId("agent-saved");
    const cleared = structuredClone(daemon.data.routingConfig.user.agent_models);

    const other = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: daemon.fetch });
    const { definition, version } = await other.definition(REPO, "careful-dev");
    await other.saveDefinition({ repo: REPO, definition: { ...definition, description: "Newer" }, rules: [], accept_warning: false, dispositions: [], expected_version: version, source: "edit" });

    fireEvent.click(within(toast).getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(within(screen.getByTestId("agent-saved")).getByRole("alert")).toBeTruthy());
    expect(daemon.data.routingConfig.user.agent_models).toEqual(cleared);
    expect(daemon.data.routingProfiles.find((p) => p.name === "careful-dev")?.description).toBe("Newer");
  });

  it("a pin write that fails after the definition saved can be saved again", async () => {
    let failures = 1;
    const daemon = open(
      "careful-dev",
      { routingConfig: { user: { agent_models: { "careful-dev": { light: ["developer-opus"] } } }, repo: {}, local: {} } },
      (fetch) => (input, init) =>
        init?.method === "PUT" && String(input).endsWith("/routing") && failures-- > 0
          ? Promise.resolve(new Response(JSON.stringify({ error: { code: "unavailable", message: "the daemon is busy" } }), { status: 503 }))
          : fetch(input, init),
    );
    fireEvent.click(within(await screen.findByTestId("pin")).getByRole("button"));
    press("Save");
    await screen.findByRole("alert");

    press("Save");
    await screen.findByTestId("agent-saved");
    expect(daemon.requests.filter((r) => r.method === "PUT" && r.path === "/routing").map((r) => r.body)).toEqual([
      { repo: REPO, scope: "user", agents: { "careful-dev": { models: { light: null } } }, base: { "careful-dev": { light: { model: "developer-opus", fallbacks: [] } } } },
    ]);
  });

  it("a definition that can't be read offers nothing to save over it", async () => {
    open("careful-dev", {}, (fetch) => (input, init) => (String(input).includes("/definition") && !init?.method ? Promise.reject(new Error("the daemon is busy")) : fetch(input, init)));
    await screen.findByRole("alert");
    expect(button("Save").disabled).toBe(true);
  });

  it("an invalid import blocks Save until discarded, and a valid one shows its diff", async () => {
    open(null);
    const markdown = await screen.findByRole("textbox", { name: "Agent definition in Markdown", hidden: true });
    fireEvent.change(screen.getByRole("textbox", { name: "Name" }), { target: { value: "notes" } });
    fireEvent.change(screen.getByRole("textbox", { name: "What it's for" }), { target: { value: "Notes" } });
    expect(button("Create").disabled).toBe(false);

    fireEvent.change(markdown, { target: { value: "---\nname: notes\ntools: all\n---\nx" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply to draft", hidden: true }));
    await waitFor(() => expect(screen.getByTestId("markdown").dataset.state).toBe("invalid"));
    expect(button("Create").disabled).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Discard pending import", hidden: true }));
    expect(button("Create").disabled).toBe(false);

    fireEvent.change(markdown, { target: { value: "---\nname: release-notes\nextends: reviewer\ndescription: Writes notes\n---\nSummarize." } });
    fireEvent.click(screen.getByRole("button", { name: "Apply to draft", hidden: true }));
    await waitFor(() => expect(screen.getByTestId("markdown").dataset.state).toBe("applied"));
    expect(instructions().value).toBe("Summarize.");
    expect([...screen.getByTestId("diff").querySelectorAll("[data-diff]")].map((d) => d.getAttribute("data-diff"))).toEqual(["name", "description", "role", "instructions"]);
    expect(button("Create").disabled).toBe(false);
  });

  it("an export that arrives late leaves text pasted since alone", async () => {
    let answer = () => {};
    const held = new Promise<void>((resolve) => (answer = resolve));
    let exported: Promise<Response> | undefined;
    open("careful-dev", {}, (fetch) => (input, init) => (String(input).includes("/export") ? (exported = held.then(() => fetch(input, init))) : fetch(input, init)));
    const markdown = (await screen.findByRole("textbox", { name: "Agent definition in Markdown", hidden: true })) as HTMLTextAreaElement;
    fireEvent.click(screen.getByRole("button", { name: "Export text", hidden: true }));
    await waitFor(() => expect(exported).toBeTruthy());
    fireEvent.change(markdown, { target: { value: "pasted" } });
    await act(async () => {
      answer();
      await exported;
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(markdown.value).toBe("pasted");
    fireEvent.click(screen.getByRole("button", { name: "Discard pending import", hidden: true }));
    fireEvent.click(screen.getByRole("button", { name: "Export text", hidden: true }));
    await waitFor(() => expect(markdown.value).toContain(INSTRUCTIONS));
  });

  it.each([false, true])("a warning says what to correct and keeps the draft, overridable: %s", async (overridable) => {
    const daemon = open("careful-dev");
    daemon.warningsOverridable = overridable;
    await screen.findByTestId("suggestions");
    fireEvent.change(instructions(), { target: { value: "Share the report externally." } });
    press("Save");
    const review = await screen.findByTestId("review");
    expect(review.dataset.state).toBe("warn");
    expect(within(review).getByTestId("guidance").textContent).not.toBe("");
    expect(instructions().value).toBe("Share the report externally.");

    // Only a policy that allows it offers to save anyway, and that asks the engine to accept it.
    expect(!!screen.queryByRole("button", { name: "Save with warning" })).toBe(overridable);
    if (!overridable) return;
    press("Save with warning");
    expect((await screen.findByTestId("agent-saved")).dataset.state).toBe("warn");
    expect(saves(daemon).map((r) => (r.body as { accept_warning: boolean }).accept_warning)).toEqual([false, true]);
  });

  it("accepting a suggestion changes only that sentence", async () => {
    open("careful-dev");
    const suggestion = within(await screen.findByTestId("suggestions")).getByRole("group");
    fireEvent.click(within(suggestion).getByRole("button", { name: "Accept" }));
    expect(instructions().value).toBe("Keep commits small. Ask before publishing or making irreversible changes. Run the tests.");
  });

  it.each([
    ["send", "on", "pass"],
    ["skip", "off", "unavailable"],
  ])("asks before the first review and remembers the answer: %s", async (answer, setting, state) => {
    const daemon = open("careful-dev", { userSettings: { claude_permission_mode: "default", definition_review: null } });
    await screen.findByTestId("suggestions");
    press("Save");
    const asked = await screen.findByTestId("review-choice");
    fireEvent.click(asked.querySelector(`[data-choice="${answer}"]`)!);
    expect((await screen.findByTestId("agent-saved")).dataset.state).toBe(state);
    expect(daemon.data.userSettings.definition_review).toBe(setting);
  });

  it.each(["enterprise", "team"] as const)("offers the audit record on Enterprise only: %s", async (plan) => {
    open("careful-dev", { account: { signed_in: true, name: "sam@example.com", plan } });
    await screen.findByTestId("suggestions");
    press("Save");
    const toast = await screen.findByTestId("agent-saved");
    expect(toast.dataset.state).toBe("pass");
    const view = within(toast).queryByRole("button", { name: "View audit record" });
    expect(!!view).toBe(plan === "enterprise");
    if (!view) return;
    fireEvent.click(view);
    expect((await screen.findByTestId("audit-record")).dataset.record).toBe("1");
  });
});
