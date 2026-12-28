/* First launch's step rail and independently scrolling page. Actions in the
   footer stay in view as tool panels, installer logs and errors expand. */

import { useEffect, useRef, type ReactNode } from "react";
import Logo from "../../components/Logo";
import { quiet } from "../../components/ui";

const steps = [["connect", "Tools"], ["provider-signin", "Sign in"], ["permissions", "Permissions"], ["project", "Project"]];

/* What each passed step settled, shown beside it in the rail; `open` marks one passed unfinished, so it gets no tick. */
export type Results = (string | { text: string; open: boolean } | undefined)[];

export function Frame({ step, standalone = false, narrow = false, kicker, title, lede, count, aside, results, footer, footerNote, onBack, onTools, children }: {
  step: string;
  standalone?: boolean;
  narrow?: boolean;
  kicker?: string;
  title: string;
  lede?: ReactNode;
  count?: string;
  /* A way past the step, beside its title. */
  aside?: ReactNode;
  results?: Results;
  footer?: ReactNode;
  footerNote?: ReactNode;
  onBack?(): void;
  onTools?(): void;
  children: ReactNode;
}) {
  const current = standalone ? -1 : steps.findIndex(([id]) => id === step);
  const column = `mx-auto w-full px-s2 sm:px-s3 ${narrow ? "max-w-[560px]" : "max-w-[688px]"}`;
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (current >= 0) heading.current?.focus({ preventScroll: true });
  }, [current]);
  return (
    <div className={`ink-controls flex h-full min-h-0 flex-col text-ink ${current >= 0 ? "bg-canvas-2 md:flex-row" : "bg-canvas"}`} role="main" aria-label="Set up brindle" data-testid="onboarding" data-step={step}>
      <div className="flex shrink-0 flex-wrap items-center gap-s1 px-2 py-s1 md:w-[216px] md:flex-col md:items-stretch md:gap-0 md:py-4">
        <div className="px-2"><Logo /></div>
        {current >= 0 && (
          <nav className="ml-auto md:ml-0" aria-label="Setup">
            <p aria-hidden className="mx-2 mb-1.5 mt-7 hidden text-[11px] font-semibold uppercase tracking-[0.08em] text-ink-3 md:block">Setup</p>
            <ol className="flex flex-wrap gap-0.5 md:flex-col">
              {steps.map(([id, label], i) => {
                const result = results?.[i];
                const summary = typeof result === "object" ? result.text : result;
                const done = i < current && !(typeof result === "object" && result.open);
                const style = `flex h-8 items-center gap-2 rounded px-2 text-sm ${i === current ? "bg-here text-ink" : done ? "text-ink-2" : "text-ink-3"}`;
                const content = <>
                  <span aria-hidden data-done={done} className={`w-4 text-center font-mono text-xs ${done ? "text-pass" : ""}`}>{done ? "✓" : i + 1}</span>
                  {label}
                  {i < current && summary && <span aria-hidden className="ml-auto hidden min-w-0 truncate text-[11px] text-ink-3 md:block">{summary}</span>}
                </>;
                const go = i === current - 1 ? onBack : i === 0 && current > 1 ? onTools : undefined;
                return <li key={id}>{go ? (
                  <button type="button" className={`${style} w-full text-left hover:bg-surface-2 hover:text-ink`} onClick={go}>{content}</button>
                ) : <span className={style} aria-current={i === current ? "step" : undefined}>{content}</span>}</li>;
              })}
            </ol>
          </nav>
        )}
      </div>
      <div className={`flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-canvas ${current >= 0 ? "rounded-t-[14px] border-line border-t md:my-2 md:mr-2 md:rounded-[14px] md:border md:shadow-[var(--page-shadow)]" : ""}`}>
        <div key={step} className="min-h-0 flex-1 overflow-y-auto [scrollbar-gutter:stable_both-edges]">
          <div className={`${column} flex flex-col pb-4 pt-7`}>
            {kicker && <span className="mb-s2 font-mono text-[11px] uppercase tracking-[0.14em] text-ink-3">{kicker}</span>}
            <div className="flex items-baseline justify-between gap-s1">
              <h1 ref={heading} tabIndex={-1} className="text-[22px] font-semibold leading-7 tracking-[-0.015em] focus:outline-none">{title}</h1>
              {count && <span className="shrink-0 text-[13px] tabular-nums text-ink-3" role="status">{count}</span>}
              {aside}
            </div>
            {lede && <p className="mt-0.5 text-sm text-ink-2">{lede}</p>}
            {children}
          </div>
        </div>
        {footer && (
          <footer className="shrink-0 overflow-hidden border-t border-line [scrollbar-gutter:stable_both-edges]">
            <div className={`${column} grid h-[88px] grid-cols-[minmax(0,1fr)_auto] grid-rows-[1fr_32px] items-center gap-x-3 py-s1 sm:h-15 sm:grid-cols-[72px_minmax(0,1fr)_auto] sm:grid-rows-1`}>
              <div className="col-start-1 row-start-2 sm:row-start-1">
                {onBack && <button type="button" className={`${quiet} -ml-2 min-h-8`} onClick={onBack}>Back</button>}
              </div>
              <div className="col-span-2 col-start-1 row-start-1 text-xs leading-[1.4] text-ink-3 sm:col-span-1 sm:col-start-2">{footerNote}</div>
              <div className="col-start-2 row-start-2 sm:col-start-3 sm:row-start-1">{footer}</div>
            </div>
          </footer>
        )}
      </div>
    </div>
  );
}

export function Spinner() {
  return <span className="size-3.5 shrink-0 animate-spin rounded-full border-2 border-work border-t-transparent" aria-hidden />;
}
