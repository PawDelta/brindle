/* A suggested team rule in a message, with its scope and Add or Not now (Team chat card r2;
   docs/design/team-chat/spec.md, section 5.8, UC-54, UC-85). The server posts the card once findings from the
   team's machines recur; an outside agent's proposed rule is the same card, marked with the agent's name.
   Nothing applies until a person decides. Scope `repo` writes the rule into this machine's checkout of the
   repository as a learned rule, for the person to commit; `channel` and `org` add it to the org's team rules.
   What was decided is the server's: the card reads it and keeps only what is typed or being sent. Undo removes
   the team rule an Add wrote and opens the card again for everyone; a written file stays. An agent's proposal
   has no Undo. */

import { useEffect, useRef, useState, type ReactElement } from "react";
import { DaemonError, type ChatSuggestion, type DaemonClient, type TeamRuleScope, type TeamRuleScopeKind } from "../../api/client";
import type { Route } from "../../routes";
import { button, field, main, quiet } from "../../components/ui";
import type { ChatPostDTO } from "../../store/chat";
import { useAppState } from "../../store/useStore";
import { useAccountGuard } from "./Pending";

export interface RuleSuggestionProps {
  message: ChatPostDTO;
  conv: string;
  client: Pick<DaemonClient, "chatSuggestion" | "chatDecide" | "chatRules" | "chatDeleteRule">;
  /* Opens Team rules once the rule is added (MessageRow's navigation). */
  navigate?(route: Route): void;
  /* The Inbox row's form. Its text is cut short, so it is neither shown nor sent (the server keeps the
     card's own), and the scope is a select. `decided` runs once a decision is taken. */
  inbox?: { decided(): void };
}

/* What was decided. `local` where it can't be read (an agent's proposal, or a server without the read): then it
   is what this card itself did, and `again` says its Undo reopened it, so the next decision replaces its own. */
type Said = ChatSuggestion & { local?: boolean; again?: boolean };
const UNDECIDED: Said = { decision: null, rule: null };
const LOCAL: Said = { ...UNDECIDED, local: true };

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

const why = (e: unknown) => (e instanceof Error ? e.message : String(e));
const sameScope = (a: TeamRuleScope, b: TeamRuleScope) => a.kind === b.kind && JSON.stringify(a.repos ?? []) === JSON.stringify(b.repos ?? []);

