/* An outside agent's proposed rule or learning in a message: its text as the agent wrote it, where it applies,
   and Add or Not now (Team chat card r2; docs/design/team-chat/spec.md, section 5.8, UC-85). The card is the
   agent's, marked with its name, and nothing applies until a person decides. Scope `repo` writes a learning into
   this machine's checkout of the repository, for the person to commit; `channel` and `org` add it to the org's
   team rules. brindle's own suggestions are not shown in chat: they are decided under Team rules in the Library,
   which shares the scope choices and wording exported here. */

import { useState, type ReactElement } from "react";
import { DaemonError, type DaemonClient, type TeamRuleScopeKind } from "../../api/client";
import type { Route } from "../../routes";
import { main, quiet } from "../../components/ui";
import type { ChatPostDTO } from "../../store/chat";
import { useAccountGuard } from "./Pending";

export interface RuleSuggestionProps {
  message: ChatPostDTO;
  conv: string;
  client: Pick<DaemonClient, "chatDecide">;
  /* Opens Team rules (MessageRow's navigation). */
  navigate?(route: Route): void;
}

/* Where an added rule applies, as the choices read: the Library's Suggested group offers the repository and org ones. */
export const RULE_SCOPES: { id: TeamRuleScopeKind; label: (repo: string) => string }[] = [
  { id: "repo", label: (repo) => `This repository only (${repo || "its repository"}), as a learned rule you commit` },
  { id: "channel", label: () => "This channel's linked repositories" },
  { id: "org", label: () => "Every repository the team works in" },
];

/* The scope an added rule has, in a few words. */
export const ADDED_FOR: Record<TeamRuleScopeKind, (repo: string) => string> = {
  repo: (repo) => `${repo || "its repository"} only`,
  channel: () => "this channel's linked repositories",
  org: () => "every repository the team works in",
};

/* Where a finding was seen, in words: "3 branches by Maya Chen". `people` is a list of names from current servers,
   or a count from older ones: one name is shown as is, and an address is counted but never shown as a name. */
export function seenOn(rule: { branches?: number | null; people?: string[] | number | null }): string {
  const listed = Array.isArray(rule.people) ? rule.people.filter((n) => typeof n === "string" && n.trim() !== "") : [];
  const peopleCount = Array.isArray(rule.people) ? listed.length : rule.people ?? 0;
  const named = listed.filter((n) => !n.includes("@"));
  const by = listed.length === 1 && named.length === 1 ? named[0] : peopleCount ? `${peopleCount} ${peopleCount === 1 ? "person" : "people"}` : "";
  return [rule.branches ? `${rule.branches} branch${rule.branches === 1 ? "" : "es"}` : "", by].filter(Boolean).join(" by ");
}

/* Shown when a press found the card already decided (by someone else, or on another screen). */
export const ALREADY_DECIDED = "Someone else decided or undid this first.";

const why = (e: unknown) => (e instanceof Error ? e.message : String(e));

/* brindle's own suggested team rule (not an outside agent's proposal): decided in the Library, never shown in chat. */
export const isTeamSuggestion = (message: ChatPostDTO): boolean =>
  message.kind === "suggestion" && !!message.rule?.suggestion && !message.rule.proposal;

