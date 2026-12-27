/* The Library's Team rules view: the organization's rules and each repository's, with their scope
   (Team chat card r2; docs/design/team-chat/spec.md, section 5.8, UC-55). A team rule is guidance every
   supervisor of the team follows where it applies; it is never a mechanical check, so it cannot fail a branch.
   Any member may add, edit or remove one: each change is saved to the org library at once, and Undo puts the
   rule back as it was. The list sits beside Decisions and shares its card (DecisionCard), kept a list of its own. */

import { useCallback, useContext, useEffect, useMemo, useRef, useState, useSyncExternalStore, type FormEvent, type ReactElement } from "react";
import type { ChatSuggestionCard, DaemonClient, TeamRuleDTO, TeamRulesDTO, TeamRuleScope, TeamRuleScopeKind } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { plain } from "../../api/wording";
import { button, card, field, h2, main, notice, quiet } from "../../components/ui";
import { chatConvs } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { StoreContext, useStore } from "../../store/useStore";
import { ADDED_FOR, ALREADY_DECIDED, seenOn } from "../Chat/RuleSuggestion";
import { DecisionCard } from "./KnowledgeScreen";

export interface TeamRulesProps {
  client: Pick<DaemonClient, "chatRules" | "chatPutRule" | "chatDeleteRule" | "chatSuggestions" | "chatDecide">;
  /* The repository addresses a rule may be scoped to (the person's channels' linked repositories). */
  repos: string[];
  canEdit: boolean;
}

const none = () => () => undefined;

/* What Team rules needs from Team chat: the repository addresses linked to the person's channels, and whether
   chat is on (any member may write a team rule). */
export function useTeamRulesScope(): { repos: string[]; canEdit: boolean } {
  const store = useContext(StoreContext);
  const chat = useSyncExternalStore(store?.subscribe ?? none, () => store?.getState().chat ?? null);
  return useMemo(() => {
    if (!chat?.on) return { repos: [], canEdit: false };
    const repos = new Set<string>();
    for (const c of chatConvs(chat)) for (const l of c.links ?? []) if (l.address) repos.add(l.address);
    return { repos: [...repos].sort(), canEdit: true };
  }, [chat]);
}

type Load = { state: "loading" } | { state: "loaded"; got: TeamRulesDTO } | { state: "failed"; error: string };
type Inverse = { label: string; name: string; expected?: TeamRuleDTO; run(version: number): Promise<TeamRulesDTO> };
type Undo = Inverse & { version: number };

function matchesChange(got: TeamRulesDTO, { name, expected }: Pick<Inverse, "name" | "expected">): boolean {
  const current = got.rules.find(r => r.name === name);
  if (!expected) return !current;
  return current?.text === expected.text && current.scope.kind === expected.scope.kind &&
    JSON.stringify(current.scope.repos ?? []) === JSON.stringify(expected.scope.repos ?? []);
}

export const scopeWords = (scope: TeamRuleScope): string[] =>
  scope.kind === "org" ? ["every repository the team works in"] : scope.repos;

/* PUT replaces by name. Even a loaded list can be stale. Keep the segment within 64 characters. */
export const ruleName = (text: string): string => {
  const slug = text.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+/, "").slice(0, 39).replace(/-+$/, "") || "rule";
  const id = Array.from(crypto.getRandomValues(new Uint8Array(12)), b => b.toString(16).padStart(2, "0")).join("");
  return `${slug}-${id}`;
};

