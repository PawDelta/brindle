import type { ReactElement, ReactNode } from "react";

export function AttachmentCard({ kind, title, facts, action, mono = false }: {
  kind: ReactNode;
  title: string;
  facts?: ReactNode;
  action: ReactElement;
  mono?: boolean;
}): ReactElement {
  return (
    <div className="mt-1.5 flex max-w-[560px] items-center gap-3 rounded-[10px] bg-surface-2 px-3 py-2.5">
      <span className="shrink-0 text-[11px] font-semibold uppercase leading-none tracking-[0.08em] text-ink-3">{kind}</span>
      <div className="min-w-0 flex-1">
        <b className={`block break-words text-sm text-ink${mono ? " font-mono" : ""}`}>{title}</b>
        {facts && <div className="text-xs text-ink-3">{facts}</div>}
      </div>
      <div className="shrink-0">{action}</div>
    </div>
  );
}