export function RuleSuggestion({ message, conv, client, navigate }: RuleSuggestionProps): ReactElement {
  const { fresh, requireAccount } = useAccountGuard(conv);
  const rule = message.rule ?? {};
  const proposal = rule.proposal ?? "";
  const learning = rule.area === "learnings";
  const proposedScope: TeamRuleScopeKind = learning ? "repo" : rule.scope ?? "repo";
  const agent = rule.proposed_by || (message.by?.kind === "agent" ? message.by.name || message.by.handle || "" : "") || "an outside agent";
  const [decided, setDecided] = useState<{ decision: "not_now" | `add:${TeamRuleScopeKind}`; committed?: string | null } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");          // the last press

  // One press: what it asked for, or why not. Nothing is read back: the answer says what was decided.
  const press = async (action: "add" | "not_now") => {
    if (busy) return;
    if (!fresh()) return setError("The Team chat account changed.");
    setBusy(true);
    setError("");
    try {
      const got = await client.chatDecide(proposal, { action, conv }, requireAccount());
      if (fresh()) setDecided({ decision: action === "not_now" ? "not_now" : `add:${proposedScope}`, committed: got.committed });
    } catch (e) {
      const taken = e instanceof DaemonError && e.code === "already_decided";
      if (fresh()) setError(taken ? ALREADY_DECIDED : why(e));
    }
    if (fresh()) setBusy(false);
  };

  const seen = seenOn(rule);
  const state = decided?.decision === "not_now" ? "not_now" : decided ? "added" : busy ? "busy" : error ? "failed" : "open";
  const addedFor = decided?.decision.startsWith("add:") ? decided.decision.slice(4) as TeamRuleScopeKind : null;
  const proposedLabel = RULE_SCOPES.find((s) => s.id === proposedScope)?.label(rule.repo ?? "");
  return (
    <div className="mt-1 border-l-2 border-sap py-0.5 pl-3.5" data-testid="rule-suggestion" data-state={state}
      data-proposal={proposal}>
      {state === "added" ? (
        <div className="flex flex-wrap items-center gap-1.5">
          <p role="status" className="rounded-r-sm border-l-2 border-pass bg-pass-soft px-2.5 py-[3px] text-xs font-semibold text-ink">
            {decided!.committed ? <>Written to <code className="font-mono text-xs">{decided!.committed}</code>. Commit it to share it with the repository.</>
              : "Added as a team rule."}
            {addedFor && ADDED_FOR[addedFor] && <span data-scope={addedFor}> · {ADDED_FOR[addedFor](rule.repo ?? "")}</span>}
          </p>
          {!decided!.committed && navigate && <button type="button" className={`${quiet} px-[9px] text-xs`} onClick={() => navigate({ screen: "knowledge", view: "rules" })}>Open Team rules</button>}
        </div>
      ) : state === "not_now" ? (
        <div className="flex flex-wrap items-center gap-1.5">
          <p role="status" className="w-fit rounded-r-sm border-l-2 border-ink-3 bg-surface-2 px-2.5 py-[3px] text-xs font-semibold text-ink">
            {`Not now. ${agent} is told it was rejected.`}
          </p>
        </div>
      ) : (
        /* The agent's words, as data: nothing applies until a person adds it. */
        <blockquote className="whitespace-pre-wrap break-words text-sm text-ink" data-remote="proposal-text">{rule.text ?? message.text ?? ""}</blockquote>
      )}
      <p className="mt-0.5 break-words text-xs text-ink-2">
        <b className="font-medium" data-field="proposed-by">{`${learning ? "Learning" : "Rule"} proposed by ${agent}`}</b>
        {rule.repo && <> · <span className="font-mono">{rule.repo}</span></>}
        {seen && <> · seen on {seen}</>}
        {!decided && <>
          <span data-field="scope"> · Applies to: {proposedLabel}</span>
          {rule.why && <> · <span className="whitespace-pre-wrap" data-remote="proposal-why">Why: {rule.why}</span></>}
        </>}
        {!decided && navigate && <> · <button type="button" className="underline underline-offset-2 hover:text-ink" onClick={() => navigate({ screen: "knowledge", view: "rules" })}>All rules</button></>}
      </p>
      {error && <p role="alert" className="mt-0.5 text-xs text-sap">{error}</p>}
      {!decided && (
        <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
          <button type="button" className={`${main} px-[9px] text-xs`} disabled={busy} onClick={() => void press("add")}>{busy ? "Saving…" : learning ? "Add the learning" : "Add as a team rule"}</button>
          <button type="button" className={`${quiet} px-[9px] text-xs`} disabled={busy} onClick={() => void press("not_now")}>Not now</button>
        </div>
      )}
    </div>
  );
}
