/* A preference Brindle can't follow (GET /v1/agents/doctor), shown under the
   size or agent it belongs to, and how it was resolved. */

import { useState } from "react";
import type { AgentDoctorFindingDTO } from "../../api/schema";
import { button, field } from "../../components/ui";
import { taskName } from "./agents";

export interface Outcome {
  /* The row it sits under: a size for a rule, an agent for a pin. */
  agent: string | null;
  size: string;
  state: "resolved" | "acknowledged" | "waiting";
  text: string;
  /* Puts the preference back. */
  undo?(): void;
}

export const findingKey = (f: AgentDoctorFindingDTO): string => `${f.agent ?? "rule"}:${f.sizes.join(",")}:${f.model}`;

/* What each size runs once the preference is gone, as far as the finding can
   say. Its current fallback was worked out with the preference in place, so it
   is named only when it is also the first model Brindle would choose without
   it; "wait" only when there is nothing to choose. */
export function afterRemoval(f: AgentDoctorFindingDTO): string[] {
  return f.sizes.map((s) => {
    const now = f.fallback[s];
    if (now && now === f.alternatives[0]) return now;
    return now || f.alternatives.length > 0 ? "choose" : "wait";
  });
}

/* What runs now instead, per size. */
export function impactOf(f: AgentDoctorFindingDTO, label: (id: string) => string): string {
  if (!f.agent) {
    const now = f.fallback[f.sizes[0]];
    return now ? `Current choice: ${label(now)}.` : "Tasks are waiting for an eligible model.";
  }
  return f.sizes
    .map((s) => (f.fallback[s] ? `${taskName(s)} tasks currently use ${label(f.fallback[s]!)}.` : `${taskName(s)} tasks are waiting for an eligible model.`))
    .join(" ");
}

function Action({ children, help }: { children: React.ReactNode; help: string }) {
  return (
    <div className="flex flex-wrap items-center gap-s1 py-0.5">
      {children}
      <span className="min-w-0 flex-1 text-xs text-ink-2">{help}</span>
    </div>
  );
}

export function IssueCard({ finding, who, label, kept, reopened, busy, onAuto, onReplace, onKeep, onRevisit }: {
  finding: AgentDoctorFindingDTO;
  /* The agent as the page names it; unused for a size's rule. */
  who: string;
  label(id: string): string;
  kept: boolean;
  /* A kept preference the person asked to review again: its choices show at once. */
  reopened: boolean;
  busy: boolean;
  onAuto(): void;
  onReplace(id: string): void;
  onKeep(): void;
  onRevisit(): void;
}) {
  const [other, setOther] = useState("");
  const { agent, sizes } = finding;
  const title = agent ? `${who} cannot use ${label(finding.model)}` : `${taskName(sizes[0])} tasks · Unavailable preference`;
  const impact = impactOf(finding, label);
  const after = afterRemoval(finding);
  const next = after
    .map((id, i) => {
      const task = `${taskName(sizes[i])} tasks`;
      if (id === "choose") return `Brindle will choose for ${task}.`;
      return id === "wait" ? `${task} will still wait.` : `${task} will use ${label(id)}.`;
    })
    .join(" ");
  const auto = [
    after.includes("wait") ? "" : "Recommended. ",
    agent ? "Remove only the pin. " : "Remove this size’s rule. ",
    next,
    finding.alternatives.length === 0 ? " No replacement is available. Connect a provider or review your rules." : "",
  ].join("");
  return (
    <details className={`rounded-md px-s2 py-s1 text-sm text-ink ${kept ? "bg-surface-2" : "bg-here-block"}`} data-testid="issue" data-issue={agent ?? sizes[0]} data-kept={kept} open={reopened || undefined}>
      <summary className="cursor-pointer font-medium">
        {kept ? "Preference kept" : "Review preference"} · {title}
      </summary>
      <p className="pt-1">{finding.reason}</p>
      <p className="pb-2">{impact}</p>
      {kept ? (
        <Action help="Your original preference will apply again when allowed.">
          <button type="button" className={button} onClick={onRevisit}>
            Review choices
          </button>
        </Action>
      ) : (
        <>
          <Action help={auto}>
            <button type="button" className={button} data-action="auto" disabled={busy} onClick={onAuto}>
              Let Brindle choose
            </button>
          </Action>
          {finding.alternatives.length > 0 && (
            <Action help={agent ? "Replace the pin for this agent only." : "Replace the entire rule. Brindle picks a fallback if this model is unavailable."}>
              <select className={field} aria-label={`Choose another model for ${agent ? who : taskName(sizes[0])}`} value={other} onChange={(e) => setOther(e.target.value)}>
                <option value="" disabled>
                  Choose another model…
                </option>
                {finding.alternatives.map((id) => (
                  <option key={id} value={id}>
                    {label(id)}
                  </option>
                ))}
              </select>
              <button type="button" className={button} data-action="replace" disabled={busy || !other} onClick={() => onReplace(other)}>
                Use this model
              </button>
            </Action>
          )}
          <Action help={`${impact} Keep this preference and use it again when available.`}>
            <button type="button" className={button} data-action="keep" disabled={busy} onClick={onKeep}>
              Keep my preference
            </button>
          </Action>
        </>
      )}
    </details>
  );
}

export function OutcomeRow({ outcome, busy }: { outcome: Outcome; busy: boolean }) {
  return (
    <div role="status" data-state={outcome.state} className="flex flex-wrap items-center justify-between gap-s1 rounded-md bg-surface-2 px-s2 py-s1 text-sm font-medium">
      <span>{outcome.text}</span>
      {outcome.undo && (
        <button type="button" className={button} disabled={busy} onClick={outcome.undo}>
          Undo
        </button>
      )}
    </div>
  );
}
