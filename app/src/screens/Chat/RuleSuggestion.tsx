/* A suggested team rule in a message, with its scope and Add or Not now (Team chat card r2;
   docs/design/team-chat/spec.md, section 5.8, UC-54, UC-85). The server posts the card once findings from the
   team's machines recur; an outside agent's proposed rule is the same card, marked with the agent's name.
   Nothing applies until a person decides. Scope `repo` writes the rule into this machine's checkout of the
   repository as a learned rule, for the person to commit; `channel` and `org` add it to the org's team rules.
   Undo removes a team rule just added here, or reopens a card left with Not now (the server takes a later
   decision); a written file and an agent's rejected proposal have none. */

import { useState, type ReactElement } from "react";
import { DaemonError, type DaemonClient, type TeamRuleScope, type TeamRuleScopeKind } from "../../api/client";
import type { Route } from "../../routes";
import { button, field, main, quiet } from "../../components/ui";
import type { ChatPostDTO } from "../../store/chat";
import { useAccountGuard } from "./Pending";

export interface RuleSuggestionProps {
  message: ChatPostDTO;
  conv: string;
  client: Pick<DaemonClient, "chatDecide" | "chatRules" | "chatDeleteRule">;
  /* Opens Team rules once the rule is added (MessageRow's navigation). */
  navigate?(route: Route): void;
  /* The Inbox row's form. Its text is cut short, so it is neither shown nor sent (the server keeps the
     card's own), and the scope is a select. `decided` runs once a decision is taken. A row moves to another
     part of the Inbox whenever it is read again, so the Inbox holds what is being done on it: `state`, set
     through `set`. */
  inbox?: { decided(): void; state?: RuleState; set(state: RuleState): void };
}

/* `rule` is the team rule this card added, as written, for Undo. Each channel's Add writes a rule of its own
   (the server's answer names it), so Undo removes only this card's. */
type Added = { kind: "added"; committed?: string | null; rule?: { name: string; text: string; scope: TeamRuleScope }; undoing?: boolean; error?: string };
/* `decided`: someone had already decided it, so nothing of this person's was taken. */
export type RuleState = ({ kind: "open" } | { kind: "busy" } | Added | { kind: "not_now" } | { kind: "decided" } | { kind: "failed"; error: string })
  /* The person chose to change a decision (Undo, or Change it): the next one is sent as that. */
  & { again?: boolean };

const SCOPES: { id: TeamRuleScopeKind; label: (repo: string) => string }[] = [
  { id: "repo", label: (repo) => `This repository only (${repo || "its repository"}), as a learned rule you commit` },
  { id: "channel", label: () => "This channel's linked repositories" },
  { id: "org", label: () => "Every repository the team works in" },
];

/* Where an outside agent's proposed rule applies: the agent chose it, and accepting keeps it (server.md). */
const PROPOSED_SCOPE: Record<TeamRuleScopeKind, (repo: string) => string> = {
  repo: (repo) => `This repository only (${repo || "its repository"}), as a learned rule you commit`,
  channel: () => "This channel's linked repositories",
  org: () => "Every repository the team works in",
};

const said = (e: unknown) => (e instanceof Error ? e.message : String(e));

