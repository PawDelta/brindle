/* The drawn session view's header (design native-view-r3, critique.md), 48px.
   Left: the agent, its model, its state and for how long. Right: where its requests go (the route:
   "Bedrock us-east-1", "Azure OpenAI", "Ollama"), the tokens it has spent and
   an estimate of what they cost at that route's list price (view._native_meter).
   A model on this machine shows tokens and no cost; an unknown price, tokens
   only. Then the actions the session bar would have (Pause, the ⋯ menu that
   holds "Show raw"), passed in as children. Cost is shown here and nowhere
   else: never in the sidebar. */

import type { ReactNode } from "react";
import type { AgentDTO } from "../../../api/schema";
import { shownStatus, type CliStatus } from "../../../store/overview";
import { StateMark } from "../../../components/StateMark";
import { sessionAppearance } from "../notice";

const hair = "border-[color-mix(in_srgb,var(--line)_70%,transparent)]";

/* 912 · 48.2k · 1.31M */
export function tokenCount(n: number): string {
  if (n < 1000) return String(n);
  if (n < 1_000_000) return `${(n / 1000).toFixed(n < 10_000 ? 1 : 0).replace(/\.0$/, "")}k`;
  return `${(n / 1_000_000).toFixed(2).replace(/\.?0+$/, "")}M`;
}

/* $0.31 · $12.40 · never "$0.00" for a cost that is there. */
export function dollars(usd: number): string {
  if (usd > 0 && usd < 0.01) return "< $0.01";
  return `$${usd.toFixed(2)}`;
}

export interface HeaderProps {
  agent: Pick<AgentDTO, "id" | "status"> & Partial<Pick<AgentDTO, "mode" | "route" | "local" | "tokens_total" | "cost_usd" | "cost_as_of">>;
  /* What the header calls it: "developer", "brindle". */
  name: string;
  /* The model, as the person knows it ("Claude Sonnet 5.5"). */
  model: string;
  status: CliStatus;
  reviewState?: string | null;
  /* How long it has been in that state ("38s"), or null. */
  since: string | null;
  /* Pause or Continue, the ⋯ menu. */
  children?: ReactNode;
}

export function Header({ agent, name, model, status, reviewState, since, children }: HeaderProps) {
  const appearance = sessionAppearance(status, shownStatus(agent),reviewState, agent.mode);
  const cost = !agent.local && agent.cost_usd != null ? dollars(agent.cost_usd) : null;
  const tokens = agent.tokens_total ?? 0;
  const title = agent.local ? "A model on this machine: nothing is billed"
    : cost ? `An estimate from ${agent.route}'s list price${agent.cost_as_of ? ` as of ${agent.cost_as_of}` : ""}, not a bill`
    : "brindle has no price for this model on this route";
  return (
    <header className={`flex h-12 shrink-0 items-center gap-3 border-b ${hair} px-s3 text-[13px]`} data-testid="native-header">
      <span className="truncate font-semibold">{name}</span>
      {model && <span className="truncate text-ink-2">{model}</span>}
      <span className={`ml-1 flex shrink-0 items-center gap-1.5 text-[12.5px] ${appearance.wordClass}`}
            data-testid="native-state" data-state={agent.status} data-needs={status.needs || undefined}>
        <StateMark mark={appearance.mark} fraction={appearance.fraction} label={appearance.mark !== "none" ? status.label : undefined} />
        {status.label}
        {since && <span className="text-ink-3">· {since}</span>}
      </span>
      <span className="flex-1" />
      {agent.route && (
        <span className="flex min-w-0 items-baseline gap-2 text-[12.5px] text-ink-3" title={title} data-testid="native-meter"
              data-local={agent.local || undefined}>
          <span className="truncate" data-testid="native-route">{agent.route}</span>
          <span aria-hidden>·</span>
          <span className="shrink-0 font-mono text-[12px] text-ink-2">
            <span data-testid="native-tokens">{tokenCount(tokens)}</span> tokens
            {cost && (
              <>
                {" "}<span className="text-ink-3">· ≈</span> <span data-testid="native-cost">{cost}</span>
              </>
            )}
          </span>
        </span>
      )}
      {children}
    </header>
  );
}