function RuleForm({ rule, repos, busy, onSave, onCancel, onKeep, deleted }: {
  rule?: TeamRuleDTO; repos: string[]; busy: boolean;
  onSave(text: string, scope: TeamRuleScope): void;
  onCancel(): void;
  onKeep?(): void;
  deleted?: boolean;
}) {
  const [text, setText] = useState(rule?.text ?? "");
  const [kind, setKind] = useState<TeamRuleScope["kind"]>(rule?.scope.kind ?? "org");
  const [picked, setPicked] = useState<string[]>(rule?.scope.kind === "repos" ? rule.scope.repos : []);
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (busy || onKeep || deleted) return;
    onSave(text.trim(), kind === "org" ? { kind: "org" } : { kind: "repos", repos: picked });
  };
  const toggle = (r: string) => setPicked((now) => (now.includes(r) ? now.filter((x) => x !== r) : [...now, r]));
  return (
    <form aria-label={rule ? `Edit ${rule.name}` : "Add a team rule"} onSubmit={submit} className={`${card} flex flex-col gap-s1 border-pass/55 px-s2 py-s2`} data-testid="team-rule-form">
      {deleted && <p role="alert" className={notice}>This rule was deleted. Copy anything you want to keep before discarding your draft.</p>}
      {rule && onKeep && (
        <div role="alert" className={notice}>
          <p>This rule changed. Review the latest version before replacing it with your draft.</p>
          <p className="whitespace-pre-wrap">{rule.text}</p>
          <p>Applies to {scopeWords(rule.scope).join(", ")}</p>
          <button type="button" className={button} disabled={busy} onClick={onKeep}>Keep my draft</button>
        </div>
      )}
      <label className="flex flex-col gap-0.5 text-sm font-medium">
        The rule
        <textarea className={`${field} min-h-16 resize-y font-normal`} aria-label="Rule" maxLength={2000} required readOnly={busy || deleted} value={text} onChange={(e) => setText(e.target.value)} />
      </label>
      <fieldset className="flex flex-col gap-1 text-sm" disabled={busy || deleted}>
        <legend className="font-medium">Applies to</legend>
        <label className="flex items-center gap-2"><input type="radio" name="team-rule-scope" checked={kind === "org"} onChange={() => setKind("org")} />Every repository the team works in</label>
        <label className="flex items-center gap-2"><input type="radio" name="team-rule-scope" checked={kind === "repos"} disabled={repos.length === 0} onChange={() => setKind("repos")} />Some repositories</label>
        {kind === "repos" && repos.map((r) => (
          <label key={r} className="ml-6 flex items-center gap-2 font-mono text-xs"><input type="checkbox" checked={picked.includes(r)} onChange={() => toggle(r)} />{r}</label>
        ))}
      </fieldset>
      <div className="flex justify-end gap-s1">
        <button type="button" className={quiet} disabled={busy} onClick={onCancel}>{onKeep || deleted ? "Discard my draft" : "Cancel"}</button>
        {!deleted && <button type="submit" className={main} disabled={busy || !!onKeep || !text.trim() || (kind === "repos" && picked.length === 0)}>{busy ? "Saving…" : "Save rule"}</button>}
      </div>
    </form>
  );
}

/* The Library's short scope choices for a suggestion (the chat card keeps its own labels): a suggestion is decided
   here, for the whole team, so the channel is not offered. */
const SUGGESTION_SCOPES: { id: TeamRuleScopeKind; label: (repo: string) => string }[] = [
  { id: "repo", label: (repo) => (repo ? `Only ${repo}` : "Only this repository") },
  { id: "org", label: () => "Every repository" },
];

