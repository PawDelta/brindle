/* What the Agents page works on, apart from React: who does a task (agents:
   how to work) and the models that can run it. It comes from GET /v1/routing:
   every profile with its kind (model, agent or pinned), model, provider,
   availability, cost and automatic check (lint_errors); and per agent its
   description, rules and the sizes where it keeps a model of its own
   (`agents[name].models`).

   In the person's words, a built-in model profile is a model ("Sonnet 5.5
   on Claude Code"); an agent is named. The word "profile" isn't shown. */

import type { PinOrders } from "../../api/client";
import type { RoutingDTO, RoutingModelOrderDTO, RoutingProfileDTO } from "../../api/schema";
import { FACTS } from "../../api/providers";

export const SIZES = ["light", "medium", "heavy", "advanced"] as const;
export type Size = (typeof SIZES)[number];

/* The kinds of work a model is picked for, as the Models table names them. */
export const KIND_INFO: Record<Size | "reviewer", { name: string; blurb: string }> = {
  light: { name: "Light", blurb: "Docs, renames, simple tests" },
  medium: { name: "Medium", blurb: "Features and bugfixes" },
  heavy: { name: "Heavy", blurb: "Architecture, broad refactors" },
  advanced: { name: "Advanced", blurb: "Long-running design and build" },
  reviewer: { name: "Reviews", blurb: "Checks each branch before merge" },
};

export const taskName = (size: string): string => KIND_INFO[size as Size]?.name ?? size.charAt(0).toUpperCase() + size.slice(1);

export type Cost = "low" | "medium" | "high";
export const COST_MARK: Record<string, string> = { low: "$", medium: "$$", high: "$$$", unknown: "?" };
export const COST_WORDS: Record<string, string> = { low: "low cost", medium: "medium cost", high: "high cost", unknown: "unknown cost" };

/* The providers in the order lists show them, by their product names. */
export const PROVIDER_ORDER = ["claude", "codex", "opencode", "antigravity", "native"];
const OWN_NAMES: Record<string, string> = { native: "Local models" };
export const productName = (provider: string): string => FACTS[provider]?.name ?? OWN_NAMES[provider] ?? provider;

/* Never offered for a kind of work: the engine's own helpers (by the role the engine gives each profile). */
const HELPERS = new Set(["helper", "supervisor"]);
const HELPER_PROVIDERS = new Set(["shell", "subagent"]);

/* The engine says which profiles are its own (built-in); any other is one of the person's custom agents. */
export const isCustom = (p: Pick<RoutingProfileDTO, "builtin">): boolean => !p.builtin;

/* A model as the engine names it to a person ("Claude Opus"); its id only when an older engine sends no name. */
export const displayOf = (p: Pick<RoutingProfileDTO, "display" | "model" | "name">): string => p.display ?? p.model ?? p.name;

/* Who made the model and the tool that runs it: "Anthropic · runs in Claude Code". */
export function madeBy(p: Pick<RoutingProfileDTO, "maker" | "tool">): string {
  return [p.maker, p.tool && `runs in ${p.tool}`].filter(Boolean).join(" · ");
}

/* A provider is connected when one of its profiles can run here: installed and signed in. */
export function connectedProviders(profiles: RoutingProfileDTO[]): Set<string> {
  return new Set(profiles.filter((p) => p.installed && p.signed_in).map((p) => p.provider));
}

/* Every provider the profiles run on, connected or not, in the lists' order. */
export function providersOf(profiles: RoutingProfileDTO[]): string[] {
  const seen = [...new Set(profiles.filter((p) => !HELPER_PROVIDERS.has(p.provider)).map((p) => p.provider))];
  const at = (p: string) => (PROVIDER_ORDER.indexOf(p) + 1 || 99);
  return seen.sort((a, b) => at(a) - at(b) || a.localeCompare(b));
}

/* What one entry of a kind's list is, and whether it can run here now. */
export interface Choice {
  /* What the engine is given: a profile name, or (the supervisor's) a provider. */
  id: string;
  /* How it reads: the model's display name, or the custom agent's name. */
  label: string;
  custom: boolean;
  provider: string;
  model: string | null;
  /* The model as the engine names it ("Claude Opus"), and "<maker> · runs in <tool>". */
  display: string;
  madeBy: string;
  effort: string | null;
  cost: string | null;
  /* What it's good at: the profile's own description. */
  good: string;
  ok: boolean;
  /* What stops it, and why in words, when it can't run. */
  blocker: Blocker | null;
  why: string;
  /* The automatic check's findings (profile lint): routing skips it until they're fixed. */
  problems: string[];
}

/* Why a profile can't run here, from its own flags (each profile carries its
   own sign-in: two on one provider can differ), or null when it can. */
export type Blocker = "problems" | "not_installed" | "signed_out" | "excluded" | "refused";

export function blockerOf(p: RoutingProfileDTO): Blocker | null {
  if ((p.lint_errors ?? []).length > 0) return "problems";
  if (!p.installed) return "not_installed";
  if (!p.signed_in) return "signed_out";
  if (p.excluded) return "excluded";
  if (p.allowed === false) return "refused";
  return null;
}

function whyOf(p: RoutingProfileDTO, blocker: Blocker | null, connected: Set<string>): string {
  const name = productName(p.provider);
  switch (blocker) {
    case "problems":
      return problemCount(p.lint_errors!.length);
    case "not_installed":
      return `${name} isn't connected`;
    case "signed_out":
      // Another of the provider's agents may be signed in under a different identity.
      return connected.has(p.provider) ? `${name} is signed out for it` : `${name} is signed out`;
    case "excluded":
      return `${name} is excluded from routing`;
    case "refused":
      return p.refusal ?? "your org doesn't allow it";
    default:
      return "";
  }
}

