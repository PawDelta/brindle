import { connectDaemon, renderApp, inTestContext, trackedSync as startSync } from "../../test/harness";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import App from "../../App";
import { openExternal } from "../../api/open";
import { ONBOARDED_KEY } from "../../api/providers";
import { DaemonClient } from "../../api/client";
import type { AgentDoctorFindingDTO, AgentsDoctorDTO, RoutingDTO, RoutingRule } from "../../api/schema";
import { createAppStore } from "../../store/store";
import { BASE_URL, FakeDaemon, TOKEN, type DaemonData, type RoutingProfile } from "../../test/fakeDaemon";
import { REPO, root, worker } from "../../test/fixtures";
import { AgentsScreen } from ".";
import { afterRemoval } from "./Issues";

vi.mock("../../components/PtyTerminal", () => import("../../test/panes"));
vi.mock("../../api/open", () => ({ openExternal: vi.fn(() => Promise.resolve()), pickFolder: undefined }));

afterEach(() => {
  vi.useRealTimers();
  cleanup();
});

/* How the engine names each model (brindle.model_names): the app shows these, never its own reading of an id. */
const DISPLAY: Record<string, string> = {
  "haiku-5.5": "Haiku 5.5", "sonnet-5.5": "Sonnet 5.5", "opus-5.5": "Opus 5.5", "fable-5.1": "Fable 5.1",
  "gpt-5.5": "GPT-5.5", "gpt-5.5-mini": "GPT-5.5 Mini", "gemini-3-pro": "Gemini 3 Pro",
};
const MAKER: Record<string, [string, string]> = { claude: ["Anthropic", "Claude Code"], codex: ["OpenAI", "Codex"], antigravity: ["Google", "Antigravity"], opencode: ["OpenCode", "OpenCode"] };

/* The role the engine gives each profile here (profiles.base_role); any other is a developer. */
const ROLE: Record<string, string> = { reviewer: "reviewer", "reviewer-codex": "reviewer", supervisor: "supervisor" };

/* A built-in profile, unless `builtin: false` says it's the person's own. */
const rp = (name: string, provider: string, model: string | null, cost_tier: string, fields: Partial<RoutingProfile> = {}): RoutingProfile => ({
  name,
  provider,
  model,
  display: model ? DISPLAY[model] : MAKER[provider][1],
  maker: MAKER[provider][0],
  tool: MAKER[provider][1],
  builtin: true,
  role: ROLE[name] ?? "developer",
  cost_tier,
  installed: true,
  signed_in: true,
  ...fields,
});

/* Claude Code and Codex connected, OpenCode not installed; the person's own quick-fix on Codex's small model. */
const profiles: RoutingProfile[] = [
  rp("developer-light", "claude", "haiku-5.5", "low"),
  rp("developer", "claude", "sonnet-5.5", "medium"),
  rp("developer-heavy", "claude", "opus-5.5", "high"),
  rp("developer-codex", "codex", "gpt-5.5", "medium"),
  rp("developer-opencode", "opencode", null, "medium", { installed: false, signed_in: false }),
  rp("reviewer", "claude", "opus-5.5", "high"),
  rp("reviewer-codex", "codex", "gpt-5.5", "medium"),
  rp("supervisor", "claude", null, "medium"),
  rp("quick-fix", "codex", "gpt-5.5-mini", "low", { builtin: false, kind: "pinned" }),
  // Agents: how to work, no model of their own (profiles.kind_of "agent").
  rp("qa", "claude", null, "medium", { kind: "agent", description: "Writes and fixes tests, never the code under test", rules: ["tests-first"] }),
  rp("backend-auditor", "claude", null, "medium", { kind: "agent", role: "reviewer", description: "Reviews a branch as a backend security audit" }),
];

const described: DaemonData["profiles"] = [
  { name: "developer", provider: "claude", model: "sonnet-5.5", description: "Everyday features and bugfixes" },
  { name: "quick-fix", provider: "codex", model: "gpt-5.5-mini", description: "My quick fixes, on Codex's small model." },
];

