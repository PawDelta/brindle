/* The pieces the Agents page's tables share. */

import type { ReactNode } from "react";
import { openExternal } from "../../api/open";
import { plain } from "../../api/wording";
import { mono } from "../../components/ui";
import { COST_MARK, COST_WORDS, type Choice } from "./agents";
import { Mark } from "./Mark";

export const message = (e: unknown) => plain(e instanceof Error ? e.message : String(e));

/* A link-like action in running text. */
export const link = "text-branch underline underline-offset-2";

/* A link that opens in the system browser (api/open.ts), not in the app. */
export function External({ href, className = "underline", children }: { href: string; className?: string; children: ReactNode }) {
  return (
    <a
      href={href}
      className={className}
      onClick={(e) => {
        e.preventDefault();
        void openExternal(href).catch(() => undefined);
      }}
    >
      {children}
    </a>
  );
}

/* An https link in a message is a real link; the text is otherwise as given. */
export function withLinks(text: string): ReactNode[] {
  return text.split(/(https:\/\/[^\s'"<>]*[^\s'"<>.,;:!?)])/g).map((part, i) =>
    i % 2 === 1 ? (
      <External key={i} href={part}>
        {part}
      </External>
    ) : (
      part
    ),
  );
}

export function CostTag({ cost }: { cost: string | null }) {
  if (!cost) return null;
  return (
    <span className={`${mono} text-xs text-ink-3`} title={COST_WORDS[cost]} aria-label={COST_WORDS[cost] ?? cost}>
      {COST_MARK[cost] ?? cost}
    </span>
  );
}

/* A model's effort, as a small boxed tag beside its name. */
export function EffortChip({ effort }: { effort: string | null }) {
  if (!effort) return null;
  return (
    <span className="inline-flex items-center rounded-sm border border-line-strong px-[5px] text-[11px] font-medium leading-[15px] text-ink-2" data-effort={effort}>
      {effort}
    </span>
  );
}

/* A worker named by its model: the engine's display name ("Claude Opus"), or
   a custom profile's own name with its model quieter beside it. */
export function ChoiceName({ c }: { c: Choice }) {
  return (
    <>
      <Mark provider={c.provider} />
      <span className={c.custom ? mono : ""} data-model-name={c.custom ? undefined : c.display}>
        {c.label}
      </span>
      {c.custom && c.model && <span className="text-ink-3">· {c.display}</span>}
      <EffortChip effort={c.effort} />
    </>
  );
}

/* A model in running text: "Claude Sonnet 5.5 · high". */
export const modelLabel = (c: Choice): string => (c.effort ? `${c.label} · ${c.effort}` : c.label);