export function choiceOf(p: RoutingProfileDTO, connected: Set<string>, describe: Record<string, string> = {}): Choice {
  const blocker = blockerOf(p);
  return {
    id: p.name,
    label: isCustom(p) ? p.name : displayOf(p),
    custom: isCustom(p),
    provider: p.provider,
    model: p.model ?? null,
    display: displayOf(p),
    madeBy: madeBy(p),
    effort: p.effort ?? null,
    cost: p.cost_tier,
    good: describe[p.name] ?? "",
    ok: blocker === null,
    blocker,
    why: whyOf(p, blocker, connected),
    problems: p.lint_errors ?? [],
  };
}

/* A name in a list that no profile has any more. */
export const missingChoice = (id: string): Choice => ({ id, label: id, custom: true, provider: "", model: null, display: id, madeBy: "", effort: null, cost: null, good: "", ok: false, blocker: null, why: "no such agent here", problems: [] });

export const problemCount = (n: number): string => (n === 1 ? "1 problem" : `${n} problems`);

/* The profiles a kind's list offers: the built-in reviewers for the
   reviewer, the built-in developers for a size (one per model), and the
   person's custom agents that pin a model for any. An agent (how to work, no
   model of its own) is never a model to pick. One the org refuses never
   shows. */
export function offeredFor(kind: Size | "reviewer", profiles: RoutingProfileDTO[]): RoutingProfileDTO[] {
  const role = kind === "reviewer" ? "reviewer" : "developer";
  return profiles.filter((p) => {
    if (p.kind === "agent" || HELPERS.has(p.role ?? "") || HELPER_PROVIDERS.has(p.provider) || p.allowed === false) return false;
    return isCustom(p) || p.role === role;
  });
}

/* ---- Who does the work: the agents. ---- */

/* How an agent's model is chosen: by the job size, by the job size except
   some sizes where it keeps its own, or its own (every size, or a custom
   profile that pins a model). */
export type ModelMode = "follows" | "except" | "own";

export interface AgentRow {
  name: string;
  /* As the person reads it: "Backend auditor" for a built-in, its own name for theirs. */
  label: string;
  custom: boolean;
  description: string;
  rules: string[];
  role: string | null;
  /* An agent follows the job size where it has no own model; a pinned one runs its own profile's model. */
  pinned: boolean;
  /* The sizes where it keeps a model of its own. */
  models: Partial<Record<Size, RoutingModelOrderDTO>>;
  mode: ModelMode;
}

/* The built-ins in the order the page lists them; the person's own come
   after them, and the supervisor, which runs the session itself, last. */
const BUILTIN_ORDER = ["developer", "qa", "reviewer", "backend-auditor"];
const LAST = "supervisor";

/* A built-in agent's name in words: "backend-auditor" reads "Backend auditor", "qa" reads "QA". */
export function agentLabel(name: string): string {
  if (name === "qa") return "QA";
  const words = name.replace(/[-_.]+/g, " ").trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

function modeOf(models: Partial<Record<Size, RoutingModelOrderDTO>>, pinned: boolean): ModelMode {
  if (pinned) return "own";
  const own = SIZES.filter((s) => models[s]?.model);
  return own.length === 0 ? "follows" : own.length === SIZES.length ? "own" : "except";
}

/* Every agent GET /routing lists, and every custom profile of the
   person's that pins a model (it still runs as itself), in the page's order. */
export function agentRows(routing: RoutingDTO): AgentRow[] {
  const rows: AgentRow[] = [];
  for (const [name, a] of Object.entries(routing.agents ?? {})) {
    const models: Partial<Record<Size, RoutingModelOrderDTO>> = {};
    for (const s of SIZES) if (a.models?.[s]?.model) models[s] = a.models[s];
    rows.push({ name, label: a.builtin ? agentLabel(name) : name, custom: !a.builtin, description: a.description, rules: a.rules ?? [], role: a.role, pinned: false, models, mode: modeOf(models, false) });
  }
  for (const p of routing.profiles) {
    if (p.builtin || p.kind === "agent" || p.kind === "model" || rows.some((r) => r.name === p.name)) continue;
    rows.push({ name: p.name, label: p.name, custom: true, description: p.description ?? "", rules: p.rules ?? [], role: p.role ?? null, pinned: true, models: {}, mode: "own" });
  }
  const rank = (r: AgentRow) => (r.name === LAST ? 3 : r.custom ? 2 : BUILTIN_ORDER.includes(r.name) ? 0 : 1);
  const at = (r: AgentRow) => BUILTIN_ORDER.indexOf(r.name);
  return rows.sort((a, b) => rank(a) - rank(b) || at(a) - at(b) || a.name.localeCompare(b.name));
}

/* The agent's name as it is saved (its file's name). */
export const cleanName = (name: string): string => name.trim().toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^-+|-+$/g, "");

/* An agent's own saved pins for `sizes` in a user-scope read, null where it has none: what a change to them replaces. */
export function savedPins(routing: RoutingDTO, agent: string, sizes: readonly string[]): PinOrders {
  return Object.fromEntries(sizes.map((size) => {
    const [model, ...fallbacks] = routing.orders?.[size]?.saved.find((s) => s.setting === "agent_models" && s.agent === agent)?.order ?? [];
    return [size, model ? { model, fallbacks } : null];
  }));
}