const data = (more: Partial<DaemonData> = {}): Partial<DaemonData> => ({
  repos: [{ repo_root: REPO, name: "proj" }],
  routingProfiles: profiles,
  profiles: described,
  routingConfig: {
    user: {
      routing: {
        light: ["developer-light", "quick-fix", "developer"],
        medium: ["developer", "developer-codex", "developer-heavy"],
        heavy: ["developer-heavy", "developer-codex"],
        advanced: ["developer-heavy"],
      },
      reviewer: "reviewer-codex",
    },
    repo: {},
    local: {},
  },
  rulePacks: [{ name: "tests-first", description: "writes a failing test before the fix", source: "built-in rule pack tests-first" }],
  ...more,
});

/* Renders the screen against a daemon. */
function setup(more: Partial<DaemonData> = {}, fetch?: (daemon: FakeDaemon) => typeof globalThis.fetch, daemon = new FakeDaemon(data(more))) {
  const store = createAppStore();
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: fetch?.(daemon) ?? daemon.fetch });
  startSync({ client, store, connect: daemon.connect });
  const onNavigate = vi.fn();
  render(
    inTestContext(<><AgentsScreen client={client} onNavigate={onNavigate} /></>, { client, store }, { sessions: true }),
  );
  return { daemon, client, onNavigate };
}

const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

/* A stored routing scenario as the daemon, with the page's writes applied to
   what it reads next. `patch` changes the routing it answers, `stored` its
   preference issues; hold() keeps routing reads unanswered until release(). */
async function scenario(name: string, patch: (routing: RoutingDTO) => void = () => {}, stored?: AgentDoctorFindingDTO[]) {
  const daemon = new FakeDaemon(data());
  await daemon.loadScenario(name);
  const writes: { path: string; body: unknown }[] = [];
  const rules: Record<string, RoutingRule> = {};
  let pin: "set" | "removed" | "kept" = "set";
  let held: Array<() => void> | null = null;
  setup({}, () => async (input, init) => {
    const url = new URL(String(input));
    const path = url.pathname.replace("/v1", "");
    if (init?.method === "PUT") {
      const body = JSON.parse(String(init.body));
      writes.push({ path, body });
      if (path.startsWith("/routing/rules/")) {
        const size = path.split("/").pop()!;
        const previous = rules[size] ?? null;
        rules[size] = body.rule ?? {};
        return reply({ previous });
      }
      if (path === "/routing") {
        // A pin's change, then its Undo.
        pin = pin === "removed" ? "set" : "removed";
        return reply({});
      }
      pin = "kept";
      return reply({ findings: [{ ...body, acknowledged: true }] });
    }
    if (path === "/routing" && held) await new Promise<void>((resolve) => held!.push(resolve));
    const got = await daemon.fetch(input, init);
    if (path === "/routing") {
      const routing = (await got.json()) as RoutingDTO;
      for (const [size, rule] of Object.entries(rules)) routing.sizes![size].rule = rule;
      patch(routing);
      return reply(routing);
    }
    if (path === "/agents/doctor") {
      const findings = stored ?? ((await got.json()) as AgentsDoctorDTO).findings;
      return reply({ findings: pin === "removed" ? [] : findings.map((f) => ({ ...f, acknowledged: pin === "kept" })) });
    }
    return got;
  }, daemon);
  return {
    writes,
    hold: () => {
      held = [];
    },
    release: () => {
      const waiting = held ?? [];
      held = null;
      waiting.forEach((go) => go());
    },
  };
}

const size = (k: string) => screen.getByTestId(`size-${k}`);
const ruleCell = (k: string) => size(k).querySelector<HTMLElement>("[data-rule]")!;
const openRule = (k: string) => {
  fireEvent.click(within(size(k)).getByRole("button", { name: /rule for/ }));
  return within(size(k)).getByRole("dialog");
};
const agent = (name: string) => screen.getByTestId(`agent-${name}`);

