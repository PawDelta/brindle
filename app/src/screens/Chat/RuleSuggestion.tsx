/* A suggested team rule in a message, with its scope and Add or Not now (Team chat card r2;
   docs/design/team-chat/spec.md, section 5.8, UC-54, UC-85). The server posts the card once findings from the
   team's machines recur; an outside agent's proposed rule is the same card, marked with the agent's name.
   Nothing applies until a person decides. Scope `repo` writes the rule into this machine's checkout of the
   repository as a learned rule, for the person to commit; `channel` and `org` add it to the org's team rules.
   What was decided is the server's: the card reads it and keeps only what is typed or being sent, and offers
   nothing while it can't be read. Undo removes the team rule an Add wrote and opens the card again for
   everyone; a written file stays. An agent's proposal has no Undo. */

import { useEffect, useRef, useState, type ReactElement } from "react";
import { DaemonError, type ChatSuggestion, type DaemonClient, type TeamRuleScope, type TeamRuleScopeKind } from "../../api/client";
import type { Route } from "../../routes";
import { main, quiet } from "../../components/ui";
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
     card's own). `decided` runs once a decision is taken. */
  inbox?: { decided(): void };
}

/* What was decided. `rule` is left out when set from a press's answer, which doesn't carry it: not yet read,
   unlike `null`, which says there is no such rule. An agent's proposal has nothing to read: its state is only
   what this card itself did. */
type Said = Omit<ChatSuggestion, "rule"> & { rule?: ChatSuggestion["rule"] };
const UNDECIDED: Said = { decision: null };

const SCOPES: { id: TeamRuleScopeKind; label: (repo: string) => string }[] = [
  { id: "repo", label: (repo) => `This repository only (${repo || "its repository"}), as a learned rule you commit` },
  { id: "channel", label: () => "This channel's linked repositories" },
  { id: "org", label: () => "Every repository the team works in" },
];

