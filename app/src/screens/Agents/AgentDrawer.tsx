/* The agent drawer (design/agents/agents-page-review.html): a new agent, one
   of the person's own, or one that can't be changed here (built-in, team or
   organization), shown read-only with why.

   - A model shows only for an existing agent that keeps one. Clearing it takes
     effect on Save.
   - A personal agent can be removed. Undo takes back a save or a removal by
     publishing the replaced file again.
   - A personal agent can be imported from and exported as Markdown. A file
     that isn't applied (or is invalid) holds Save until corrected or discarded.
   - Saving reviews the definition. A pass is confirmed, a warning or block
     says what to correct and keeps the draft, and Enterprise links the audit
     record. Wording suggestions are optional and never block Save. */

import { useEffect, useRef, useState } from "react";
import type { AgentDefinition, DaemonClient, DefinitionAudit, DefinitionDisposition, DefinitionRead, DefinitionResult, DefinitionSuggestion, PinOrders, RulePackInfo } from "../../api/client";
import type { RoutingDTO } from "../../api/schema";
import { plain } from "../../api/wording";
import { Sheet } from "../../components/Sheet";
import { button, danger, main, mono, notice as alert, quiet, softCheck, softField } from "../../components/ui";
import { KIND_INFO, SIZES, agentLabel, choiceOf, cleanName, connectedProviders, missingChoice, savedPins, type Choice, type Size } from "./agents";

export interface AgentDrawerProps {
  client: DaemonClient;
  repo: string;
  /* null: a new agent. */
  agent: string | null;
  onClose(): void;
  /* Something was written: the page reads it again. The drawer stays up with the result. */
  onSaved(name: string): void;
}

/* Rules every profile in the repo gets anyway: never one to tick. */
const AUTOMATIC_RULES = ["learned"];

const ROLES = [
  { id: "developer", label: "Writes code" },
  { id: "reviewer", label: "Reviews" },
] as const;

const FIELD_NAMES: Record<string, string> = { name: "Name", description: "What it's for", role: "Role", instructions: "Instructions", model: "Pinned model" };

const SAMPLE = "---\nname: release-notes\nextends: developer\ndescription: Writes release notes\n---\nSummarize what changed.";

const message = (e: unknown) => plain(e instanceof Error ? e.message : String(e));

const emptyDefinition: AgentDefinition = { name: "", description: "", role: "developer", instructions: "", model: null };

/* The sizes an agent keeps its own model for (agent_models). */
type SizePins = Partial<Record<Size, { model: string; fallbacks: string[] }>>;

interface Loaded {
  routing: RoutingDTO;
  rules: RulePackInfo[];
  builtin: boolean;
  /* A personal agent's saved file; null for a new or a built-in one. */
  saved: DefinitionRead | null;
  savedRules: string[];
  pins: SizePins;
}

interface Done {
  name: string;
  /* null: a removal, or only a model pin was written, so nothing was reviewed. */
  result: DefinitionResult | null;
  removed?: boolean;
  /* Takes back what was written. */
  undo: (() => Promise<unknown>) | null;
  undone?: boolean;
}

const BUILTIN = "This is one of brindle's built-in agents, so it can't be changed here.";

/* A suggestion's sentence, where the engine says it is, or null once the text has moved on. */
function locate(value: string, s: DefinitionSuggestion): { before: string; after: string } | null {
  const chars = Array.from(value);
  const end = s.start + Array.from(s.sentence).length;
  if (chars.slice(s.start, end).join("") !== s.sentence) return null;
  return { before: chars.slice(0, s.start).join(""), after: chars.slice(end).join("") };
}