describe("agents page: plan, token use, models and preference issues", () => {
  it.each([
    ["plan-free", "off"],
    ["plan-pro", "on"],
  ])("the %s banner says whether model learning is %s", async (name, state) => {
    await scenario(name);
    const banner = await screen.findByTestId("plan");
    expect(banner.dataset.state).toBe(state);
    const upgrade = within(banner).queryByRole("link");
    expect(!!upgrade).toBe(state === "off");
    if (upgrade) {
      fireEvent.click(upgrade);
      expect(openExternal).toHaveBeenCalledWith("https://getbrindle.io/pricing/");
    }
  });

  /* The daemon's `saving` is dispatch's own answer, so the plan's % used never decides it here. */
  it.each([
    { used: 97, saving: [], warned: false },
    { used: 84, saving: ["claude"], warned: true },
  ])("at $used% used with the daemon saving $saving, warns of the shortfall: $warned", async ({ used, saving, warned }) => {
    await scenario("plan-pro", (routing) => {
      for (const pick of Object.values(routing.sizes!)) pick.source = "table";
      routing.forecast![0].windows![0].used = used;
      routing.saving = saving;
      routing.agents!.developer.models!.medium = { model: "dev.claude-sonnet", fallbacks: [] };
    });
    const tokens = await screen.findByTestId("tokens");
    const rows = [...tokens.querySelectorAll<HTMLElement>("li[data-provider]")];
    expect(rows.map((li) => [li.dataset.provider, li.dataset.state, li.dataset.warning])).toEqual([
      ["claude", "shortfall", String(warned)],
      ["codex", "on_track", "false"],
    ]);
    expect(!!rows[0].querySelector(".font-semibold")).toBe(warned);
    expect(within(tokens).queryByTestId("quota")?.dataset.state).toBe(warned ? "saving" : undefined);
    expect(!!document.querySelector('[data-pin-state="running-low"]')).toBe(warned);
  });

  it("adds a size's rule from its popover, and Undo puts back what was there", async () => {
    const { writes } = await scenario("plan-pro");
    await screen.findByTestId("size-medium");
    const dialog = openRule("medium");
    fireEvent.change(within(dialog).getByRole("combobox", { name: "Primary model" }), { target: { value: "dev.claude-sonnet" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(ruleCell("medium").dataset.rule).toBe("always"));
    // Each write names the rule it was made against, so the daemon refuses it over a newer one.
    expect(writes).toEqual([{ path: "/routing/rules/medium", body: { repo: REPO, scope: "user", rule: { always: "dev.claude-sonnet" }, base: {} } }]);
    fireEvent.click(within(screen.getByTestId("saved")).getByRole("button", { name: "Undo" }));
    await waitFor(() => expect(ruleCell("medium").dataset.rule).toBe("none"));
    expect(writes.at(-1)?.body).toEqual({ repo: REPO, scope: "user", rule: null, base: { always: "dev.claude-sonnet" } });
    expect(screen.queryByTestId("saved")).toBeNull();
  });

  it("moving focus through a rule's popover leaves the choice alone; clicking a model picks Always use", async () => {
    await scenario("plan-pro");
    await screen.findByTestId("size-medium");
    const dialog = within(openRule("medium"));
    const chosen = () => dialog.getAllByRole("radio").map((radio) => (radio as HTMLInputElement).checked);
    for (const name of ["Primary model", "Backup model"]) fireEvent.focus(dialog.getByRole("combobox", { name }));
    expect(chosen()).toEqual([true, false, false]);
    fireEvent.click(dialog.getByRole("combobox", { name: "Primary model" }));
    expect(chosen()).toEqual([false, true, false]);
  });

  it("starts the time to Undo only once the reloaded row shows the rule", async () => {
    const daemon = await scenario("plan-pro");
    await screen.findByTestId("size-medium");
    const dialog = openRule("medium");
    fireEvent.change(within(dialog).getByRole("combobox", { name: "Primary model" }), { target: { value: "dev.claude-sonnet" } });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

    daemon.hold();
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    // Its own act first, so whatever the write's reply rendered has started its timer.
    await pass(0);
    await pass(10_000);
    daemon.release();
    await pass(0);
    expect(ruleCell("medium").dataset.rule).toBe("always");
    await pass(3_999);
    expect(screen.queryByTestId("saved")).toBeTruthy();
    await pass(1);
    expect(screen.queryByTestId("saved")).toBeNull();
  });

  it("with one provider, a rule's backup that can't run isn't listed as skipped", async () => {
    await scenario("plan-pro", (routing) => {
      for (const p of routing.profiles) if (p.provider !== "claude") p.signed_in = false;
      routing.sizes!.medium = {
        pick: "dev.claude-sonnet",
        fallback: null,
        source: "rule",
        rule: { always: "dev.claude-sonnet", if_busy: "dev.gpt" },
        skipped: [{ model: "dev.gpt", reason: "codex is signed out, skipped dev.gpt" }],
      };
    });
    await screen.findByTestId("size-medium");
    await waitFor(() => expect(ruleCell("medium").dataset.rule).toBe("always"));
    expect(size("medium").querySelector('[data-skipped="dev.gpt"]')).toBeNull();
  });

  it.each([
    ["upgrade", true],
    ["new-user", false],
  ])("the %s scenario shows the What's changed notice: %s; Dismiss saves, and Undo brings it back", async (name, migrated) => {
    const daemon = new FakeDaemon(data());
    await daemon.loadScenario(name);
    setup({}, undefined, daemon);
    await screen.findByTestId("size-medium");
    expect(!!screen.queryByTestId("migration")).toBe(migrated);
    expect(screen.queryByTestId("issue")).toBeNull();
    if (!migrated) return;
    // The pin that survived the upgrade is still on its row.
    expect(agent("reviewer").querySelector<HTMLElement>("[data-pin]")?.dataset.pin).toBe("review.gpt-luna");

    fireEvent.click(within(screen.getByTestId("migration")).getByRole("button", { name: "Dismiss" }));
    await waitFor(() => expect(screen.queryByTestId("migration")).toBeNull());
    fireEvent.click(within(await screen.findByTestId("saved")).getByRole("button", { name: "Undo" }));
    await screen.findByTestId("migration");
    const posts = daemon.requests.filter((r) => r.method === "POST" && r.path === "/routing/migration/dismiss");
    expect(posts.map((r) => r.body)).toEqual([{ dismissed: true }, { dismissed: false }]);
  });

  /* A pin held in review_profile / supervisor_profile: no saved per-size order. */
  const oldPin = (agent: string) => ({ agent, sizes: [agent], model: "dev.gpt-luna", reason: "not on this plan", fallback: { [agent]: null }, alternatives: ["dev.claude-opus"], acknowledged: false });

  it("replaces a supervisor pin from supervisor_profile in that setting", async () => {
    const { writes } = await scenario("plan-pro", undefined, [oldPin("supervisor")]);
    const issue = await screen.findByTestId("issue");
    fireEvent.change(issue.querySelector("select")!, { target: { value: "dev.claude-opus" } });
    fireEvent.click(issue.querySelector<HTMLButtonElement>('[data-action="replace"]')!);

    await waitFor(() => expect(document.querySelector('[data-state="resolved"]')).toBeTruthy());
    expect(writes).toEqual([{ path: "/routing", body: { repo: REPO, scope: "user", kinds: { supervisor: { model: "dev.claude-opus" } }, base: { supervisor: { supervisor: { model: "dev.gpt-luna" } } } } }]);
  });

  const everySize = { model: "dev.gpt-luna", fallbacks: ["dev.gpt"] };
  const unpinned = { light: null, medium: null, heavy: null, advanced: null };
  it.each([
    ["supervisor", { kinds: { supervisor: { model: "dev.gpt-luna", fallbacks: ["dev.gpt"], locked: false } } }],
    ["reviewer", { agents: { reviewer: { models: { light: everySize, medium: everySize, heavy: everySize, advanced: everySize } } } }],
  ])("Let Brindle choose clears an older %s pin by its role, and Undo pins it again", async (role, back) => {
    const { writes } = await scenario("plan-pro", (routing) => {
      routing.kinds![role] = { model: "dev.gpt-luna", fallbacks: ["dev.gpt"], locked: false, learned: null };
      for (const size of Object.values(routing.orders!)) size.saved = [];
    }, [oldPin(role)]);
    const issue = await screen.findByTestId("issue");
    fireEvent.click(issue.querySelector<HTMLButtonElement>('[data-action="auto"]')!);

    await waitFor(() => expect(document.querySelector('[data-state="resolved"]')).toBeTruthy());
    expect(screen.queryByTestId("issue")).toBeNull();
    expect(writes).toEqual([{ path: "/routing", body: { repo: REPO, scope: "user", agents: { [role]: { models: { [role]: null } } }, base: { [role]: { ...unpinned, [role]: { model: "dev.gpt-luna" } } } } }]);

    fireEvent.click(within(document.querySelector<HTMLElement>('[data-state="resolved"]')!).getByRole("button", { name: "Undo" }));
    await screen.findByTestId("issue");
    expect(writes.at(-1)?.body).toEqual({ repo: REPO, scope: "user", ...back, base: { [role]: { ...unpinned, [role]: null } }, undo: true });
  });

  it.each([
    ["names the fallback that is also the first choice", "a", ["a", "b"], "a"],
    ["doesn't say a size will wait while there is a model to choose", null, ["b"], "choose"],
    ["doesn't name a fallback the preference itself put there", "a", ["b", "a"], "choose"],
  ])("after removing a preference, the card %s", (_, now, alternatives, after) => {
    expect(afterRemoval({ agent: null, sizes: ["medium"], model: "x", reason: "", fallback: { medium: now }, alternatives, acknowledged: false })).toEqual([after]);
  });

  it("a rule can't avoid a model an agent is pinned to, says why, and Escape returns to the row", async () => {
    const { writes } = await scenario("plan-pro", (routing) => {
      routing.agents!.qa.models!.medium = { model: "dev.gpt", fallbacks: ["dev.claude-sonnet"], locked: true, learned: null };
    });
    await screen.findByTestId("size-medium");
    const dialog = openRule("medium");
    // The pin and its backup alike.
    for (const id of ["dev.gpt", "dev.claude-sonnet"]) {
      const pinned = dialog.querySelector<HTMLElement>(`[data-avoid="${id}"]`)!;
      expect((within(pinned).getByRole("checkbox") as HTMLInputElement).disabled).toBe(true);
      expect(pinned.querySelector('[data-reason="pinned"]')).toBeTruthy();
    }

    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(within(size("medium")).queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(within(size("medium")).getByRole("button", { name: /rule for/ }));
    expect(writes).toEqual([]);
  });

  it("removes a pinned reviewer's unavailable model with Let Brindle choose, and Undo pins it again", async () => {
    const { writes } = await scenario("unavailable-reviewer");
    const issue = await screen.findByTestId("issue");
    expect(issue.dataset.issue).toBe("reviewer");
    fireEvent.click(issue.querySelector<HTMLButtonElement>('[data-action="auto"]')!);

    await waitFor(() => expect(document.querySelector('[data-state="resolved"]')).toBeTruthy());
    expect(screen.queryByTestId("issue")).toBeNull();
    const before = { model: "review.gpt-luna", fallbacks: [] };
    const pinned = { light: before, medium: before, heavy: before, advanced: before };
    expect(writes).toEqual([{ path: "/routing", body: { repo: REPO, scope: "user", agents: { reviewer: { models: unpinned } }, base: { reviewer: pinned } } }]);

    fireEvent.click(within(document.querySelector<HTMLElement>('[data-state="resolved"]')!).getByRole("button", { name: "Undo" }));
    await screen.findByTestId("issue");
    expect(writes.at(-1)?.body).toEqual({ repo: REPO, scope: "user", agents: { reviewer: { models: pinned } }, base: { reviewer: unpinned }, undo: true });
  });

  it("an issue left up by a reload that half fails still says which pin it is about", async () => {
    const daemon = new FakeDaemon(data());
    await daemon.loadScenario("unavailable-reviewer");
    let changed = false;
    let failed = false;
    const writes: Array<{ base: { reviewer: Record<string, { model: string }> } }> = [];
    setup({}, (d) => async (input, init) => {
      const url = new URL(String(input));
      if (init?.method === "PUT") {
        // Another window pinned another model; this page hears of it when its own save is refused.
        if (url.pathname.includes("/routing/rules/")) changed = true;
        else writes.push(JSON.parse(String(init.body)));
        return reply({ error: { code: "conflict", message: "changed" } }, 409);
      }
      if (!url.pathname.endsWith("/routing") || !changed) return d.fetch(input, init);
      if (url.searchParams.get("learned") !== "0") return (failed = true), reply({ error: { code: "failed", message: "no" } }, 500);
      const routing = (await (await d.fetch(input, init)).json()) as RoutingDTO;
      for (const size of Object.values(routing.orders!)) for (const saved of size.saved) saved.order = ["review.claude-opus"];
      return reply(routing);
    }, daemon);
    await screen.findByTestId("issue");
    const dialog = openRule("medium");
    fireEvent.change(within(dialog).getByLabelText("Primary model"), { target: { value: "dev.claude-opus" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(failed).toBe(true));

    fireEvent.click(screen.getByTestId("issue").querySelector<HTMLButtonElement>('[data-action="auto"]')!);
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0].base.reviewer.medium.model).toBe("review.gpt-luna");
  });

  it.each(["auto", "replace"])("%s on an issue names the pin it shows, not one saved while the page loaded", async (action) => {
    const { writes } = await scenario("plan-pro", (routing) => {
      routing.agents!.qa.models!.medium = { model: "dev.gpt-luna", fallbacks: [], locked: true, learned: null };
      routing.orders!.medium.saved = [{ scope: "user", setting: "agent_models", agent: "qa", order: ["dev.claude-haiku"] }];
    }, [{ ...oldPin("qa"), sizes: ["medium"], fallback: { medium: null } }]);
    const issue = await screen.findByTestId("issue");
    fireEvent.change(issue.querySelector("select")!, { target: { value: "dev.claude-opus" } });
    fireEvent.click(issue.querySelector<HTMLButtonElement>(`[data-action="${action}"]`)!);
    await waitFor(() => expect(writes).toHaveLength(1));
    expect((writes[0].body as { base: unknown }).base).toEqual({ qa: { medium: { model: "dev.gpt-luna", fallbacks: [] } } });
  });

  it("still offers Undo when the preference check fails right after a replacement", async () => {
    const daemon = new FakeDaemon(data());
    await daemon.loadScenario("unavailable-reviewer");
    let written = false;
    setup(
      {},
      (d) => async (input, init) => {
        if (init?.method === "PUT") return (written = true), reply({});
        if (written && new URL(String(input)).pathname.endsWith("/agents/doctor")) return reply({ error: { code: "failed", message: "no" } }, 500);
        return d.fetch(input, init);
      },
      daemon,
    );
    const issue = await screen.findByTestId("issue");
    fireEvent.click(issue.querySelector<HTMLButtonElement>('[data-action="auto"]')!);

    await screen.findByTestId("preferences-unchecked");
    await waitFor(() => expect(document.querySelector('[data-state="resolved"]')).toBeTruthy());
    expect(within(document.querySelector<HTMLElement>('[data-state="resolved"]')!).getByRole("button", { name: "Undo" })).toBeTruthy();
  });

  it("keeps a preference on request: acknowledged, not resolved", async () => {
    const { writes } = await scenario("unavailable-reviewer");
    const issue = await screen.findByTestId("issue");
    fireEvent.click(issue.querySelector<HTMLButtonElement>('[data-action="keep"]')!);

    await waitFor(() => expect(document.querySelector('[data-state="acknowledged"]')).toBeTruthy());
    expect(screen.getByTestId("issue").dataset.kept).toBe("true");
    expect(document.querySelector('[data-state="resolved"]')).toBeNull();
    expect(writes.map((w) => w.path)).toEqual(["/agents/doctor"]);
  });

  it.each([
    ["the preference check fails", 500, "size-medium", (routing: RoutingDTO) => routing],
    ["an older engine sends no sizes", 404, "models-unavailable", (routing: RoutingDTO) => ({ ...routing, sizes: undefined })],
  ])("the models don't silently disappear when %s", async (_name, status, shown, engine) => {
    const daemon = new FakeDaemon(data());
    await daemon.loadScenario("plan-pro");
    setup(
      {},
      (d) => async (input, init) => {
        const path = new URL(String(input)).pathname;
        if (path.endsWith("/agents/doctor")) return reply({ error: { code: "failed", message: "no" } }, status);
        const got = await d.fetch(input, init);
        return path.endsWith("/routing") ? reply(engine((await got.json()) as RoutingDTO)) : got;
      },
      daemon,
    );
    expect(await screen.findByTestId(shown)).toBeTruthy();
    expect(screen.getByTestId("preferences-unchecked")).toBeTruthy();
    // The older engine's saved models show, with nothing to change here.
    const change = within(await screen.findByTestId("size-medium")).getByRole("button", { name: /rule for/ }) as HTMLButtonElement;
    expect(size("medium").querySelector<HTMLElement>("[data-pick]")!.dataset.pick).toBeTruthy();
    expect(change.disabled).toBe(status === 404);
  });

  it("editing a rule keeps its later backups, which show in the row", async () => {
    const rule: RoutingRule = { always: "dev.claude-sonnet", if_busy: "dev.gpt", then: ["dev.claude-opus"] };
    const { writes } = await scenario("plan-pro", (routing) => void (routing.sizes!.medium.rule = rule));
    await screen.findByTestId("size-medium");
    expect(ruleCell("medium").textContent!.split(", then ")).toHaveLength(3);
    const dialog = openRule("medium");
    fireEvent.change(within(dialog).getByRole("combobox", { name: "Primary model" }), { target: { value: "dev.claude-haiku" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(writes).toHaveLength(1));
    expect((writes[0].body as { rule: RoutingRule }).rule).toEqual({ ...rule, always: "dev.claude-haiku" });
  });

  it("an org's refusal of a rule shows in the popover, with its link opening in the system browser", async () => {
    const url = "https://brindle.example/org/models";
    const daemon = new FakeDaemon(data());
    await daemon.loadScenario("plan-pro");
    setup(
      {},
      (d) => (input, init) =>
        init?.method === "PUT" ? Promise.resolve(reply({ error: { code: "org_refused", message: `Your org doesn't allow that model. See ${url}` } }, 409)) : d.fetch(input, init),
      daemon,
    );
    await screen.findByTestId("size-medium");
    const dialog = openRule("medium");
    fireEvent.change(within(dialog).getByRole("combobox", { name: "Primary model" }), { target: { value: "dev.claude-sonnet" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    const link = await within(dialog).findByRole("link", { name: url });
    fireEvent.click(link);
    expect(openExternal).toHaveBeenCalledWith(url);
    expect(screen.queryByTestId("saved")).toBeNull();
  });
});

describe("agents page: the agents", () => {
  it("lists the rows from the fast read, built-ins first, and adds what routing picks after, one read each whatever the repos", async () => {
    const held: Array<() => void> = [];
    const { daemon } = setup({ repos: [{ repo_root: REPO, name: "proj" }, { repo_root: "/home/u/other", name: "other" }] }, (d) => (input, init) => {
      const url = new URL(String(input));
      return url.pathname.endsWith("/routing") && !init?.method && url.searchParams.get("learned") !== "0"
        ? new Promise((resolve) => held.push(() => resolve(d.fetch(input, init))))
        : d.fetch(input, init);
    });
    await screen.findByTestId("agent-qa");
    expect(screen.getAllByTestId(/^agent-/).map((el) => [el.dataset.testid, el.dataset.modelMode])).toEqual([
      ["agent-qa", "follows"],
      ["agent-backend-auditor", "follows"],
      ["agent-quick-fix", "own"],
    ]);
    await waitFor(() => expect(held.length).toBe(1));
    held[0]();
    await waitFor(() => expect(daemon.requests.some((r) => r.path === "/routing" && r.query.learned === undefined)).toBe(true));
    const reads = daemon.requests.filter((r) => r.method === "GET" && ["/routing", "/profiles", "/agents/doctor"].includes(r.path));
    expect(reads.map((r) => [r.path, r.query.scope ?? null, r.query.learned ?? null, r.query.repo ?? null]).sort()).toEqual([
      ["/agents/doctor", "user", null, REPO],
      ["/profiles", null, null, null],
      ["/routing", "user", null, REPO],
      ["/routing", "user", "0", REPO],
    ]);
  });

  it("opens the drawer for a new agent, reads the page again after its save, and opens a fresh drawer next", async () => {
    setup();
    await screen.findByTestId("agent-qa");
    fireEvent.click(screen.getByRole("button", { name: "New agent" }));
    const drawer = await screen.findByTestId("agent-drawer");
    fireEvent.change(await within(drawer).findByRole("textbox", { name: "Name" }), { target: { value: "careful-dev" } });
    fireEvent.change(within(drawer).getByRole("textbox", { name: "What it's for" }), { target: { value: "Careful features" } });
    fireEvent.click(within(drawer).getByRole("button", { name: "Create" }));

    // The new row arrives with the result still up.
    await waitFor(() => expect(agent("careful-dev").dataset.custom).toBe("true"));
    expect(screen.getByTestId("agent-saved")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "New agent" }));
    expect(screen.getByRole("dialog", { name: "New agent" })).toBeTruthy();
    expect(screen.queryByTestId("agent-saved")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(within(agent("careful-dev")).getByRole("button", { name: "Edit careful-dev" }));
    expect(screen.getByRole("dialog", { name: "Edit careful-dev" })).toBeTruthy();
  });

  it("a provider that isn't connected is named under the page, and its Connect opens Settings › Providers", async () => {
    const daemon = new FakeDaemon(
      data({
        sessions: [{ id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: Date.now() / 1000, goal: "Ship it" }],
        workspaces: [root, worker],
        routingProfiles: profiles.map((p) => (p.provider === "codex" ? { ...p, installed: false, signed_in: false } : p)),
      }),
    );
    const { client, store, sync } = connectDaemon(daemon);
    localStorage.setItem(ONBOARDED_KEY, "1");
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    const pages = await screen.findByRole("group", { name: "Sidebar foot" });
    expect(within(pages).getByRole("button", { name: /^Open Account Usage/ })).toBeTruthy();
    expect(pages.className).toContain("flex-nowrap");
    fireEvent.click(within(pages).getByRole("button", { name: /^Open Account Usage/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Agents" }));
    const footer = await screen.findByTestId("policy");

    fireEvent.click(footer.querySelector<HTMLButtonElement>('[data-connect="codex"]')!);
    expect(await screen.findByRole("region", { name: "Settings" })).toBeTruthy();
    expect(within(pages).getByRole("button", { name: /^Open Account Usage/ }).getAttribute("aria-current")).toBe("page");
  });
});
