/* Agents (design/agents/agents-page-review.html): Brindle picks the model for
   each task, and the person changes that with a rule.

   - The Model learning banner: what their Brindle plan does.
   - Token use: each subscription against its reset, and when Brindle saves it.
   - Models: per job size and for reviews, what runs a new task, why, and the
     rule (Always use, if busy, Avoid), saved by PUT /v1/routing/rules/{size}
     with Undo.
   - Agents: who does the work, each with the model it's pinned to, if any.
   - A preference that can't be followed (GET /v1/agents/doctor) shows under
     its row: let Brindle choose, choose another model, or keep it.
   - "What's changed": for someone whose older settings were converted
     (RoutingDTO.migration), until they dismiss it.

   The page is the person's view (scope "user"): their settings and library,
   the same in every repo. The rows are read first, then what routing picks
   now (seconds), with the plan, forecast and preference issues. */

import { Fragment, useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import type { DaemonClient, PinOrders } from "../../api/client";
import type { AgentDoctorFindingDTO, RoutingDTO, RoutingPickDTO, RoutingRule } from "../../api/schema";
import { StateMark } from "../../components/StateMark";
import { PageHeader } from "../../components/PageHeader";
import { NO_REPO } from "../../components/RepoSelect";
import { button, card, h2, mono, notice, panel, quiet } from "../../components/ui";
import { useSessions } from "../../store/sessions";
import { AgentDrawer } from "./AgentDrawer";
import { SIZES, agentRows, choiceOf, connectedProviders, missingChoice, offeredFor, productName, providersOf, savedPins, taskName, type AgentRow, type Choice } from "./agents";
import { IssueCard, OutcomeRow, findingKey, impactOf, type Outcome } from "./Issues";
import { ModelsTable, TASKS, avoided, ruleSummary, type ModelRow } from "./ModelsTable";
import { link, message, modelLabel, withLinks } from "./shared";
import { PlanBanner, TokenUse } from "./Usage";

export interface AgentsScreenProps {
  client: DaemonClient;
  /* Where a link on the page goes: Settings › Providers ("Sign in"). */
  onNavigate?(to: "providers"): void;
}

/* How long the "saved · Undo" notice stays. */
const UNDO_MS = 4000;

interface Loaded {
  routing: RoutingDTO;
  /* null when the preference check failed. */
  findings: AgentDoctorFindingDTO[] | null;
}

/* What a person can do with a preference Brindle can't follow. */
type Choose = { kind: "auto" } | { kind: "replace"; model: string };

const roleName = (role: string | null): string => (role === "supervisor" ? "Supervises" : role === "reviewer" || role === "backend-auditor" ? "Reviews" : "Writes code");

/* The models each agent is pinned to, backups included, for a size's rule: a rule can't avoid one. */
function pinsFor(size: string, agents: AgentRow[]): Map<string, string> {
  const pins = new Map<string, string>();
  for (const a of agents) {
    if (size === "reviewer" ? a.name !== "reviewer" : a.name === "reviewer" || a.name === "supervisor") continue;
    for (const s of SIZES) {
      const own = size === "reviewer" || size === s ? a.models[s] : undefined;
      if (!own?.model) continue;
      // An unlocked reviewer order is the default reviewer's: its backups aren't pins.
      for (const id of [own.model, ...(size !== "reviewer" || own.locked ? (own.fallbacks ?? []) : [])]) pins.set(id, a.label);
    }
  }
  return pins;
}

/* A reviewer or supervisor pin held in the older review_profile /
   supervisor_profile settings: it is no saved per-size order, so it is
   changed through the role, not its sizes. */
function isConfigPin(routing: RoutingDTO, f: AgentDoctorFindingDTO): boolean {
  if (f.agent !== "reviewer" && f.agent !== "supervisor") return false;
  return !Object.values(routing.orders ?? {}).some((size) => size.saved.some((s) => s.setting === "agent_models" && s.agent === f.agent && s.order[0] === f.model));
}

/* The providers whose subscription can't run any of their models here. */
function excludedProviders(routing: RoutingDTO): Set<string> {
  const out = new Set(routing.exclude_providers.values);
  for (const provider of providersOf(routing.profiles)) {
    if (routing.profiles.filter((p) => p.provider === provider).every((p) => p.excluded || p.skip_reason || p.allowed === false)) out.add(provider);
  }
  return out;
}

export function AgentsScreen({ client, onNavigate }: AgentsScreenProps) {
  const { repos } = useSessions();
  /* A repo only gives the engine its org policy and what learning knows. */
  const repo = repos?.[0]?.repo_root ?? null;
  const [routing, setRouting] = useState<RoutingDTO | null>(null);
  /* The read with what routing picks now. */
  const [full, setFull] = useState<RoutingDTO | null>(null);
  const [findings, setFindings] = useState<AgentDoctorFindingDTO[]>([]);
  const [describe, setDescribe] = useState<Record<string, string>>({});
  const [loadError, setLoadError] = useState<string | null>(null);
  const [choicesError, setChoicesError] = useState<string | null>(null);
  const [doctorError, setDoctorError] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [outcome, setOutcome] = useState<Outcome | null>(null);
  const [toast, setToast] = useState<{ text: string; undo(): void } | null>(null);
  const [reopened, setReopened] = useState<Set<string>>(new Set());
  /* The drawer: a new agent (null) or the one being edited. Each opening is its own. */
  const [editing, setEditing] = useState<{ agent: string | null; n: number } | null>(null);
  const openings = useRef(0);
  const [fresh, setFresh] = useState<string | null>(null);
  const seq = useRef(0);

  const load = useCallback(async (): Promise<Loaded | null> => {
    if (!repo) return null;
    const mine = ++seq.current;
    try {
      const [r, ps] = await Promise.all([client.routing(repo, { scope: "user", learned: false }), client.profiles().catch(() => [])]);
      if (mine !== seq.current) return null;
      setRouting(r);
      setDescribe(Object.fromEntries(ps.map((p) => [p.name, p.description])));
      setLoadError(null);
    } catch (e) {
      if (mine === seq.current) setLoadError(message(e));
      return null;
    }
    /* Two reads that fail apart: without the preference check (an older engine
       has none) the models still show. */
    const [picked, doctor] = await Promise.allSettled([client.routing(repo, { scope: "user" }), client.agentsDoctor(repo, "user")]);
    if (mine !== seq.current) return null;
    if (picked.status === "rejected") {
      setChoicesError(message(picked.reason));
      return null;
    }
    setRouting(picked.value);
    setFull(picked.value);
    setChoicesError(null);
    if (doctor.status === "rejected") {
      setFindings([]);
      setDoctorError(message(doctor.reason));
      return { routing: picked.value, findings: null };
    }
    setFindings(doctor.value.findings);
    setDoctorError(null);
    return { routing: picked.value, findings: doctor.value.findings };
  }, [client, repo]);

  useEffect(() => {
    setRouting(null);
    setFull(null);
    setFindings([]);
    setDoctorError(null);
    setOutcome(null);
    setToast(null);
    setEditing(null);
    setSaveError(null);
    setBusy(false);
    void load();
  }, [load]);

  useEffect(() => {
    if (!toast) return;
    const id = window.setTimeout(() => setToast(null), UNDO_MS);
    return () => window.clearTimeout(id);
  }, [toast]);

  const profiles = routing?.profiles ?? [];
  const connected = connectedProviders(profiles);
  const byName = new Map(profiles.map((p) => [p.name, p]));
  const info = (id: string): Choice => {
    const p = byName.get(id);
    return p ? choiceOf(p, connected, describe) : missingChoice(id);
  };
  const label = (id: string) => modelLabel(info(id));
  const agents = routing ? agentRows(routing) : [];
  const frozen = !!routing?.policy?.applies && routing.policy.editable === false;
  const missing = providersOf(profiles).filter((p) => !connected.has(p) && p !== "native");

  /* The models a rule for this size may name, what runs now first. */
  const choicesFor = (size: string, pick: RoutingPickDTO): Choice[] => {
    const unavailable = new Set(pick.skipped.filter((s) => !avoided(s.reason)).map((s) => s.model));
    const offered = offeredFor(size === "reviewer" ? "reviewer" : "medium", profiles).map((p) => p.name);
    // What routing names may be an agent (a reviewer's fallback): that isn't a model to pick.
    const running = [pick.pick, pick.fallback].filter((x) => !!x && byName.get(x)?.kind !== "agent");
    const names = [...running, pick.rule.always, pick.rule.if_busy, ...offered].filter((x): x is string => !!x);
    return [...new Set(names)].map(info).filter((c) => c.ok && !unavailable.has(c.id));
  };
  /* An engine from before rules sends no picks, only the order saved for each size. A locked one is what a rule is now. */
  const savedPick = (size: string): RoutingPickDTO | undefined => {
    const saved = full?.kinds?.[size];
    if (!saved?.model) return undefined;
    const [next, ...then] = saved.fallbacks ?? [];
    const rule: RoutingRule = saved.locked ? { always: saved.model, ...(next ? { if_busy: next, then } : {}) } : {};
    return { pick: saved.model, fallback: next ?? null, rule, skipped: [], source: saved.locked ? "rule" : "table" };
  };
  const modelRows: ModelRow[] = TASKS.flatMap((t) => {
    const pick = full && (full.sizes ? full.sizes[t.key] : savedPick(t.key));
    return pick ? [{ size: t.key, pick, choices: choicesFor(t.key, pick), pins: pinsFor(t.key, agents) }] : [];
  });
  /* With one provider that can run, there is no backup elsewhere to warn about. */
  const singleProvider = new Set(modelRows.flatMap((r) => r.choices.map((c) => c.provider))).size <= 1;
  const forecast = full?.forecast ?? [];
  const excluded = full ? excludedProviders(full) : new Set<string>();
  const saving = new Set((full?.saving ?? []).filter((p) => !excluded.has(p)));

  /* One change at a time; what stops it shows at the top of the page. */
  const write = async (work: () => Promise<void>) => {
    setBusy(true);
    setSaveError(null);
    try {
      await work();
    } catch (e) {
      setSaveError(message(e));
    } finally {
      setBusy(false);
    }
  };

  /* Saves a size's rule; resolves to what stopped it, or null. */
  const saveRule = async (size: string, rule: RoutingRule, base: RoutingRule): Promise<string | null> => {
    if (!repo) return null;
    setBusy(true);
    setSaveError(null);
    setToast(null);
    try {
      const { previous, was } = await client.putRoutingRule(repo, size, rule, "user", base);
      setOutcome(null);
      // The reload can take seconds: the time to Undo starts once the row shows the new rule.
      await load();
      setToast({
        text: `${taskName(size)}: ${ruleSummary(rule, info)} · saved`,
        undo: () => void write(async () => {
          // Refused over a newer change: either way the row then shows what is saved.
          try {
            await client.putRoutingRule(repo, size, previous ?? null, "user", rule, was);
            setToast(null);
          } finally {
            await load();
          }
        }),
      });
      return null;
    } catch (e) {
      void load();
      return message(e);
    } finally {
      setBusy(false);
    }
  };

  const who = (agent: string) => agents.find((a) => a.name === agent)?.label ?? agent;

  /* Writes what replaces a preference that can't be followed, and returns how to put it back.
     Works from `full`, read with the issues: `routing` can be newer, and name a pin the issue isn't about. */
  const replacePreference = async (f: AgentDoctorFindingDTO, choose: Choose): Promise<() => Promise<void>> => {
    const root = repo!;
    if (!f.agent) {
      const size = f.sizes[0];
      // An empty rule, not null: a null only drops this scope's override.
      const next: RoutingRule = choose.kind === "auto" ? {} : { always: choose.model };
      const { previous, was } = await client.putRoutingRule(root, size, next, "user", full?.sizes?.[size]?.rule);
      return async () => void (await client.putRoutingRule(root, size, previous ?? null, "user", next, was));
    }
    const agent = f.agent;
    const pinned = full?.agents?.[agent]?.models ?? {};
    if (isConfigPin(full!, f)) {
      if (choose.kind === "replace") {
        const [was, now] = [f.model, choose.model].map((model) => ({ [agent]: { [agent]: { model } } }));
        await client.putRouting({ repo: root, scope: "user", kinds: { [agent]: { model: choose.model } }, base: was });
        return async () => void (await client.putRouting({ repo: root, scope: "user", kinds: { [agent]: { model: f.model } }, base: now, undo: true }));
      }
      const fallbacks = full!.kinds?.[agent]?.fallbacks ?? [];
      const locked = !!full!.kinds?.[agent]?.locked;
      // A null under the role's own name clears the whole pin, the older setting with it.
      const none: PinOrders = Object.fromEntries([...SIZES, agent].map((s) => [s, null]));
      await client.putRouting({ repo: root, scope: "user", agents: { [agent]: { models: { [agent]: null } } }, base: { [agent]: { ...savedPins(full!, agent, SIZES), [agent]: { model: f.model } } } });
      // The engine can't write review_profile anew, so Undo pins the reviewer on every size instead.
      const back = agent === "supervisor"
        ? { kinds: { supervisor: { model: f.model, fallbacks, locked } } }
        : { agents: { [agent]: { models: Object.fromEntries(SIZES.map((s) => [s, { model: f.model, fallbacks }])) } } };
      return async () => void (await client.putRouting({ repo: root, scope: "user", ...back, base: { [agent]: none }, undo: true }));
    }
    // A reviewer's and supervisor's finding names the role; the pin is kept per size.
    const sizes = SIZES.filter((s) => f.sizes.includes(s) || (f.sizes.includes(agent) && pinned[s]?.model === f.model));
    // The issue's own model: a pin saved while the page loaded is newer, and the daemon then refuses the change.
    const saved = savedPins(full!, agent, sizes);
    const before: PinOrders = Object.fromEntries(sizes.map((s) => [s, { fallbacks: [], ...saved[s], model: f.model }]));
    const after = Object.fromEntries(sizes.map((s) => [s, choose.kind === "auto" ? null : { model: choose.model, fallbacks: [] }]));
    await client.putRouting({ repo: root, scope: "user", agents: { [agent]: { models: after } }, base: { [agent]: before } });
    return async () => void (await client.putRouting({ repo: root, scope: "user", agents: { [agent]: { models: before } }, base: { [agent]: after }, undo: true }));
  };

  const resolve = (f: AgentDoctorFindingDTO, choose: Choose) =>
    write(async () => {
      setOutcome(null);
      setToast(null);
      const putBack = await replacePreference(f, choose).catch(async (e: unknown) => {
        await load();
        throw e;
      });
      const now = await load();
      if (!now) return;
      // With no preference check, the write stands: still offer its Undo.
      if (now.findings?.some((x) => findingKey(x) === findingKey(f))) {
        setSaveError("The preference is still there: it's also set in your Brindle config.");
        return;
      }
      const owner = f.agent ? who(f.agent) : `${taskName(f.sizes[0])} tasks`;
      const picked = f.sizes.filter((s) => now.routing.sizes?.[s]);
      const waiting = choose.kind === "auto" ? picked.filter((s) => !now.routing.sizes![s].pick) : [];
      const result =
        choose.kind === "replace"
          ? `Now using ${label(choose.model)}.`
          : [f.agent ? "Pin cleared." : "Rule removed.", ...picked.map((s) => `${taskName(s)} tasks now use ${label(now.routing.sizes![s].pick!)}.`)].join(" ");
      setOutcome({
        agent: f.agent,
        size: f.sizes[0],
        state: waiting.length > 0 ? "waiting" : "resolved",
        text:
          waiting.length > 0
            ? `${owner} · Preference removed. Still waiting for an eligible model for ${waiting.map(taskName).join(", ")}. Connect a provider or review task rules.`
            : `✓ Resolved · ${owner}. ${result}`,
        undo: () => void write(async () => {
          try {
            await putBack();
            setOutcome(null);
          } finally {
            await load();
          }
        }),
      });
    });

  const keep = (f: AgentDoctorFindingDTO) =>
    write(async () => {
      const got = await client.acknowledgeAgentsDoctor(repo!, f, "user");
      setFindings(got.findings);
      setReopened((set) => new Set([...set].filter((k) => k !== findingKey(f))));
      setOutcome({ agent: f.agent, size: f.sizes[0], state: "acknowledged", text: `Preference kept. ${impactOf(f, label)}` });
    });

  const dismissNotice = () =>
    write(async () => {
      setToast(null);
      await client.dismissRoutingMigration();
      await load();
      setToast({
        text: "Notice dismissed · saved",
        undo: () => void write(async () => {
          await client.dismissRoutingMigration(false);
          setToast(null);
          await load();
        }),
      });
    });

  const issueCard = (f: AgentDoctorFindingDTO) => {
    const key = findingKey(f);
    return (
      <IssueCard
        key={`${key}:${reopened.has(key)}`}
        finding={f}
        who={f.agent ? who(f.agent) : ""}
        label={label}
        kept={f.acknowledged && !reopened.has(key)}
        reopened={reopened.has(key)}
        busy={busy || frozen}
        onAuto={() => void resolve(f, { kind: "auto" })}
        onReplace={(model) => void resolve(f, { kind: "replace", model })}
        onKeep={() => void keep(f)}
        onRevisit={() => {
          setOutcome(null);
          setReopened((set) => new Set(set).add(key));
        }}
      />
    );
  };

  /* What goes under a row: how its preference was just resolved, then what still can't be followed. */
  const under = (mine: (at: { agent: string | null; size: string }) => boolean): ReactNode => {
    const cards = findings.filter((f) => mine({ agent: f.agent, size: f.sizes[0] }));
    const done = outcome && mine(outcome) ? outcome : null;
    if (cards.length === 0 && !done) return null;
    return (
      <div className="flex flex-col gap-1">
        {done && <OutcomeRow outcome={done} busy={busy} />}
        {cards.map(issueCard)}
      </div>
    );
  };

  /* Always a new opening: after a save only the result is up, and the same button opens the drawer again. */
  const open = (agent: string | null) => setEditing({ agent, n: ++openings.current });

  /* The models an agent is pinned to, and what that means now. */
  const pinLine = (a: AgentRow) => {
    const by = new Map<string, string[]>();
    if (a.pinned) by.set(a.name, []);
    else for (const s of SIZES) if (a.models[s]?.model) by.set(a.models[s]!.model!, [...(by.get(a.models[s]!.model!) ?? []), taskName(s)]);
    if (by.size === 0) return null;
    const names = [...by].map(([id, sizes]) => {
      const name = a.pinned ? info(id).display : label(id);
      return sizes.length === 0 || sizes.length === SIZES.length ? name : `${name} (${sizes.join(", ")})`;
    });
    const stuck = findings.find((f) => f.agent === a.name);
    const running = [...by.keys()].some((id) => saving.has(info(id).provider));
    return (
      <>
        <span className="block text-xs text-ink-2" data-pin={[...by.keys()].join(" ")}>
          Pinned model · {names.join(", ")}
        </span>
        {stuck ? (
          <span className="block text-xs text-ink" data-pin-state="blocked">
            <StateMark mark="stopped" label="Unavailable" className="mr-1.5" />
            {stuck.reason} · {stuck.sizes.map((s) => `${taskName(s)} → ${stuck.fallback[s] ? label(stuck.fallback[s]!) : "wait"}`).join(", ")}
          </span>
        ) : (
          running && (
            <span className="block text-xs text-ink-3" data-pin-state="running-low">
              Pin stays active and may use up this plan before reset.
            </span>
          )
        )}
      </>
    );
  };

  const orphans = under((at) => !!at.agent && !agents.some((a) => a.name === at.agent));

  return (
    <section className="flex flex-col" aria-label="Agents">
      <div className="pb-s2">
        <PageHeader title="Agents" lede="Brindle chooses the model for each task. Add a rule to change that.">
          {routing && (
            <button type="button" className={button} aria-haspopup="dialog" data-new-agent onClick={() => open(null)}>
              New agent
            </button>
          )}
        </PageHeader>
      </div>

      {repos && repos.length === 0 && <p className="text-ink-3">{NO_REPO}</p>}
      {loadError && (
        <div role="alert" className={`${notice} flex items-center justify-between gap-s2`}>
          <span>Could not load agents: {loadError}</span>
          <button type="button" className={button} onClick={() => void load()}>
            Try again
          </button>
        </div>
      )}
      {repo && !routing && !loadError && <p className="text-ink-3">Loading…</p>}
      {saveError && (
        <p role="alert" className={`${notice} mb-s1`}>
          Could not save: {withLinks(saveError)}
        </p>
      )}

      {full?.plan_status && <PlanBanner status={full.plan_status} />}
      {routing?.migration && (
        <section className={`${notice} mb-s2 mt-s1 flex flex-wrap items-center gap-s1`} aria-label="What’s changed" data-testid="migration">
          <b>What’s changed</b>
          <span className="min-w-0 flex-[1_1_220px] text-[13px] text-ink-2">
            Brindle now selects models automatically. Your existing pins stay in place, and a size you locked uses only its own models until you save a new rule for it. Review the Models table if you want to add a rule. No action is required.
          </span>
          <button type="button" className={quiet} disabled={busy} onClick={() => void dismissNotice()}>
            Dismiss
          </button>
        </section>
      )}
      {full && <TokenUse forecast={forecast} excluded={excluded} saving={saving} />}
      {choicesError ? (
        <div role="alert" className={`${notice} flex items-center justify-between gap-s2`}>
          <span>Could not load model choices: {withLinks(choicesError)}</span>
          <button type="button" className={button} onClick={() => void load()}>
            Try again
          </button>
        </div>
      ) : (
        routing && !full && <p className="text-ink-3">Loading model choices…</p>
      )}
      {doctorError && (
        <div role="alert" className={`${notice} flex items-center justify-between gap-s2`} data-testid="preferences-unchecked">
          <span>Could not check your preferences: {withLinks(doctorError)}</span>
          <button type="button" className={button} onClick={() => void load()}>
            Try again
          </button>
        </div>
      )}
      {full && !full.sizes && (
        <p className={`${notice} mb-s1 text-sm`} data-testid="models-unavailable">
          {modelRows.length > 0
            ? "This Brindle engine is older than the app, so these are its saved models. Update the engine to change them here."
            : "This Brindle engine can’t list the models here. Update the engine to see them."}
        </p>
      )}
      {modelRows.length > 0 && <ModelsTable rows={modelRows} info={info} frozen={frozen || !full?.sizes} singleProvider={singleProvider} onSave={saveRule} feedback={(size) => under((at) => !at.agent && at.size === size)} />}

      {routing && (
        <section className={`${card} mt-1 pt-3.5`} aria-labelledby="agents-title">
          <h2 id="agents-title" className={h2}>
            Agents
          </h2>
          <p className="pb-s1 text-sm text-ink-2">Who does the work, and how. Agent pins take priority over task preferences when allowed.</p>
          {editing && (
            <AgentDrawer
              key={editing.n}
              client={client}
              repo={repo!}
              agent={editing.agent}
              onClose={() => setEditing(null)}
              onSaved={(name) => {
                setFresh(name);
                void load();
              }}
            />
          )}
          <table className="w-full border-collapse text-left text-[13px]" aria-label="Agents">
            <thead>
              <tr className="text-xs font-medium uppercase tracking-wider text-ink-3">
                <th className="w-[13rem] py-1 font-medium">Agent</th>
                <th className="py-1 font-medium">What it does</th>
                <th className="py-1 font-medium max-sm:hidden">Role</th>
                <th>
                  <span className="sr-only">Edit</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {agents.map((a) => {
                const feedback = under((at) => at.agent === a.name);
                return (
                  <Fragment key={a.name}>
                    <tr className="border-t border-line align-top" data-testid={`agent-${a.name}`} data-model-mode={a.mode} data-custom={a.custom || undefined} data-fresh={fresh === a.name || undefined}>
                      <td className="py-2.5 pr-s2">
                        <span className={`font-medium ${a.custom ? mono : "text-sm"}`}>{a.label}</span>
                        <span className="ml-1.5 rounded-sm border border-line px-[5px] text-[11px] leading-[15px] text-ink-3">{a.custom ? "yours" : "built-in"}</span>
                        {pinLine(a)}
                      </td>
                      <td className="py-2.5 pr-s2 text-ink-2">{a.description}</td>
                      <td className="py-2.5 pr-s2 text-ink-3 max-sm:hidden">{roleName(a.role)}</td>
                      <td className="py-2.5 text-right">
                        <button type="button" className={quiet} aria-label={`Edit ${a.label}`} aria-haspopup="dialog" disabled={frozen && !a.custom} onClick={() => open(a.name)}>
                          Edit
                        </button>
                      </td>
                    </tr>
                    {feedback && (
                      <tr>
                        <td colSpan={4} className="pb-2.5">
                          {feedback}
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
          {orphans}
        </section>
      )}

      {routing && (routing.policy?.applies || missing.length > 0) && (
        <p className="mt-1.5 flex flex-wrap items-center gap-1.5 border-t border-line pt-2.5 text-xs text-ink-3" data-testid="policy">
          {routing.policy?.applies && <span>Your org's policy applies: models it doesn't allow aren't offered.{frozen && ` Nothing here can change now: ${routing.policy.reason ?? "the policy couldn't be read"}.`}</span>}
          {missing.map((p) => (
            <span key={p} className="flex items-center gap-1" data-missing={p}>
              {productName(p)} isn't connected.
              <button type="button" className={link} data-connect={p} onClick={() => onNavigate?.("providers")}>
                Connect it in Settings › Providers
              </button>
            </span>
          ))}
        </p>
      )}

      {toast && (
        <div role="status" className={`${panel} fixed bottom-4 left-1/2 z-30 flex -translate-x-1/2 items-center gap-s2 px-s2 py-s1 text-sm shadow-lg`} data-testid="saved">
          {toast.text}
          <button type="button" className={button} disabled={busy} onClick={toast.undo}>
            Undo
          </button>
        </div>
      )}
    </section>
  );
}