/* The scope an added rule has, in a few words. */
const ADDED_FOR: Record<TeamRuleScopeKind, (repo: string) => string> = {
  repo: (repo) => `${repo || "its repository"} only`,
  channel: () => "this channel's linked repositories",
  org: () => "every repository the team works in",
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

  const [known, setKnown] = useState<Said | undefined>(proposal ? UNDECIDED : undefined);   // none: unknown
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");          // the last press
  const [unread, setUnread] = useState("");        // the last read
  const [reading, setReading] = useState(false);
  const [editing, setEditing] = useState(false);   // the text shows as message text until the person adds the rule
  const asked = useRef(0);
  // Read again when the Inbox says this card's row turned (someone decided or undid), on a new connection, and
  // when Team chat's link to the server changes.
  const waiting = useAppState((s) => s.inbox.find((i) => i.chat?.suggestion === rule.suggestion && i.chat?.conv === conv)?.chat?.waiting);
  const opened = useAppState((s) => s.connectionOpens);
  const link = useAppState((s) => s.chat.link);
  const read = async () => {
    if (proposal || !rule.suggestion || !fresh()) return;
    const ask = ++asked.current;                   // only the newest read's answer is shown
    setReading(true);
    try {
      const got = await client.chatSuggestion(rule.suggestion, conv, requireAccount());
      if (ask !== asked.current || !fresh()) return;
      setKnown(got);
      setUnread("");
    } catch (e) {
      if (ask !== asked.current || !fresh()) return;
      setUnread(why(e));
      setKnown((was) => (was?.decision ? was : undefined));     // never the open card on a failed read
    } finally {
      if (ask === asked.current) setReading(false);
    }
  };
  useEffect(() => {
    void read();
    return () => void asked.current++;
  }, [client, conv, rule.suggestion, proposal, waiting, opened, link]);
  // Each decision (or its undo) puts the card back to plain text, so reopening it takes the explicit edit step again.
  useEffect(() => setEditing(false), [known?.decision]);

  // One press: what it asked for, or why not, and then what the server now says.
  const press = async (act: () => Promise<void>) => {
    if (busy) return;
    if (!fresh()) return setError("The Team chat account changed.");
    setBusy(true);
    setError("");
    try {
      await act();
    } catch (e) {
      const taken = e instanceof DaemonError && e.code === "already_decided";
      if (taken && current()) inbox?.decided();     // decided all the same: the row is read
      if (fresh()) setError(taken ? "Someone else decided or undid this first." : why(e));
    }
    // Whatever was answered, the card shows what the server now has.
    await read();
    if (fresh()) setBusy(false);
  };

  const decide = (action: "add" | "not_now") => press(async () => {
    if (!id || !known) return;
    const account = requireAccount();
    const body = action === "add" && !proposal ? { action, scope, ...(inbox ? {} : { text: text.trim() }), conv } : { action, conv };
    const got = await client.chatDecide(id, proposal ? body : { ...body, expect_undecided: true }, account);
    // Shown from the answer at once, so a read that then fails can't show the card as open.
    if (fresh()) setKnown({ decision: action === "not_now" ? "not_now" : `add:${proposal ? proposedScope : scope}`, committed: got.committed });
    if (current()) inbox?.decided();              // also when the row has moved and this card is gone
  });

  // Removes the rule only as the card shows it, checked against the server's current list, then opens the card.
  // Both go on if the screen is left meanwhile: the person asked for both.
  const undo = () => press(async () => {
    if (!id || !known) return;
    const account = requireAccount();
    const added = known.rule;
    if (added) {
      const latest = await client.chatRules(account, { fresh: true });
      if (latest.stale) throw new Error("brindle couldn't read the team rules just now. Try again.");
      const now = latest.rules.find((r) => r.name === added.name);
      if (now && (now.text !== added.text || !sameScope(now.scope, added.scope))) {
        throw new Error("The rule has been changed since. Remove it under Team rules.");
      }
      if (now && current()) await client.chatDeleteRule(now.name, account, latest.version);
    }
    if (!known.decision || !current()) return;
    await client.chatDecide(id, { action: "undo", expect: known.decision, conv }, account);
    if (fresh()) setKnown(UNDECIDED);
  });

  /* `people` is a list of names from current servers, or a count from older ones: one name is shown as is. */
  // Everyone counts; an address is counted but never shown as a name.
  const listed = Array.isArray(rule.people) ? rule.people.filter((n) => typeof n === "string" && n.trim() !== "") : [];
  const peopleCount = Array.isArray(rule.people) ? listed.length : rule.people ?? 0;
  const named = listed.filter((n) => !n.includes("@"));
  const seenBy = listed.length === 1 && named.length === 1 ? named[0] : peopleCount ? `${peopleCount} ${peopleCount === 1 ? "person" : "people"}` : "";
  const seen = [rule.branches ? `${rule.branches} branch${rule.branches === 1 ? "" : "es"}` : "", seenBy].filter(Boolean);
  const decision = known?.decision ?? null;
  const resolved = !!decision;
  const state = decision === "not_now" ? "not_now" : decision ? "added" : busy ? "busy" : error ? "failed" : known ? "open" : unread ? "unread" : "checking";
  const inRepo = decision === "add:repo" && !proposal;       // a proposal's library item is none of these
  const removed = resolved && !proposal && !inRepo && known?.rule === null;
  const proposedLabel = SCOPES.find((s) => s.id === proposedScope)?.label(rule.repo ?? "");
  const addedFor = !removed && decision?.startsWith("add:") ? decision.slice(4) as TeamRuleScopeKind : null;
  const undoButton = !proposal && <button type="button" className={`${quiet} px-[9px] text-xs`} disabled={busy} data-action="undo" onClick={() => void undo()}>Undo</button>;
  return (
    <div className="mt-1 border-l-2 border-sap py-0.5 pl-3.5" data-testid="rule-suggestion" data-state={state}
      data-proposal={proposal ?? undefined}>
      {state === "added" ? (
        <>
          <div className="flex flex-wrap items-center gap-1.5">
            <p role="status" className="rounded-r-sm border-l-2 border-pass bg-pass-soft px-2.5 py-[3px] text-xs font-semibold text-ink">
              {known!.committed ? <>Written to <code className="font-mono text-xs">{known!.committed}</code>. Commit it to share it with the repository.</>
                : inRepo ? "Added for the repository, but it isn't in this machine's checkout. If it was yours to add, Undo and add it again."
                : removed ? "The rule added here has since been removed." : "Added as a team rule."}
              {addedFor && ADDED_FOR[addedFor] && <span data-scope={addedFor}> · {ADDED_FOR[addedFor](rule.repo ?? "")}</span>}
            </p>
            {undoButton}
            {!known!.committed && !inRepo && navigate && <button type="button" className={`${quiet} px-[9px] text-xs`} onClick={() => navigate({ screen: "knowledge", view: "rules" })}>Open Team rules</button>}
          </div>
          {inRepo && <p className="mt-0.5 text-xs text-ink-2">Undo opens the suggestion again. A file already written stays.</p>}
        </>
      ) : state === "not_now" ? (
        <div className="flex flex-wrap items-center gap-1.5">
          <p role="status" className="w-fit rounded-r-sm border-l-2 border-ink-3 bg-surface-2 px-2.5 py-[3px] text-xs font-semibold text-ink">
            {proposal ? `Not now. ${agent} is told it was rejected.` : "Not now. The suggestion comes back if the finding keeps recurring."}
          </p>
          {undoButton}
        </div>
      ) : !known ? (
        <p role="status" className="text-sm text-ink-2">{unread ? "Couldn't read what was decided." : "Reading what was decided…"}
          {unread && <button type="button" className={`${quiet} ml-2 px-[9px] text-xs`} disabled={reading} onClick={() => void read()}>Try again</button>}
        </p>
      ) : proposal ? (
        /* The agent's words, as data: nothing applies until a person adds it. */
        <blockquote className="whitespace-pre-wrap break-words text-sm text-ink" data-remote="proposal-text">{rule.text ?? message.text ?? ""}</blockquote>
      ) : !inbox && (editing ? (
        <textarea className="block min-h-12 w-full resize-y border-b border-transparent bg-transparent text-sm text-ink [field-sizing:content] supports-[field-sizing:content]:min-h-0 focus:border-ink focus:outline-none"
          rows={1} aria-label="Rule text"
          maxLength={2000} value={text} disabled={busy} onChange={(e) => setText(e.target.value)} />
      ) : (
        <p className="whitespace-pre-wrap break-words text-sm text-ink" data-testid="rule-text">{text}</p>
      ))}
      <p className="mt-0.5 break-words text-xs text-ink-2">
        <b className="font-medium" data-field="proposed-by">{agent ? `${learning ? "Learning" : "Rule"} proposed by ${agent}` : "Suggested team rule"}</b>
        {rule.repo && <> · <span className="font-mono">{rule.repo}</span></>}
        {seen.length > 0 && <> · seen on {seen.join(" by ")}</>}
        {proposal && !resolved && <>
          <span data-field="scope"> · Applies to: {proposedLabel}</span>
          {rule.why && <> · <span className="whitespace-pre-wrap" data-remote="proposal-why">Why: {rule.why}</span></>}
        </>}
        {!resolved && !inbox && navigate && <> · <button type="button" className="underline underline-offset-2 hover:text-ink" onClick={() => navigate({ screen: "knowledge", view: "rules" })}>All rules</button></>}
      </p>
      {/* A team rule this card wrote, whatever was decided: Undo removes it, and so does this while the card is open. */}
      {known?.rule && (
        <p className="mt-0.5 whitespace-pre-wrap text-xs text-ink-2">
          <span data-remote="rule-text">{known.rule.text}</span>
          {!decision && <button type="button" className={`${quiet} ml-2 px-[9px] text-xs`} disabled={busy} data-action="remove-rule" onClick={() => void undo()}>Remove this rule</button>}
        </p>
      )}
      {(error || unread) && <p role="alert" className="mt-0.5 text-xs text-sap">{error || unread}</p>}
      {!resolved && (
        <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
          <button type="button" className={`${main} px-[9px] text-xs`} disabled={busy || !known || (!proposal && ((!inbox && !text.trim()) || !rule.suggestion))}
            onClick={() => (!proposal && !inbox && !editing ? setEditing(true) : void decide("add"))}>{busy ? "Saving…" : proposal && learning ? "Add the learning" : "Add as a team rule"}</button>
          {!proposal && known && <select className="min-h-6 max-w-full rounded-[var(--r)] border border-transparent bg-surface-2 px-1.5 py-px text-xs text-ink focus-visible:border-ink"
            aria-label="Applies to" value={scope} disabled={busy}
            onChange={(e) => setScope(e.target.value as TeamRuleScopeKind)}>
            {SCOPES.map((s) => <option key={s.id} value={s.id}>{s.label(rule.repo ?? "")}</option>)}
          </select>}
          <button type="button" className={`${quiet} px-[9px] text-xs`} disabled={busy || !known || (!proposal && !rule.suggestion)}
            onClick={() => void decide("not_now")}>Not now</button>
          {!proposal && !inbox && known && <p className="basis-full text-xs text-ink-3">
            {scope === "repo"
              ? "Adding it writes it into this machine's checkout, for you to commit. Widen it if it holds everywhere."
              : "Adding it shares it with every member's agents. Any member can edit or remove it under Team rules in the Library."}
          </p>}
        </div>
      )}
    </div>
  );
}