/* A rule brindle suggests from the team's findings, not yet decided. */
function SuggestedRule({ suggestion: s, busy, onAdd, onNotNow }: {
  suggestion: ChatSuggestionCard; busy: boolean;
  onAdd(scope: TeamRuleScopeKind): void;
  onNotNow(): void;
}) {
  const [scope, setScope] = useState<TeamRuleScopeKind>(s.repo ? "repo" : "org");
  const where = [s.repo, seenOn(s)].filter(Boolean).join(" · ");
  return (
    <li className={`${card} flex flex-col gap-s1 px-s2 py-s2`} data-suggestion={s.suggestion}>
      <p className="whitespace-pre-wrap break-words text-sm">{s.text}</p>
      {where && <p className="break-words text-xs text-ink-2">{where}</p>}
      <div className="flex flex-wrap items-center gap-1.5">
        <select className="min-h-6 max-w-full rounded-[var(--r)] border border-transparent bg-surface-2 px-1.5 py-px text-xs text-ink focus-visible:border-ink"
          aria-label="Applies to" value={scope} disabled={busy} onChange={(e) => setScope(e.target.value as TeamRuleScopeKind)}>
          {SUGGESTION_SCOPES.map((o) => <option key={o.id} value={o.id}>{o.label(s.repo ?? "")}</option>)}
        </select>
        <button type="button" className={`${main} px-[9px] text-xs`} disabled={busy} onClick={() => onAdd(scope)}>Add</button>
        <button type="button" className={`${quiet} px-[9px] text-xs`} disabled={busy} onClick={onNotNow}>Not now</button>
      </div>
      {scope === "repo"
        ? <p className="text-xs text-ink-3">Adds it to your copy of the repository for you to commit.</p>
        : <p className="text-xs text-ink-3">Adding it shares it with every member's agents.</p>}
    </li>
  );
}

export function TeamRules(props: TeamRulesProps): ReactElement {
  const store = useContext(StoreContext);
  const chat = useSyncExternalStore(store?.subscribe ?? none, () => store?.getState().chat ?? null);
  const account = chat && verifiedChatAccount(chat);
  if (!account) {
    return <p className="text-sm text-ink-2" data-state={chat?.link === "unavailable" ? "unavailable" : "signed-out"}>
      {chat?.link === "unavailable" ? "Team chat isn't available on this server yet." : "Sign in to Team chat to see team rules."}
    </p>;
  }
  // Discard the editor and Undo even when a reset returns to the same person.
  return <AccountRules key={JSON.stringify([account.org, account.sub, account.gen])} {...props} account={account} />;
}

function AccountRules({ client, repos, canEdit, account }: TeamRulesProps & { account: ChatAccount }): ReactElement {
  const store = useStore();
  const fresh = useCallback(() => chatAccountFresh(store.getState().chat, account), [store, account]);
  const [load, setLoad] = useState<Load>({ state: "loading" });
  // Keep the last version the editor accepted, independent of refreshed library snapshots.
  const [editing, setEditing] = useState<TeamRuleDTO | "" | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [undo, setUndo] = useState<Undo | null>(null);
  const [suggestions, setSuggestions] = useState<ChatSuggestionCard[]>([]);
  const [added, setAdded] = useState<string | null>(null);   // the last suggestion's add, said once
  const suggestAsked = useRef(0);
  const pendingAdd = useRef<TeamRuleDTO | undefined>(undefined);
  const asked = useRef(0);
  const refresh = useCallback((got: TeamRulesDTO) => {
    setLoad({ state: "loaded", got });
  }, []);
  const read = useCallback(() => {
    if (!fresh()) return;
    setError(null);
    const n = ++asked.current;
    client.chatRules(account).then((got) => n === asked.current && fresh() && refresh(got),
      (e: unknown) => {
        if (n !== asked.current || !fresh()) return;
        if (load.state === "loaded") return setError(plain(String(e)));
        setLoad({ state: "failed", error: plain(String(e)) });
      });
  }, [client, account, fresh, refresh, load]);
  // The team's undecided suggestions: a failed read shows none, and a suggestion is only decided by a member.
  const readSuggestions = useCallback(() => {
    if (!fresh()) return;
    const n = ++suggestAsked.current;
    client.chatSuggestions(account).then((got) => n === suggestAsked.current && fresh() && setSuggestions(got.suggestions),
      () => n === suggestAsked.current && fresh() && setSuggestions([]));
  }, [client, account, fresh]);
  // One read per open: Strict Mode (the development build) replays this effect, and two reads at once
  // were one more than the screen keeps.
  const readFor = useRef<TeamRulesProps["client"] | null>(null);
  useEffect(() => {
    if (readFor.current === client) return;
    readFor.current = client;
    read();
    if (canEdit) readSuggestions();
  }, [client, read, canEdit, readSuggestions]);

  // Add or Not now on a suggestion: the server decides it once for the team, so the list is read again after.
  const decideSuggestion = async (s: ChatSuggestionCard, action: "add" | "not_now", scope?: TeamRuleScopeKind) => {
    if (!fresh() || busy) return;
    setBusy(true);
    setError(null);
    setAdded(null);
    try {
      await client.chatDecide(s.suggestion, action === "add" && scope
        ? { action, scope, text: s.text, expect_undecided: true }
        : { action, expect_undecided: true }, account);
      if (fresh() && action === "add" && scope) setAdded(`Added as a team rule · ${ADDED_FOR[scope](s.repo ?? "")}`);
    } catch (e) {
      if (fresh()) setError(e instanceof DaemonError && e.code === "already_decided" ? ALREADY_DECIDED : plain(e instanceof Error ? e.message : String(e)));
    }
    if (fresh()) setBusy(false);
    readSuggestions();
    if (action === "add") read();   // the team rule it wrote is in the list now
  };

  const rules = load.state === "loaded" ? load.got.rules : [];
  const changed = !!editing && load.state === "loaded" && !matchesChange(load.got, { name: editing.name, expected: editing });
  // Keep the same keyed form mounted even if the server no longer lists its rule.
  const deleted = editing && changed && !rules.some(rule => rule.name === editing.name) ? editing : null;
  const rows = deleted ? [...rules, deleted] : rules;
  const conflict = () => {
    setUndo(null);
    setError("The team library changed. Review the latest rules before making another change.");
  };
  const change = async (run: Inverse["run"], then: Inverse | null,
    { undoing, previousAdd }: { undoing?: Undo; previousAdd?: TeamRuleDTO } = {}) => {
    if (!fresh() || busy || load.state !== "loaded") return;
    const before = rules.find(rule => rule.name === then?.name);
    const guard = undoing ?? (before && { name: before.name, expected: before, version: load.got.version });
    const n = ++asked.current;
    setBusy(true);
    setError(null);
    try {
      let recovered: TeamRulesDTO | undefined;
      if (previousAdd || guard) {
        const latest = await client.chatRules(account, { fresh: true });
        if (n !== asked.current || !fresh()) return;
        // PUT may have succeeded before its readback failed. Only write again if the name is absent.
        if (previousAdd && latest.rules.some(rule => rule.name === previousAdd.name)) {
          if (!matchesChange(latest, { name: previousAdd.name, expected: previousAdd }) ||
              !then || !matchesChange(latest, then)) {
            refresh(latest);
            return conflict();
          }
          recovered = latest;
        } else if (guard && (latest.version !== guard.version || !matchesChange(latest, guard))) {
          refresh(latest);
          return conflict();
        }
      }
      // The preflight can race another write. Commit only against the reviewed version.
      const got = recovered ?? await run(undoing?.version ?? load.got.version);
      if (n !== asked.current || !fresh()) return;
      // The daemon reads again after writing. A teammate's change may already be in that response.
      refresh(got);
      if (then && !matchesChange(got, then)) return conflict();
      // Only a confirmed Add or Edit completes the draft. Remove and Undo also refresh the list.
      if (then?.expected) setEditing(null);
      setUndo(then && { ...then, version: got.version });
    } catch (e) {
      if (n !== asked.current || !fresh()) return;
      if (e instanceof DaemonError && e.code === "version_conflict") {
        if (then && !before) pendingAdd.current = undefined;
        return conflict();
      }
      setError(plain(e instanceof Error ? e.message : String(e)));
    } finally {
      if (n === asked.current && fresh()) setBusy(false);
    }
  };
  const restore = (before: TeamRuleDTO): Undo["run"] => version => client.chatPutRule(before.name, { text: before.text, scope: before.scope }, account, version);
  const save = (before: TeamRuleDTO | undefined, text: string, scope: TeamRuleScope) => {
    const previousAdd = before ? undefined : pendingAdd.current;
    const name = before?.name ?? previousAdd?.name ?? ruleName(text);
    const expected = { name, text, scope };
    void change(version => {
      if (!before) pendingAdd.current = expected;
      return client.chatPutRule(name, { text, scope }, account, version);
    }, {
      name, expected, label: `${before ? "Edited" : "Added"} ${name}`,
      run: before ? restore(before) : version => client.chatDeleteRule(name, account, version),
    }, { previousAdd });
  };
  const remove = (rule: TeamRuleDTO) => void change(version => client.chatDeleteRule(rule.name, account, version),
    { name: rule.name, label: `Removed ${rule.name}`, run: restore(rule) });

  return (
    <section className="flex flex-col gap-s1" aria-label="Team rules" data-testid="team-rules" data-state={load.state}>
      <header className="flex flex-wrap items-baseline gap-x-s2 gap-y-0.5">
        <h2 className={h2}>Team rules</h2>
        <span className="text-xs text-ink-3">{load.state === "loaded" ? (rules.length === 1 ? "1 rule" : `${rules.length} rules`) : load.state === "loading" ? "loading…" : ""}</span>
        <span className="flex-1" />
        {canEdit && editing === null && <button type="button" className={main} disabled={busy || load.state !== "loaded"} onClick={() => { pendingAdd.current = undefined; setEditing(""); }}>Add a rule</button>}
      </header>
      <p className="text-xs text-ink-3">Guidance every supervisor on the team follows where it applies. A rule never fails a branch; checks stay in each repository's rule packs.</p>
      {load.state === "loaded" && load.got.stale && (
        <p role="status" className={`${notice} flex items-center gap-s1`} data-state="stale">
          The Library couldn't be reached: this is the copy kept on this machine, and may be out of date.
          <button type="button" className={quiet} disabled={busy} onClick={read}>Reload</button>
        </p>
      )}
      {/* The server keeps who changed the org library last, not who wrote each rule. */}
      {load.state === "loaded" && load.got.updated_by && (
        <p className="text-xs text-ink-3" data-testid="team-rules-changed">Last changed by {load.got.updated_by}.</p>
      )}
      {editing === "" && <RuleForm repos={repos} busy={busy} onSave={(text, scope) => save(undefined, text, scope)} onCancel={() => setEditing(null)} />}
      {undo && (
        <p role="status" className={`${notice} flex items-center gap-s1`} data-testid="team-rules-undo">
          {undo.label}.
          <button type="button" className={quiet} disabled={busy || changed || load.state !== "loaded"} onClick={() => void change(undo.run, null, { undoing: undo })}>Undo</button>
        </p>
      )}
      {error && !changed && <div role="alert" className={notice}>{error} <button type="button" className={quiet} disabled={busy} onClick={read}>Reload</button></div>}
      {load.state === "failed" && <div role="alert" className={notice}>Team rules couldn't be loaded: {load.error} <button type="button" className={button} onClick={read}>Try again</button></div>}
      {added && <p role="status" className={notice} data-testid="team-rules-added">{added}.</p>}
      {canEdit && suggestions.length > 0 && (
        <section className="flex flex-col gap-s1 pt-s3" aria-label="Suggested rules" data-testid="team-rules-suggested">
          <h3 className="text-sm font-medium">Suggested</h3>
          <ul className="grid gap-s2 lg:grid-cols-2">
            {suggestions.map((s) => <SuggestedRule key={s.suggestion} suggestion={s} busy={busy}
              onAdd={(scope) => void decideSuggestion(s, "add", scope)} onNotNow={() => void decideSuggestion(s, "not_now")} />)}
          </ul>
        </section>
      )}
      {load.state === "loaded" && rules.length === 0 && suggestions.length === 0 && editing === null && <p className="text-sm text-ink-2">No team rules yet. Add one here.</p>}
      {rows.length > 0 && suggestions.length > 0 && <h3 className="pt-s3 text-sm font-medium">In use</h3>}
      {rows.length > 0 && (
        <ul className={`grid gap-s2 lg:grid-cols-2${suggestions.length > 0 ? " mt-s1" : ""}`}>
          {rows.map((rule) => editing && editing.name === rule.name
            ? <li key={rule.name}><RuleForm rule={rule} repos={repos} busy={busy} deleted={!!deleted} onSave={(text, scope) => save(rule, text, scope)}
                onKeep={changed && !deleted ? () => { setEditing(rule); setError(null); } : undefined}
                onCancel={() => { setEditing(null); setError(null); }} /></li>
            : <DecisionCard key={rule.name}
                d={{ id: rule.name, topic: rule.name, body: rule.text, status: "accepted", scope: [], created_at: 0 } as never}
                appliesTo={scopeWords(rule.scope)}
                actions={canEdit && (
                  <span className="flex gap-1">
                    <button type="button" className={`${quiet} text-xs`} aria-label={`Edit ${rule.name}`} disabled={busy || changed} onClick={() => setEditing(rule)}>Edit</button>
                    <button type="button" className={`${quiet} text-xs`} aria-label={`Remove ${rule.name}`} disabled={busy || changed} onClick={() => remove(rule)}>Remove</button>
                  </span>
                )} />)}
        </ul>
      )}
    </section>
  );
}