export function RuleSuggestion({ message, conv, client, navigate, inbox }: RuleSuggestionProps): ReactElement {
  const { fresh, current, requireAccount } = useAccountGuard(conv);
  const rule = message.rule ?? {};
  const [text, setText] = useState(rule.text ?? message.text ?? "");
  const [scope, setScope] = useState<TeamRuleScopeKind>(rule.repo || inbox ? "repo" : "channel");
  /* UC-85: an outside agent's proposed rule or learning is this card, marked with the agent's name (the card's
     `proposed_by`; the message's own sender names the agent by its id alone). Its text and scope are the agent's,
     shown as written and accepted as they are; Not now rejects it. */
  const proposal = rule.proposal ?? null;
  const learning = rule.area === "learnings";
  const proposedScope: TeamRuleScopeKind = learning ? "repo" : rule.scope ?? "repo";
  const byAgent = message.by?.kind === "agent" ? message.by.name || message.by.handle || "an outside agent" : null;
  const agent = proposal ? rule.proposed_by || byAgent || "an outside agent" : byAgent;
  const id = proposal ?? rule.suggestion;

  const [known, setKnown] = useState<Said | undefined>(proposal ? LOCAL : undefined);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");          // the last press
  const [unread, setUnread] = useState("");        // the last read
  const asked = useRef(0);
  // Read again when the Inbox says this card's row turned (someone decided or undid), and on a new connection.
  const waiting = useAppState((s) => s.inbox.find((i) => i.chat?.suggestion === rule.suggestion && i.chat?.conv === conv)?.chat?.waiting);
  const opened = useAppState((s) => s.connectionOpens);
  const read = async () => {
    if (proposal || !rule.suggestion || !fresh()) return;
    const ask = ++asked.current;                   // only the newest read's answer is shown
    try {
      const got = await client.chatSuggestion(rule.suggestion, conv, requireAccount());
      if (ask !== asked.current || !fresh()) return;
      setKnown(got);
      setUnread("");
    } catch (e) {
      if (ask !== asked.current || !fresh()) return;
      const older = e instanceof DaemonError && (e.status === 404 || e.status === 405);
      setUnread(older ? "" : why(e));
      setKnown((was) => was ?? (older ? LOCAL : UNDECIDED));
    }
  };
  useEffect(() => {
    void read();
    return () => void asked.current++;
  }, [client, conv, rule.suggestion, proposal, waiting, opened]);

  // One press: what it asked for, or why not, and then what the server now says.
  const press = async (act: () => Promise<void>) => {
    if (busy) return;
    if (!fresh()) return setError("The Team chat account changed.");
    setBusy(true);
    setError("");
    try {
      await act();
    } catch (e) {
      if (fresh()) setError(e instanceof DaemonError && e.code === "already_decided" ? "Someone else decided or undid this first." : why(e));
    }
    // Whatever was answered, the card shows what the server now has.
    await read();
    if (fresh()) setBusy(false);
  };

  const decide = (action: "add" | "not_now") => press(async () => {
    if (!id || !known) return;
    const account = requireAccount();
    const first = proposal || known.again ? {} : { expect_undecided: true };
    const body = { ...(proposal ? { action, conv } : action === "add" ? { action, scope, ...(inbox ? {} : { text: text.trim() }), conv } : { action, conv }), ...first };
    const got = await client.chatDecide(id, body, account);
    if (known.local) {
      const name = proposal ? null : got.rule?.name;
      // The answer names the rule only: what it covers is read now. Unread, there is no Undo.
      const found = typeof name === "string"
        ? await client.chatRules(account, { fresh: true }).then((r) => r.rules.find((x) => x.name === name), () => undefined)
        : undefined;
      if (!fresh()) return;
      setKnown({ local: true, committed: got.committed, rule: found?.scope ? { ...found, text: inbox ? found.text : text.trim() } : null,
        decision: action === "not_now" ? "not_now" : `add:${proposal ? proposedScope : scope}` });
    }
    if (current()) inbox?.decided();              // also when the row has moved and this card is gone
  });

  // Removes the rule only as the card shows it, checked against the server's current list, then opens the card.
  const undo = () => press(async () => {
    if (!id || !known?.decision) return;
    const account = requireAccount();
    const added = known.rule;
    if (added) {
      const latest = await client.chatRules(account, { fresh: true });
      if (latest.stale) throw new Error("brindle couldn't read the team rules just now. Try again.");
      const now = latest.rules.find((r) => r.name === added.name);
      if (now && (now.text !== added.text || !sameScope(now.scope, added.scope))) {
        throw new Error("The rule has been changed since. Remove it under Team rules.");
      }
      if (now && fresh()) await client.chatDeleteRule(now.name, account, latest.version);
    }
    if (!fresh()) return;
    if (known.local) return setKnown({ ...LOCAL, again: true });
    await client.chatDecide(id, { action: "undo", expect: known.decision, conv }, account);
  });

  const seen = [rule.branches ? `${rule.branches} branch${rule.branches === 1 ? "" : "es"}` : "", rule.people ? `${rule.people} ${rule.people === 1 ? "person" : "people"}` : ""].filter(Boolean);
  const decision = known?.decision ?? null;
  const state = decision === "not_now" ? "not_now" : decision ? "added" : !known ? "checking" : busy ? "busy" : error ? "failed" : "open";
  const waits = busy || !known;
  const inRepo = decision === "add:repo" && !known?.local;   // the server says so; an agent's proposal may add elsewhere
  const undoButton = <button type="button" className={`${quiet} ml-2 px-1.5 py-0.5 text-xs`} disabled={busy} data-action="undo" onClick={() => void undo()}>Undo</button>;
  return (
    <div className="mt-1 flex flex-col gap-2 rounded-md border border-line-strong bg-canvas-2 px-3 py-2.5" data-testid="rule-suggestion" data-state={state}
      data-proposal={proposal ?? undefined}>
      <div className="flex flex-wrap items-baseline gap-x-2 text-[12.5px] text-ink-3">
        <b className="font-medium text-ink" data-field="proposed-by">{agent ? `${learning ? "Learning" : "Rule"} proposed by ${agent}` : "Suggested team rule"}</b>
        {rule.repo && <span className="font-mono">{rule.repo}</span>}
        {seen.length > 0 && <span>· seen on {seen.join(" by ")}</span>}
      </div>
      {state === "added" ? (
        <>
          <p role="status" className="text-[13.5px] text-ink">
            {known!.committed ? <>Written to <code className="font-mono text-xs">{known!.committed}</code>. Commit it to share it with the repository.</>
              : inRepo ? "Added for the repository, to be committed." : "Added as a team rule."}
            {!proposal && (!known!.local || known!.rule) && undoButton}
            {!known!.committed && !inRepo && navigate && <button type="button" className={`${quiet} ml-2 px-1.5 py-0.5 text-xs`} onClick={() => navigate({ screen: "knowledge", view: "rules" })}>Open Team rules</button>}
          </p>
          {known!.rule && <p className="whitespace-pre-wrap text-[12.5px] text-ink-2" data-remote="rule-text">{known!.rule.text}</p>}
          {inRepo && <p className="text-[12.5px] text-ink-3">Undo opens the suggestion again. A file already written stays.</p>}
        </>
      ) : state === "not_now" ? (
        <p role="status" className="text-[13.5px] text-ink-2">{proposal ? `Not now. ${agent} is told it was rejected.` : "Not now. The suggestion comes back if the finding keeps recurring."}
          {!proposal && undoButton}
        </p>
      ) : proposal ? (
        <>
          {/* The agent's words, as data: nothing applies until a person adds it. */}
          <blockquote className="whitespace-pre-wrap border-l-2 border-line pl-3 text-[13.5px] text-ink-2" data-remote="proposal-text">{rule.text ?? message.text ?? ""}</blockquote>
          {rule.why && <p className="text-[12.5px] text-ink-3" data-remote="proposal-why">Why: {rule.why}</p>}
          <p className="text-[12.5px] text-ink-3" data-field="scope">Applies to: {PROPOSED_SCOPE[proposedScope](rule.repo ?? "")}</p>
          <div className="flex gap-2">
            <button type="button" className={main} disabled={waits} onClick={() => void decide("add")}>{busy ? "Saving…" : learning ? "Add the learning" : "Add as a team rule"}</button>
            <button type="button" className={button} disabled={waits} onClick={() => void decide("not_now")}>Not now</button>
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
          <div className="flex gap-2">
            <button type="button" className={main} disabled={waits || (!inbox && !text.trim()) || !rule.suggestion} onClick={() => void decide("add")}>{busy ? "Saving…" : "Add as a team rule"}</button>
            <button type="button" className={button} disabled={waits || !rule.suggestion} onClick={() => void decide("not_now")}>Not now</button>
          </div>
        </>
      )}
      {(error || unread) && <p role="alert" className="text-[12.5px] text-sap">{error || unread}</p>}
    </div>
  );
}
