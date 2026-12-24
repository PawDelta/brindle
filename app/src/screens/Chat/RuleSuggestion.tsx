/* A suggested team rule in a message, with its scope and Add or Not now (Team chat card r2;
   docs/design/team-chat/spec.md, section 5.8, UC-54, UC-85). The server posts the card once findings from the
   team's machines recur; an outside agent's proposed rule is the same card, marked with the agent's name.
   Nothing applies until a person decides. Scope `repo` writes the rule into this machine's checkout of the
   repository as a learned rule, for the person to commit; `channel` and `org` add it to the org's team rules. */

import { useState, type ReactElement } from "react";
import type { DaemonClient, TeamRuleScopeKind } from "../../api/client";
import type { Route } from "../../routes";
import { main, quiet } from "../../components/ui";
import type { ChatPostDTO } from "../../store/chat";
import { useAccountGuard } from "./Pending";

export interface RuleSuggestionProps {
  message: ChatPostDTO;
  conv: string;
  client: Pick<DaemonClient, "chatDecide">;
  /* Opens Team rules once the rule is added (MessageRow's navigation). */
  navigate?(route: Route): void;
}

type State = { kind: "open" } | { kind: "busy" } | { kind: "added"; committed?: string | null } | { kind: "not_now" } | { kind: "failed"; error: string };

const SCOPES: { id: TeamRuleScopeKind; label: (repo: string) => string }[] = [
  { id: "repo", label: (repo) => `This repository only (${repo || "its repository"}), as a learned rule you commit` },
  { id: "channel", label: () => "This channel's linked repositories" },
  { id: "org", label: () => "Every repository the team works in" },
];

export function RuleSuggestion({ message, conv, client, navigate }: RuleSuggestionProps): ReactElement {
  const { fresh, requireAccount } = useAccountGuard(conv);
  const rule = message.rule ?? {};
  const [text, setText] = useState(rule.text ?? message.text ?? "");
  const [scope, setScope] = useState<TeamRuleScopeKind>("channel");
  const [state, setState] = useState<State>({ kind: "open" });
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
    if (!id || state.kind === "busy" || !fresh()) return;
    setState({ kind: "busy" });
    const body = proposal ? { action, conv } : action === "add" ? { action, scope, text: text.trim(), conv } : { action, conv };
    client.chatDecide(id, body, requireAccount()).then(
      (got) => fresh() && setState(action === "add" ? { kind: "added", committed: got.committed } : { kind: "not_now" }),
      (e: unknown) => fresh() && setState({ kind: "failed", error: e instanceof Error ? e.message : String(e) }),
    );
  };
  const seen = [rule.branches ? `${rule.branches} branch${rule.branches === 1 ? "" : "es"}` : "", rule.people ? `${rule.people} ${rule.people === 1 ? "person" : "people"}` : ""].filter(Boolean);
  const busy = state.kind === "busy";
  const resolved = state.kind === "added" || state.kind === "not_now";
  const proposedLabel = SCOPES.find((s) => s.id === proposedScope)?.label(rule.repo ?? "");
  return (
    <div className="mt-1 border-l-2 border-sap py-0.5 pl-3.5" data-testid="rule-suggestion" data-state={state.kind}
      data-proposal={proposal ?? undefined}>
      {state.kind === "added" ? (
        <div className="flex flex-wrap items-center gap-1.5">
          <p role="status" className="rounded-r-sm border-l-2 border-pass bg-pass-soft px-2.5 py-[3px] text-xs font-semibold text-ink">
            {state.committed ? <>Written to <code className="font-mono text-xs">{state.committed}</code>. Commit it to share it with the repository.</> : "Added as a team rule."}
          </p>
          {!state.committed && navigate && <button type="button" className={`${quiet} px-[9px] text-xs`} onClick={() => navigate({ screen: "knowledge", view: "rules" })}>Open Team rules</button>}
        </div>
      ) : state.kind === "not_now" ? (
        <p role="status" className="w-fit rounded-r-sm border-l-2 border-ink-3 bg-surface-2 px-2.5 py-[3px] text-xs font-semibold text-ink">
          {proposal ? `Not now. ${agent} is told it was rejected.` : "Not now. The suggestion comes back if the finding keeps recurring."}
        </p>
      ) : proposal ? (
        <blockquote className="whitespace-pre-wrap break-words text-sm text-ink" data-remote="proposal-text">{rule.text ?? message.text ?? ""}</blockquote>
      ) : (
        <textarea className="block min-h-12 w-full resize-y border-b border-transparent bg-transparent text-sm text-ink [field-sizing:content] supports-[field-sizing:content]:min-h-0 focus:border-branch focus:outline-none"
          rows={1} aria-label="Rule text"
          maxLength={2000} value={text} disabled={busy} onChange={(e) => setText(e.target.value)} />
      )}
      <p className="mt-0.5 break-words text-xs text-ink-2">
        <b className="font-medium" data-field="proposed-by">{agent ? `${learning ? "Learning" : "Rule"} proposed by ${agent}` : "Suggested team rule"}</b>
        {rule.repo && <> · <span className="font-mono">{rule.repo}</span></>}
        {seen.length > 0 && <> · seen on {seen.join(" by ")}</>}
        {proposal && !resolved && <>
          <span data-field="scope"> · Applies to: {proposedLabel}</span>
          {rule.why && <> · <span className="whitespace-pre-wrap" data-remote="proposal-why">Why: {rule.why}</span></>}
        </>}
      </p>
      {state.kind === "failed" && <p role="alert" className="mt-0.5 text-xs text-sap">{state.error}</p>}
      {!resolved && (
        <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
          <button type="button" className={`${main} px-[9px] text-xs`} disabled={busy || (!proposal && (!text.trim() || !rule.suggestion))}
            onClick={() => decide("add")}>{busy ? "Saving…" : proposal && learning ? "Add the learning" : "Add as a team rule"}</button>
          {!proposal && <select className="min-h-6 max-w-full rounded-[var(--r)] border border-transparent bg-surface-2 px-1.5 py-px text-xs text-ink focus-visible:border-branch"
            aria-label="Applies to" value={scope} disabled={busy}
            onChange={(e) => setScope(e.target.value as TeamRuleScopeKind)}>
            {SCOPES.map((s) => <option key={s.id} value={s.id}>{s.label(rule.repo ?? "")}</option>)}
          </select>}
          <button type="button" className={`${quiet} px-[9px] text-xs`} disabled={busy || (!proposal && !rule.suggestion)}
            onClick={() => decide("not_now")}>Not now</button>
        </div>
      )}
    </div>
  );
}