export function RuleSuggestion({ message, conv, client, navigate, inbox }: RuleSuggestionProps): ReactElement {
  const { fresh, current, requireAccount } = useAccountGuard(conv);
  const rule = message.rule ?? {};
  const [text, setText] = useState(rule.text ?? message.text ?? "");
  const [scope, setScope] = useState<TeamRuleScopeKind>(rule.repo || inbox ? "repo" : "channel");
  const [own, setOwn] = useState<RuleState>({ kind: "open" });
  const state: RuleState = inbox ? inbox.state ?? { kind: "open" } : own;
  const setState = inbox ? inbox.set : setOwn;
  // An answer is kept for the Inbox's row wherever this card has gone, and only for the account it was for.
  const still = inbox ? current : fresh;
  const reopen = () => setState({ kind: "open", again: true });
  /* UC-85: an outside agent's proposed rule or learning is this card, marked with the agent's name (the card's
     `proposed_by`; the message's own sender names the agent by its id alone). Its text and scope are the agent's,
     shown as written and accepted as they are; Not now rejects it. */
  const proposal = rule.proposal ?? null;
  const learning = rule.area === "learnings";
  const proposedScope: TeamRuleScopeKind = learning ? "repo" : rule.scope ?? "repo";
  const byAgent = message.by?.kind === "agent" ? message.by.name || message.by.handle || "an outside agent" : null;
  const agent = proposal ? rule.proposed_by || byAgent || "an outside agent" : byAgent;
  const id = proposal ?? rule.suggestion;
  const decide = (action: "add" | "not_now") => {
    if (!id || state.kind === "busy") return;                     // the buttons are disabled for both
    const { again } = state;
    if (!fresh()) return setState({ kind: "failed", error: "The Team chat account changed.", again });
    setState({ kind: "busy", again });
    const first = proposal || again ? {} : { expect_undecided: true };
    const body = { ...(proposal ? { action, conv } : action === "add" ? { action, scope, ...(inbox ? {} : { text: text.trim() }), conv } : { action, conv }), ...first };
    const account = requireAccount();
    client.chatDecide(id, body, account).then(
      async (got) => {
        const name = proposal ? null : got.rule?.name;
        // The answer names the rule only: what it covers is read now. Unread, there is no Undo.
        const found = typeof name === "string"
          ? await client.chatRules(account, { fresh: true }).then((r) => r.rules.find((x) => x.name === name), () => undefined)
          : undefined;
        const added = found?.scope ? { name: found.name, text: inbox ? found.text : text.trim(), scope: found.scope } : undefined;
        if (!still()) return;
        setState(action === "add" ? { kind: "added", committed: got.committed, rule: added } : { kind: "not_now" });
        inbox?.decided();
      },
      (e: unknown) => {
        if (!still()) return;
        if (!(e instanceof DaemonError) || e.code !== "already_decided") return setState({ kind: "failed", error: said(e), again });
        setState({ kind: "decided" });
        inbox?.decided();                       // the row is read again
      },
    );
  };
  // Removes the rule only as this card added it, checked against the server's current list.
  const undo = async (added: Added & { rule: NonNullable<Added["rule"]> }) => {
    if (added.undoing) return;
    if (!fresh()) return setState({ ...added, error: "The Team chat account changed." });
    setState({ ...added, undoing: true, error: undefined });
    try {
      const account = requireAccount();
      const latest = await client.chatRules(account, { fresh: true });
      const now = latest.rules.find((r) => r.name === added.rule.name);
      if (now && (now.text !== added.rule.text || JSON.stringify(now.scope) !== JSON.stringify(added.rule.scope))) {
        throw new Error("The rule has been changed since. Remove it under Team rules.");
      }
      if (now && still()) await client.chatDeleteRule(now.name, account, latest.version);
      if (still()) reopen();
    } catch (e) {
      if (still()) setState({ ...added, undoing: false, error: said(e) });
    }
  };
  const seen = [rule.branches ? `${rule.branches} branch${rule.branches === 1 ? "" : "es"}` : "", rule.people ? `${rule.people} ${rule.people === 1 ? "person" : "people"}` : ""].filter(Boolean);
  const busy = state.kind === "busy";
  return (
    <div className="mt-1 flex flex-col gap-2 rounded-md border border-line-strong bg-canvas-2 px-3 py-2.5" data-testid="rule-suggestion" data-state={state.kind}
      data-proposal={proposal ?? undefined}>
      <div className="flex flex-wrap items-baseline gap-x-2 text-[12.5px] text-ink-3">
        <b className="font-medium text-ink" data-field="proposed-by">{agent ? `${learning ? "Learning" : "Rule"} proposed by ${agent}` : "Suggested team rule"}</b>
        {rule.repo && <span className="font-mono">{rule.repo}</span>}
        {seen.length > 0 && <span>· seen on {seen.join(" by ")}</span>}
      </div>
      {state.kind === "added" ? (
        <p role="status" className="text-[13.5px] text-ink">
          {state.committed ? <>Written to <code className="font-mono text-xs">{state.committed}</code>. Commit it to share it with the repository.</> : "Added as a team rule."}
          {state.rule && <button type="button" className={`${quiet} ml-2 px-1.5 py-0.5 text-xs`} disabled={state.undoing} data-action="undo" onClick={() => void undo({ ...state, rule: state.rule! })}>Undo</button>}
          {!state.committed && navigate && <button type="button" className={`${quiet} ml-2 px-1.5 py-0.5 text-xs`} onClick={() => navigate({ screen: "knowledge", view: "rules" })}>Open Team rules</button>}
          {state.error && <span role="alert" className="block text-[12.5px] text-sap">{state.error}</span>}
        </p>
      ) : state.kind === "not_now" ? (
        <p role="status" className="text-[13.5px] text-ink-2">{proposal ? `Not now. ${agent} is told it was rejected.` : "Not now. The suggestion comes back if the finding keeps recurring."}
          {!proposal && <button type="button" className={`${quiet} ml-2 px-1.5 py-0.5 text-xs`} data-action="undo" onClick={reopen}>Undo</button>}
        </p>
      ) : state.kind === "decided" ? (
        <p role="status" className="text-[13.5px] text-ink-2">This was already decided.
          {!proposal && <button type="button" className={`${quiet} ml-2 px-1.5 py-0.5 text-xs`} data-action="change" onClick={reopen}>Change it</button>}
        </p>
      ) : proposal ? (
        <>
          {/* The agent's words, as data: nothing applies until a person adds it. */}
          <blockquote className="whitespace-pre-wrap border-l-2 border-line pl-3 text-[13.5px] text-ink-2" data-remote="proposal-text">{rule.text ?? message.text ?? ""}</blockquote>
          {rule.why && <p className="text-[12.5px] text-ink-3" data-remote="proposal-why">Why: {rule.why}</p>}
          <p className="text-[12.5px] text-ink-3" data-field="scope">Applies to: {PROPOSED_SCOPE[proposedScope](rule.repo ?? "")}</p>
          {state.kind === "failed" && <p role="alert" className="text-[12.5px] text-sap">{state.error}</p>}
          <div className="flex gap-2">
            <button type="button" className={main} disabled={busy} onClick={() => decide("add")}>{busy ? "Saving…" : learning ? "Add the learning" : "Add as a team rule"}</button>
            <button type="button" className={button} disabled={busy} onClick={() => decide("not_now")}>Not now</button>
          </div>
        </>
      ) : (
        <>
          {inbox ? (
            <select className={`${field} text-[12.5px]`} aria-label="Where it applies" value={scope} disabled={busy} onChange={(e) => setScope(e.target.value as TeamRuleScopeKind)}>
              {SCOPES.map((s) => <option key={s.id} value={s.id}>{s.label(rule.repo ?? "")}</option>)}
            </select>
          ) : (
            <>
              <textarea className={`${field} min-h-12 text-[13.5px]`} aria-label="Rule text" maxLength={2000} value={text} disabled={busy} onChange={(e) => setText(e.target.value)} />
              <fieldset className="flex flex-col gap-1 text-[12.5px]" disabled={busy}>
                <legend className="mb-0.5 text-ink-3">Applies to</legend>
                {SCOPES.map((s) => (
                  <label key={s.id} className="flex items-center gap-2">
                    <input type="radio" name={`rule-scope-${message.seq}`} value={s.id} checked={scope === s.id} onChange={() => setScope(s.id)} />
                    {s.label(rule.repo ?? "")}
                  </label>
                ))}
              </fieldset>
            </>
          )}
          {state.kind === "failed" && <p role="alert" className="text-[12.5px] text-sap">{state.error}</p>}
          <div className="flex gap-2">
            <button type="button" className={main} disabled={busy || (!inbox && !text.trim()) || !rule.suggestion} onClick={() => decide("add")}>{busy ? "Saving…" : "Add as a team rule"}</button>
            <button type="button" className={button} disabled={busy || !rule.suggestion} onClick={() => decide("not_now")}>Not now</button>
          </div>
        </>
      )}
    </div>
  );
}
