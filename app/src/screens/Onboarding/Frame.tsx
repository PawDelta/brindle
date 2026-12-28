/* First launch's step rail and independently scrolling page. Actions in the
   footer stay in view as tool panels, installer logs and errors expand. */

import { useEffect, useRef, type ReactNode } from "react";
import Logo from "../../components/Logo";
import { quiet } from "../../components/ui";

const steps = [["connect", "Tools"], ["provider-signin", "Sign in"], ["permissions", "Permissions"], ["project", "Project"]];

export function Frame({ step, standalone = false, narrow = false, kicker, title, lede, count, footer, footerNote, onBack, onTools, children }: {
  step: string;
  standalone?: boolean;
  narrow?: boolean;
  kicker?: string;
  title: string;
  lede?: ReactNode;
  count?: string;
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
      <div className="flex shrink-0 flex-wrap items-center gap-s1 px-s2 py-s1 md:w-[216px] md:flex-col md:items-stretch md:py-s2">
        <Logo />
        {current >= 0 && (
          <nav className="ml-auto md:ml-0 md:mt-s2" aria-label="Setup">
            <ol className="flex flex-wrap gap-0.5 md:flex-col">
              {steps.map(([id, label], i) => {
                const style = `flex h-8 items-center gap-1 rounded px-1 text-sm sm:gap-s1 sm:px-s1 ${i === current ? "bg-here text-ink" : "text-ink-3"}`;
                const content = <><span aria-hidden className={i < current ? "text-pass" : "font-mono"}>{i < current ? "✓" : i + 1}</span>{label}</>;
                const go = i === current - 1 ? onBack : i === 0 && current > 1 ? onTools : undefined;
                return <li key={id}>{go ? (
                  <button type="button" className={`${style} w-full hover:bg-here`} onClick={go}>{content}</button>
                ) : <span className={style} aria-current={i === current ? "step" : undefined}>{content}</span>}</li>;
              })}
            </ol>
          </nav>
        )}
      </div>
      <div className={`flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-canvas ${current >= 0 ? "rounded-t-xl border-line border-t md:my-s1 md:mr-s1 md:rounded-xl md:border" : ""}`}>
        <div key={step} className="min-h-0 flex-1 overflow-y-auto [scrollbar-gutter:stable_both-edges]">
          <div className={`${column} flex flex-col gap-s2 py-s3`}>
            {kicker && <span className="font-mono text-[11px] uppercase tracking-[0.14em] text-ink-3">{kicker}</span>}
            <div className="flex items-baseline justify-between gap-s1">
              <h1 ref={heading} tabIndex={-1} className="text-2xl font-semibold tracking-tight focus:outline-none">{title}</h1>
              {count && <span className="shrink-0 text-xs tabular-nums text-ink-3" role="status">{count}</span>}
            </div>
            {lede && <p className="text-[15px] text-ink-2">{lede}</p>}
            {children}
          </div>
        </div>
        {footer && (
          <footer className="shrink-0 border-t border-line [scrollbar-gutter:stable_both-edges]">
            <div className={`${column} grid h-[88px] grid-cols-[minmax(0,1fr)_auto] grid-rows-[1fr_32px] items-center gap-x-s1 py-s1 sm:h-15 sm:grid-cols-[72px_minmax(0,1fr)_auto] sm:grid-rows-1`}>
              <div className="col-start-1 row-start-2 sm:row-start-1">
                {onBack && <button type="button" className={quiet} onClick={onBack}>Back</button>}
              </div>
              <div className="col-span-2 col-start-1 row-start-1 text-xs text-ink-3 sm:col-span-1 sm:col-start-2">{footerNote}</div>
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