export function AgentDrawer({ client, repo, agent, onClose, onSaved }: AgentDrawerProps) {
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [draft, setDraft] = useState<AgentDefinition>(emptyDefinition);
  const [rules, setRules] = useState<string[]>([]);
  const [cleared, setCleared] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  /* A check that didn't save: what it said, for this draft only. */
  const [review, setReview] = useState<DefinitionResult | null>(null);
  const [done, setDone] = useState<Done | null>(null);

  const [markdown, setMarkdown] = useState("");
  const [file, setFile] = useState<{ state: "idle" | "pending" } | { state: "invalid"; why: string } | { state: "applied"; from: AgentDefinition }>({ state: "idle" });
  /* The draft came from a file: the save is an import or an update. */
  const [imported, setImported] = useState(false);
  const reads = useRef(0);

  const [suggestions, setSuggestions] = useState<DefinitionSuggestion[]>([]);
  const [ignored, setIgnored] = useState<string[]>([]);
  const [dispositions, setDispositions] = useState<Record<string, DefinitionDisposition>>({});
  const asked = useRef(0);
  const areas = { description: useRef<HTMLInputElement>(null), instructions: useRef<HTMLTextAreaElement>(null) };
  /* Changes to the draft so far: an answer about an earlier draft is dropped. */
  const edits = useRef(0);
  /* The version this drawer's first save replaced: what Undo restores, even after saving again. */
  const replaced = useRef<string | null>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  /* What opened the drawer gets focus back when it goes. */
  const [opener] = useState(() => document.activeElement as HTMLElement | null);

  /* Advice is optional: a failed read just shows none, and only the newest answer counts. */
  const advise = (definition: AgentDefinition) => {
    const mine = ++asked.current;
    client.definitionSuggestions(repo, { ...definition, name: cleanName(definition.name) || "draft" }).then(
      (r) => mine === asked.current && setSuggestions(r.suggestions),
      () => mine === asked.current && setSuggestions([]),
    );
  };

  useEffect(() => {
    let live = true;
    void (async () => {
      const [routing, packs] = await Promise.all([client.routing(repo, { scope: "user", learned: false }), client.rulePacks(repo).catch(() => [])]);
      const row = routing.profiles.find((p) => p.name === agent);
      const builtin = agent !== null && (routing.agents?.[agent]?.builtin ?? row?.builtin ?? false);
      const saved = agent !== null && !builtin ? await client.definition(repo, agent) : null;
      if (!live) return;
      const pins: SizePins = {};
      for (const s of SIZES) {
        const own = agent === null ? undefined : routing.agents?.[agent]?.models?.[s];
        if (own?.model) pins[s] = { model: own.model, fallbacks: own.fallbacks ?? [] };
      }
      const savedRules = saved?.rules ?? [];
      const description = agent === null ? "" : (routing.agents?.[agent]?.description ?? row?.description ?? "");
      const definition = saved?.definition ?? { ...emptyDefinition, name: agent ?? "", description, role: row?.role === "reviewer" || routing.agents?.[agent ?? ""]?.role === "reviewer" ? "reviewer" : "developer" };
      setLoaded({ routing, rules: packs, builtin, saved, savedRules, pins });
      setDraft(definition);
      setRules(savedRules);
      setIgnored(saved?.ignored ?? []);
      if (saved && !saved.protected) advise(saved.definition);
    })().catch((e: unknown) => live && setError(message(e)));
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [client, repo, agent]);

  const change = (patch: Partial<AgentDefinition>) => {
    edits.current++;
    setDraft((d) => ({ ...d, ...patch }));
    setReview(null);
  };

  const builtin = !!loaded?.builtin;
  /* Why this agent can't be changed here; its size pins still can. */
  const locked = builtin ? BUILTIN : (loaded?.saved?.protected ?? null);
  const profiles = loaded?.routing.profiles ?? [];
  const connected = connectedProviders(profiles);
  const modelChoice = (id: string): Choice => {
    const row = profiles.find((p) => p.name === id) ?? profiles.find((p) => p.model === id);
    return row ? choiceOf(row, connected) : missingChoice(id);
  };
  const savedModel = loaded?.saved?.definition.model ?? null;
  const ownRow = profiles.find((p) => p.name === agent);
  /* The file's own pin as the draft has it; only an existing agent shows one. */
  const filePin = agent === null ? null : draft.model;
  /* The saved file's model is the agent's row's, under the id the row knows it by. */
  const fileChoice = !filePin ? null : filePin === savedModel && ownRow ? choiceOf(ownRow, connected) : modelChoice(filePin);
  const sizePins = SIZES.filter((s) => loaded?.pins[s]);
  const pinned = !!filePin || !!savedModel || sizePins.length > 0;
  const clearing = cleared || (!!savedModel && !filePin);
  const canClear = !locked || (!savedModel && sizePins.length > 0);
  const optional = (loaded?.rules ?? []).filter((r) => !AUTOMATIC_RULES.includes(r.name));
  const name = agent ?? cleanName(draft.name);
  const problem = !loaded || locked ? null : !name ? "Give it a name." : !draft.description.trim() ? "Say what it's for." : agent === null && profiles.some((p) => p.name === name) ? `There's already an agent called ${name}.` : null;
  const pending = file.state === "pending" || file.state === "invalid";
  const warned = review?.verdict === "warn" && review.overridable;
  const title = agent === null ? "New agent" : builtin ? agentLabel(agent) : agent;

  const putPins = (models: PinOrders, base: PinOrders, undo?: true) => client.putRouting({ repo, scope: "user", agents: { [name]: { models } }, base: { [name]: base }, undo });

  /* Publishes the file a save or removal replaced, if nothing has changed since. */
  const restore = async (definition: AgentDefinition, previous: string, expected_version: string | null) => {
    const restored = await client.saveDefinition({ repo, definition, rules: [], accept_warning: false, dispositions: [], expected_version, source: expected_version === null ? "create" : "edit", restore: previous });
    if (!restored.saved) throw new Error(restored.guidance ?? "This change couldn't be undone.");
  };

  const close = () => {
    opener?.focus();
    onClose();
  };

  const finish = (result: Done) => {
    /* A removed agent's row goes, so the New agent button takes the focus. */
    (result.removed ? document.querySelector<HTMLElement>("[data-new-agent]") : opener)?.focus();
    setDone(result);
    onSaved(result.name);
  };

  const save = async () => {
    if (!loaded) return;
    setBusy(true);
    setError(null);
    setReview(null);
    const sent = edits.current;
    let written = false;
    try {
      let result: DefinitionResult | null = null;
      const definition = { ...draft, name, description: draft.description.trim() };
      if (!locked) {
        const source = agent === null ? (imported ? "import" : "create") : imported ? "update" : "edit";
        result = await client.saveDefinition({ repo, definition, rules, accept_warning: warned, dispositions: Object.values(dispositions), expected_version: loaded.saved?.version ?? null, source });
        if (!result.saved) {
          if (edits.current === sent) setReview(result);
          return;
        }
        written = true;
        replaced.current ??= result.previous;
        // If the pin write below fails, saving again replaces this version, not the one opened.
        if (loaded.saved && result.version) setLoaded({ ...loaded, saved: { ...loaded.saved, version: result.version } });
      }
      const previous = loaded.pins as PinOrders;
      const none: PinOrders = Object.fromEntries(sizePins.map((s) => [s, null]));
      const seen = savedPins(loaded.routing, name, sizePins);
      // A role's pin with no order saved for the size is its older one, kept under the role's name.
      const older = name === "reviewer" || name === "supervisor" ? sizePins.find((s) => !seen[s]) : undefined;
      if (older) seen[name] = { model: loaded.pins[older]!.model };
      const unpinned = Object.fromEntries(Object.keys(seen).map((k) => [k, null]));
      let repin = cleared && sizePins.length > 0 ? () => putPins(previous, unpinned, true) : null;
      const version = result?.version;
      const original = replaced.current;
      // Only an agent this drawer created is removed to take it back.
      const revert = !version ? null : !loaded.saved ? () => client.removeDefinition(repo, name, version) : original ? () => restore(definition, original, version) : null;
      if (repin) await putPins(none, seen);
      // The size pins go first, and only once: if restoring the file then fails, Undo again does just that.
      // A file changed since is refused before the pins are touched, so Undo doesn't stop halfway.
      const undo =
        repin || revert
          ? async () => {
              if (repin && revert && (await client.definition(repo, name)).version !== version)
                throw new Error("This agent changed since you saved it, so nothing was undone.");
              await repin?.();
              repin = null;
              await revert?.();
            }
          : null;
      finish({ name, result, undo });
    } catch (e) {
      setError(message(e));
      if (written) onSaved(name);
    } finally {
      setBusy(false);
    }
  };

  /* The first review asks: the answer is remembered, then the same draft is saved. */
  const answerReview = async (definition_review: "on" | "off") => {
    setBusy(true);
    setError(null);
    try {
      await client.patchUserSettings({ definition_review });
    } catch (e) {
      setError(message(e));
      setBusy(false);
      return;
    }
    await save();
  };

  const remove = async () => {
    const saved = loaded?.saved;
    if (!saved) return;
    setBusy(true);
    setError(null);
    try {
      const { previous } = await client.removeDefinition(repo, name, saved.version);
      finish({ name, result: null, removed: true, undo: () => restore(saved.definition, previous, null) });
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  };

  const discard = () => {
    reads.current++;
    setMarkdown("");
    setFile({ state: "idle" });
    if (fileInput.current) fileInput.current.value = "";
  };

  const apply = async () => {
    const mine = ++reads.current;
    const sent = edits.current;
    setFile({ state: "pending" });
    try {
      const { draft: next } = await client.previewDefinition(repo, markdown, agent ?? undefined);
      // A file compared with an earlier draft stays pending, to apply again.
      if (mine !== reads.current || sent !== edits.current) return;
      setFile({ state: "applied", from: draft });
      // A file that names no model keeps none: a pin it drops is cleared on Save.
      change(next);
      if (next.model) setCleared(false);
      setImported(true);
      advise(next);
    } catch (e) {
      if (mine === reads.current) setFile({ state: "invalid", why: message(e) });
    }
  };

  const chooseFile = async (chosen: File | undefined) => {
    if (!chosen) return;
    const mine = ++reads.current;
    setFile({ state: "pending" });
    setMarkdown("");
    try {
      const text = await chosen.text();
      if (mine === reads.current) setMarkdown(text);
    } catch {
      if (mine === reads.current) setFile({ state: "invalid", why: "Could not read the file. Paste the definition below." });
    }
  };

  const exported = async (download: boolean) => {
    setError(null);
    const mine = download ? 0 : ++reads.current;
    try {
      const { markdown: text } = await client.exportDefinition(repo, { ...draft, name });
      // Text pasted or a file chosen since stays.
      if (!download) return void (mine === reads.current && setMarkdown(text));
      const link = document.createElement("a");
      link.href = URL.createObjectURL(new Blob([text], { type: "text/markdown" }));
      link.download = `${name}.md`;
      link.click();
      URL.revokeObjectURL(link.href);
    } catch (e) {
      setError(message(e));
    }
  };

  const shown = suggestions.filter((s) => !ignored.includes(s.key) && locate(draft[s.field], s));
  const hidden = suggestions.filter((s) => ignored.includes(s.key));
  const decide = (s: DefinitionSuggestion, choice: DefinitionDisposition["choice"]) => setDispositions((d) => ({ ...d, [s.key]: { field: s.field, category: s.category, key: s.key, choice } }));
  const accept = (s: DefinitionSuggestion) => {
    const at = locate(draft[s.field], s);
    if (!at) return;
    const next = { ...draft, [s.field]: at.before + s.replacement + at.after };
    decide(s, "accept");
    change(next);
    setSuggestions([]);
    advise(next);
  };
  const select = (s: DefinitionSuggestion) => {
    const at = locate(draft[s.field], s);
    const area = areas[s.field].current;
    if (!at || !area) return;
    decide(s, "edit");
    area.focus();
    area.setSelectionRange(at.before.length, at.before.length + s.sentence.length);
  };

  if (done) return <Saved done={done} client={client} repo={repo} busy={busy} error={error} onClose={close} onUndo={async () => {
    if (!done.undo) return;
    setBusy(true);
    setError(null);
    try {
      await done.undo();
      setDone({ ...done, undo: null, undone: true });
      onSaved(done.name);
    } catch (e) {
      setError(message(e));
    } finally {
      setBusy(false);
    }
  }} />;

  const hint = "text-xs text-ink-3";
  const key = "text-[13px] font-medium";
  const diff = file.state === "applied" ? (Object.keys(FIELD_NAMES) as (keyof AgentDefinition)[]).filter((f) => file.from[f] !== draft[f]) : [];

  const fileSection = loaded && !locked && (
    <details className="flex flex-col gap-s1" data-testid="markdown" data-state={file.state}>
      <summary className={`${key} cursor-pointer`}>{agent === null ? "Import from Markdown" : "Update or export Markdown"}</summary>
      <div className="flex flex-col gap-s1 pt-s1">
        <label className="flex flex-col gap-[5px]">
          <span className={hint}>Choose a .md file or paste a definition below</span>
          <input ref={fileInput} type="file" accept=".md,text/markdown" aria-label="Markdown file" onChange={(e) => void chooseFile(e.target.files?.[0])} />
        </label>
        <textarea
          className={`${softField} ${mono} min-h-[92px] resize-y`}
          aria-label="Agent definition in Markdown"
          value={markdown}
          placeholder={SAMPLE}
          onChange={(e) => {
            reads.current++;
            setMarkdown(e.target.value);
            setFile({ state: e.target.value ? "pending" : "idle" });
          }}
        />
        <div className="flex flex-wrap items-center gap-s1">
          <button type="button" className={button} disabled={!markdown || busy} onClick={() => void apply()}>
            Apply to draft
          </button>
          {agent !== null && (
            <>
              <button type="button" className={button} disabled={pending} onClick={() => void exported(false)}>
                Export text
              </button>
              <button type="button" className={button} disabled={pending} onClick={() => void exported(true)}>
                Download .md
              </button>
            </>
          )}
          {pending && (
            <button type="button" className={quiet} onClick={discard}>
              Discard pending import
            </button>
          )}
        </div>
        {file.state === "invalid" && (
          <p role="alert" className={alert}>
            {file.why}
          </p>
        )}
        {file.state === "applied" && (
          <div role="status" className="flex flex-col gap-1 text-sm" data-testid="diff">
            {diff.length === 0 && <span className="text-ink-2">The file matches this draft.</span>}
            {diff.map((f) => (
              <div key={f} data-diff={f}>
                <span className="font-medium">{FIELD_NAMES[f]}</span>
                <del className="block whitespace-pre-wrap text-ink-3">{file.from[f]}</del>
                <ins className="block whitespace-pre-wrap no-underline">{draft[f]}</ins>
              </div>
            ))}
          </div>
        )}
      </div>
    </details>
  );

  return (
    <Sheet
      fixed
      label={agent === null ? "New agent" : `Edit ${title}`}
      title={
        <>
          {title}
          {builtin && <span className={hint}>built-in</span>}
        </>
      }
      onClose={close}
      testId="agent-drawer"
      footer={
        <>
          {loaded?.saved && !locked && (
            <button type="button" className={danger} disabled={busy} onClick={() => void remove()}>
              Remove
            </button>
          )}
          {problem && draft.name.trim() && <span className="text-xs text-fail">{problem}</span>}
          <span className="flex-1" />
          <button type="button" className={quiet} onClick={close}>
            Cancel
          </button>
          <button type="button" className={warned ? danger : main} disabled={!loaded || busy || pending || !!problem || (!!locked && !cleared)} onClick={() => void save()}>
            {busy ? "Saving…" : warned ? "Save with warning" : agent === null ? "Create" : "Save"}
          </button>
        </>
      }
    >
      {!loaded && !error && <p className="text-ink-3">Loading…</p>}
      {error && (
        <p role="alert" className={alert}>
          {error}
        </p>
      )}
      {loaded && (
        /* Nothing changes under a save in flight. */
        <fieldset disabled={busy} className="contents">
          {locked && (
            <p role="note" className="text-sm text-ink-2" data-testid="protected">
              {locked}
            </p>
          )}
          {agent === null && fileSection}
          {agent === null && (
            <label className="flex flex-col gap-[5px]">
              <span className={key}>Name</span>
              <input autoFocus className={`${softField} ${mono}`} value={draft.name} placeholder="frontend-developer" onChange={(e) => change({ name: e.target.value })} />
            </label>
          )}
          <div className="flex flex-col gap-[5px]">
            <label className="flex flex-col gap-[5px]">
              <span className={key}>What it's for</span>
              <input
                ref={areas.description}
                className={softField}
                value={draft.description}
                autoFocus={agent !== null && !locked}
                disabled={!!locked}
                onChange={(e) => change({ description: e.target.value })}
                onBlur={() => advise(draft)}
              />
            </label>
            <span className={hint}>brindle uses this to decide which tasks it gets.</span>
          </div>
          <div className="flex flex-col gap-[5px]">
            <span className={key}>Role</span>
            <span role="group" aria-label="Role" className="inline-flex gap-0.5">
              {ROLES.map((r) => (
                <button
                  key={r.id}
                  type="button"
                  aria-pressed={draft.role === r.id}
                  disabled={!!locked}
                  className={`rounded-md px-s1 py-0.5 text-sm ${draft.role === r.id ? "bg-surface-2 font-medium text-ink" : "text-ink-2 hover:text-ink"}`}
                  onClick={() => change({ role: r.id })}
                >
                  {r.label}
                </button>
              ))}
            </span>
          </div>
          {!builtin && (
            <label className="flex flex-col gap-[5px]">
              <span className={key}>Instructions</span>
              <textarea
                ref={areas.instructions}
                className={`${softField} min-h-[120px] resize-y`}
                value={draft.instructions}
                disabled={!!locked}
                placeholder="How it should work, in your words."
                onChange={(e) => change({ instructions: e.target.value })}
                onBlur={() => advise(draft)}
              />
            </label>
          )}
          {(shown.length > 0 || hidden.length > 0) && (
            <div className="flex flex-col gap-s1" aria-live="polite" data-testid="suggestions">
              {shown.map((s) => (
                <div key={s.key} className="flex flex-col gap-1 border-l-2 border-line-strong pl-s2 text-sm" role="group" aria-label={`Suggestion for ${FIELD_NAMES[s.field]}`} data-suggestion={s.category}>
                  <strong className="font-medium">Optional suggestion · {FIELD_NAMES[s.field]}</strong>
                  <span className="text-ink-2">{s.explanation}</span>
                  <span>
                    Possible alternative to “{s.sentence}” — “{s.replacement}”
                  </span>
                  <span className="flex gap-s1">
                    <button type="button" className={button} data-choice="accept" onClick={() => accept(s)}>
                      Accept
                    </button>
                    <button
                      type="button"
                      className={button}
                      data-choice="ignore"
                      onClick={() => {
                        decide(s, "ignore");
                        setIgnored((list) => [...list, s.key]);
                      }}
                    >
                      Ignore
                    </button>
                    <button type="button" className={button} data-choice="edit" onClick={() => select(s)}>
                      Edit
                    </button>
                  </span>
                </div>
              ))}
              {hidden.length > 0 && (
                <button
                  type="button"
                  className={`${quiet} self-start`}
                  data-choice="review"
                  onClick={() => {
                    setIgnored((list) => list.filter((k) => !hidden.some((s) => s.key === k)));
                    for (const s of hidden) decide(s, "edit");
                  }}
                >
                  Review ignored suggestions ({hidden.length})
                </button>
              )}
            </div>
          )}
          {!locked && optional.length > 0 && (
            <div className="flex flex-col gap-[5px]" role="group" aria-label="Rules">
              <span className={key}>Rules</span>
              <ul className="flex flex-col gap-0.5">
                {optional.map((r) => (
                  <li key={r.name}>
                    <label className="grid cursor-pointer grid-cols-[14px_minmax(0,1fr)] gap-x-2.5 py-[5px]" data-rule={r.name}>
                      <span className="relative mt-[3px] flex">
                        <input
                          type="checkbox"
                          className="peer sr-only"
                          checked={rules.includes(r.name)}
                          onChange={() => {
                            setRules(rules.includes(r.name) ? rules.filter((x) => x !== r.name) : [...rules, r.name]);
                            change({});
                          }}
                        />
                        <span className={softCheck} aria-hidden>
                          ✓
                        </span>
                      </span>
                      <span className={mono}>{r.name}</span>
                      <span className={`col-start-2 ${hint}`}>{r.description}</span>
                    </label>
                  </li>
                ))}
              </ul>
            </div>
          )}
          {pinned && (
            <div className="flex flex-col items-start gap-[5px]" role="group" aria-label="Model selection" data-testid="pin" data-state={clearing ? "clearing" : "pinned"}>
              <span className={key}>Model selection</span>
              {clearing ? (
                <span className="text-sm text-ink-2">Pin will be cleared when you save.</span>
              ) : (
                <>
                  {(filePin ? [{ label: "Pinned model", id: filePin, c: fileChoice! }] : sizePins.map((s) => ({ label: KIND_INFO[s].name, id: loaded.pins[s]!.model, c: modelChoice(loaded.pins[s]!.model) }))).map((p) => (
                    <span key={p.label} className="text-sm" data-pinned={p.id} data-runnable={p.c.ok}>
                      {p.label} · {p.c.display}
                      {!p.c.ok && <span className="text-fail"> · {p.c.why}</span>}
                    </span>
                  ))}
                  {canClear && (
                    <>
                      <button
                        type="button"
                        className={quiet}
                        data-choice="clear-pin"
                        onClick={() => {
                          setCleared(true);
                          change(locked ? {} : { model: null });
                        }}
                      >
                        Clear model pin
                      </button>
                      <span className={hint}>Save to let Brindle choose this agent’s model.</span>
                    </>
                  )}
                </>
              )}
            </div>
          )}
          {agent !== null && fileSection}
          {review?.asks_review_choice && (
            <div role="group" aria-label="Agent review" className="flex flex-col gap-s1 rounded-md border border-line-strong px-s2 py-s1 text-sm" data-testid="review-choice">
              <strong className="font-medium">Check this agent before saving?</strong>
              <span className="text-ink-2">
                The check sends the name, purpose, instructions and rules to Claude Haiku on your own Claude sign-in. Nothing has been sent or saved yet. If you don’t send it, it is saved unchecked, unless your organization requires the check. You can change this in Settings.
              </span>
              <span className="flex gap-s1">
                <button type="button" className={main} data-choice="send" onClick={() => void answerReview("on")}>
                  Send and check
                </button>
                <button type="button" className={button} data-choice="skip" onClick={() => void answerReview("off")}>
                  Don’t send
                </button>
              </span>
            </div>
          )}
          {review && !review.asks_review_choice && (
            <div role="alert" className={alert} data-testid="review" data-state={review.verdict}>
              <strong className="font-medium">
                {review.verdict === "warn" ? "Acceptable use check found a warning" : review.verdict === "block" ? "Acceptable use check blocked this save" : "Review unavailable. Your draft is still here."}
              </strong>
              {review.guidance && <p data-testid="guidance">{review.guidance}</p>}
              {review.record !== null && <AuditRecord client={client} repo={repo} seq={review.record} />}
            </div>
          )}
        </fieldset>
      )}
    </Sheet>
  );
}

/* What a save or removal did, after the drawer closes: the check's confirmation, Undo, and on Enterprise the audit record. */
function Saved({ done, client, repo, busy, error, onUndo, onClose }: { done: Done; client: DaemonClient; repo: string; busy: boolean; error: string | null; onUndo(): void; onClose(): void }) {
  const verdict = done.result?.verdict;
  const state = done.undone ? "undone" : done.removed ? "removed" : (verdict ?? "saved");
  return (
    <div role="status" className="fixed bottom-s3 right-s3 z-20 flex max-w-[420px] flex-col gap-s1 rounded-md border border-line-strong bg-surface px-s3 py-s2 text-sm shadow-2xl" data-testid="agent-saved" data-state={state}>
      <strong className="font-medium">
        {done.undone ? "Undone" : done.removed ? "Agent removed" : verdict === "pass" ? "Acceptable use check passed" : verdict === "warn" ? "Saved with a warning" : verdict === "unchecked" || verdict === "unavailable" ? "Saved without an acceptable use check" : "Saved"}
      </strong>
      <span>
        {done.undone ? `${done.name} is as it was before.` : `${done.name} ${done.removed ? "removed" : "saved"}.`}
        {!done.undone && verdict === "pass" && " Brindle found no policy concerns in this version."}
      </span>
      {!done.undone && done.result?.guidance && <span className="text-ink">{done.result.guidance}</span>}
      {!done.undone && done.result?.record != null && <AuditRecord client={client} repo={repo} seq={done.result.record} />}
      {error && (
        <p role="alert" className={alert}>
          {error}
        </p>
      )}
      <span className="flex justify-end gap-s1">
        {done.undo && (
          <button type="button" className={button} disabled={busy} data-choice="undo" onClick={onUndo}>
            Undo
          </button>
        )}
        <button type="button" className={quiet} data-choice="dismiss" onClick={onClose}>
          Close
        </button>
      </span>
    </div>
  );
}

const AUDIT_FIELDS: [string, string][] = [
  ["verdict", "Verdict"],
  ["finding", "Findings"],
  ["action", "Final action"],
  ["source", "Source"],
  ["actor", "Actor"],
  ["revision", "Revision"],
  ["policy", "Policy version"],
  ["scanner", "Scanner version"],
];

function AuditRecord({ client, repo, seq }: { client: DaemonClient; repo: string; seq: number }) {
  const [record, setRecord] = useState<DefinitionAudit | null>(null);
  const [error, setError] = useState<string | null>(null);
  if (!record)
    return (
      <span className="flex flex-col items-start gap-1">
        <button
          type="button"
          className={quiet}
          data-choice="audit"
          onClick={() => {
            setError(null);
            client.definitionAudit(repo, seq).then(setRecord, (e: unknown) => setError(message(e)));
          }}
        >
          View audit record
        </button>
        {error && <span role="alert">{error}</span>}
      </span>
    );
  return (
    <dl className="grid grid-cols-[max-content_1fr] gap-x-s2 text-xs" data-testid="audit-record" data-record={record.seq}>
      {AUDIT_FIELDS.map(([field, label]) => (
        <div key={field} className="contents" data-field={field}>
          <dt className="text-ink-3">{label}</dt>
          <dd className="break-all">{String(record.event[field] ?? "None")}</dd>
        </div>
      ))}
    </dl>
  );
}
