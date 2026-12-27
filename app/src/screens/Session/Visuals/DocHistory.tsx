/* Two lists whose data comes from elsewhere:
   - History: one timeline of what happened to the doc, newest first (revisions, freezes, reopens,
     sign-offs, shares), each with who, when and what it touched. Until the reader is given the
     events (`events` null), the tab says where they will come from.
   - Work items: the tracker items (Azure Boards, Jira) linked to the design's tasks and passages,
     under the Tasks tab. Until given (`items` null), the tab says so. */

import { createContext, useCallback, useContext, useEffect, useId, useRef, useState, type CSSProperties, type ReactNode } from "react";
import type { DocHistoryEntry, DocRevisionComparison } from "../../../api/client";
import type { PlanLastReleaseDTO } from "../../../api/schema";
import { button, label, main, quiet } from "../../../components/ui";
import { StateMark } from "../../../components/StateMark";
import { HistoryPage, revisionCount, type HistoryPageOptions } from "./HistoryPage";

export interface HistoryEvent {
  id: string;
  kind: "revision" | "freeze" | "reopen" | "sign_off" | "changes" | "share" | "pick" | "built" | "passed" | "released" | "returned";
  /* "Dana Okafor signed version 2", with who in bold: `lead`, `who` then `what` ("Passed to **Jon**"). */
  lead?: string;
  who: string;
  /* A release's time (its event's `since`): the plan's last release, when it is this one, adds an admin's reason. */
  releasedAt?: number;
  brindle?: boolean;
  what: string;
  /* When, as the reader shows it ("Today 14:31"), and what else to say under it. */
  when: string;
  at: number;
  detail?: string;
  /* A revision's number: picking it shows what it changed in the doc. */
  rev?: number;
  saved?: boolean;
  discarded?: boolean;
}

export interface WorkItem {
  key: string;
  title: string;
  /* The tracker's own word for its state ("Active", "New", "Closed") and when it was read. */
  state: string;
  done?: boolean;
  active?: boolean;
  url?: string;
  /* What it was made from: a task of the split, or a passage. */
  from?: string;
}

function DocHistory({ events, latest, actions }: {
  events: HistoryEvent[] | null;
  latest: number;
  actions(rev: number): ReactNode;
}) {
  if (!events) {
    return (
      <div className="grid gap-1.5 px-3.5 py-3 text-ink-3" data-testid="doc-history" data-state="pending">
        <span className={`${label} text-[11px]`}>History</span>
        <p>Every revision, freeze, reopen and approval will be listed here in order, with who and when. Pick a revision to see what changed.</p>
      </div>
    );
  }
  if (events.length === 0) return <p className="px-3.5 py-3 text-ink-3" data-testid="doc-history" data-state="empty">Nothing has happened to this plan yet.</p>;
  return (
    <ol className="m-0 list-none px-3.5 py-1.5" data-testid="doc-history" data-state="ready">
      {events.map((e) => {
        const rev = e.rev;
        const current = rev === latest;
        const body = (
          <div className="grid gap-1.5 py-2.5 pr-2.5">
            <span>{e.lead}<b className="font-medium text-ink">{e.lead && e.who === "You" ? "you" : e.who}</b>{e.what ? ` ${e.what}` : ""}</span>
            <span className="text-[11.5px] text-ink-3">{[e.when, e.detail].filter(Boolean).join(" · ")}</span>
            {current ? <span className="text-[11.5px] text-ink-2">Current</span> : rev != null && rev < latest && actions(rev)}
          </div>
        );
        return (
          <li key={e.id} className="grid grid-cols-[18px_minmax(0,1fr)] gap-x-2.5" data-kind={e.kind} data-revision={rev} aria-current={current || undefined}>
            <span className="relative w-px justify-self-center bg-line-strong">
              {e.kind === "sign_off" && <StateMark mark="done" label="Signed off" className="absolute -left-1 top-[15px]" />}
              {e.kind === "freeze" && <StateMark mark="waiting" label="Locked for approval" className="absolute -left-1 top-[15px]" />}
            </span>
            {body}
          </li>
        );
      })}
    </ol>
  );
}

/* The plan's last release, from its Library ownership block (the reader's ownership strip): the
   timeline's line for that release names an admin's reason, which the history itself doesn't keep. */
export const LastRelease = createContext<PlanLastReleaseDTO | null>(null);

export interface HistoryClient {
  planHistory(id: string): Promise<{ events: DocHistoryEntry[] }>;
  planRevisionChanges(id: string, rev: number): Promise<DocRevisionComparison>;
}

/* `choiceOf` names a pick (its option, on its decision) as the plan on screen has them. */
export function historyEvents(entries: DocHistoryEntry[], choiceOf?: (decision: string, option: string) => string | undefined): HistoryEvent[] {
  // An update to match the code that finished by itself is recorded twice, as `as_built:<rev>` and
  // as that revision's verdict: the first is its one line.
  const updated = new Set(entries.flatMap((e) => (e.id.startsWith("as_built:") ? [e.id.replace("as_built", "verdict")] : [])));
  return entries.filter((e) => !updated.has(e.id)).sort((a, b) => b.at - a.at || b.id.localeCompare(a.id, undefined, { numeric: true })).map((e) => ({
    id: e.id, kind: e.kind,
    // A build from the board is recorded under the account that built it, which is this machine's.
    who: e.id.startsWith("as_built:") ? "brindle" : e.actor === "person" || e.kind === "built" || e.kind === "returned" ? "You" : e.actor === "supervisor" ? "brindle" : e.actor.replace(/^teammate:/, ""),
    brindle: e.actor === "supervisor" || e.id.startsWith("as_built:"),
    lead: e.kind === "passed" ? "Passed to " : e.kind === "released" ? "Released by " : undefined,
    releasedAt: e.kind === "released" ? Number(e.id.split(":")[1]) || undefined : undefined,
    what: e.id.startsWith("as_built:") ? "updated the plan to match the code"
      : e.kind === "built" ? "built this plan from the Library board"
      : e.kind === "returned" ? "have this plan back: it is yours again"
      : e.kind === "passed" || e.kind === "released" ? ""
      : e.kind === "revision" ? `made revision ${e.rev} · ${e.source ?? "edit"}`
      : e.kind === "freeze" ? `froze version ${e.version} for approval`
      : e.kind === "reopen" ? `reopened version ${e.version} · approvals withdrawn`
      : e.kind === "sign_off" ? `approved ${e.version == null ? `revision ${e.rev}` : `version ${e.version}`}`
      : e.kind === "pick" ? `picked ${(e.decision && e.option && choiceOf?.(e.decision, e.option)) || "an option"}${e.after_approval ? " after approving" : ""}`
      : "requested changes",
    at: e.at, when: `${e.observed ? "Observed " : ""}${new Date(e.at * 1000).toLocaleString()}`, detail: e.changed?.join(", "),
    rev: e.kind === "revision" ? e.rev ?? undefined : undefined, discarded: e.discarded,
  }));
}

/* Pass onCompare to show history in the document pane, or render a read-only preview here. */
export function DocumentHistory({ client, planId, latest, refresh, enabled = true, onCompare, onOpenPage, page, nameOf, choiceOf, restore }: {
  client: HistoryClient; planId: string; latest: number; refresh?: unknown; enabled?: boolean;
  nameOf?(sub: string): string;
  choiceOf?(decision: string, option: string): string | undefined;
  onCompare?(comparison: DocRevisionComparison | null, close: () => void): void;
  onOpenPage?(): void;
  page?: HistoryPageOptions & { onView(comparison: DocRevisionComparison): void };
  restore?: { blocked?: string; busy?: boolean; run(rev: number, from: number): Promise<boolean> };
}) {
  const [events, setEvents] = useState<HistoryEvent[] | null>(null);
  const lastRelease = useContext(LastRelease);
  const [comparison, setComparison] = useState<DocRevisionComparison | null>(null);
  const [error, setError] = useState(false);
  const [compareError, setCompareError] = useState(false);
  const [selection, setSelection] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [confirmation, setConfirmation] = useState<{ client: HistoryClient; planId: string; latest: number; from: number; failed?: boolean } | null>(null);
  const restoring = useRef(false);
  const [saving, setSaving] = useState(false);
  const blockedId = useId();
  const confirmationId = useId();
  const loaded = useRef<{ client: HistoryClient; planId: string; refresh: unknown } | null>(null);
  const request = useRef(0);
  const compareCallback = useRef(onCompare);
  compareCallback.current = onCompare;
  const choice = useRef(choiceOf);
  choice.current = choiceOf;
  const identity = useRef({ client, planId });
  identity.current = { client, planId };
  const close = useCallback(() => {
    request.current++;
    setLoading(false);
    setComparison(null);
    compareCallback.current?.(null, close);
  }, []);
  useEffect(() => { setConfirmation(null); }, [client, planId, latest, enabled, restore?.blocked]);
  // Comparisons are immutable: reloading the timeline must not cancel or close one.
  useEffect(() => {
    close();
    setSelection(null);
    setCompareError(false);
    return () => { request.current++; compareCallback.current?.(null, close); };
  }, [client, planId, close]);
  useEffect(() => {
    if (!enabled || (loaded.current?.client === client && loaded.current.planId === planId && Object.is(loaded.current.refresh, refresh))) return;
    let active = true;
    if (loaded.current?.client !== client || loaded.current.planId !== planId) {
      loaded.current = null;
      setEvents(null);
    }
    setError(false);
    void client.planHistory(planId).then((result) => {
      if (active && identity.current.client === client && identity.current.planId === planId) {
        loaded.current = { client, planId, refresh };
        setEvents(historyEvents(result.events, (decision, option) => choice.current?.(decision, option)));
      }
    }, () => { if (active && identity.current.client === client && identity.current.planId === planId) setError(true); });
    return () => { active = false; };
  }, [client, planId, refresh, enabled]);
  const pick = useCallback(async (rev: number) => {
    const sequence = ++request.current;
    const isCurrent = () => request.current === sequence && identity.current.client === client && identity.current.planId === planId;
    setCompareError(false); setLoading(true);
    try {
      const result = await client.planRevisionChanges(planId, rev);
      if (!isCurrent()) return;
      setComparison(result); compareCallback.current?.(result, close);
    } catch {
      if (isCurrent()) setCompareError(true);
    } finally {
      if (isCurrent()) setLoading(false);
    }
  }, [client, planId, close]);
  const selected = page ? events?.find((e) => e.rev != null && e.rev === selection)
    ?? events?.find((e) => e.rev != null && !e.discarded) : undefined;
  const selectedRev = selected?.rev;
  useEffect(() => {
    if (selectedRev != null) void pick(selectedRev);
  }, [selectedRev, pick]);
  const confirm = async (rev: number, from: number) => {
    if (!enabled || !restore || restore.blocked || restore.busy || restoring.current || latest !== rev) return;
    const sequence = request.current;
    restoring.current = true;
    setSaving(true);
    try {
      const done = await restore.run(rev, from);
      if (request.current === sequence && identity.current.client === client && identity.current.planId === planId) {
        if (done) {
          setConfirmation(null);
          close();
          setSelection(null);
        } else if (page) {
          setConfirmation((current) => current && { ...current, failed: true });
        }
      }
    } finally {
      restoring.current = false;
      setSaving(false);
    }
  };
  const actions = (rev: number, view: () => void, viewDisabled = false) => {
    const confirming = confirmation?.from === rev && confirmation.latest === latest &&
      confirmation.client === client && confirmation.planId === planId && !restore?.blocked;
    return <>
      <div className="flex items-center gap-1.5">
        <button type="button" className={`${button} text-xs`} disabled={saving || viewDisabled} aria-pressed={page ? undefined : comparison?.revision.rev === rev} onClick={() => { setConfirmation(null); view(); }}>View</button>
        {restore && rev < latest && <button type="button" className={`${button} text-xs`} disabled={!!restore.blocked || restore.busy || saving}
          aria-describedby={restore.blocked ? blockedId : undefined} aria-expanded={confirming}
          onClick={() => setConfirmation({ client, planId, latest, from: rev })}>Restore</button>}
      </div>
      {restore && confirming && <div role="dialog" aria-labelledby={confirmationId} aria-busy={saving}
        className="my-1 grid gap-2 rounded-md border border-line-strong bg-canvas p-3 shadow-md">
        <b id={confirmationId} className="text-ink">{`Restore rev ${rev} as rev ${latest + 1}?`}</b>
        <p className="text-ink-2">{`Rev ${latest + 1} gets the content of rev ${rev}. Earlier revisions stay in History.`}</p>
        {confirmation.failed && !saving && <p role="alert" className="text-fail">Restore could not be confirmed.</p>}
        <div className="flex justify-end gap-2">
          <button type="button" className={button} disabled={saving} onClick={() => setConfirmation(null)}>Cancel</button>
          <button type="button" className={main} disabled={saving || restore.busy} onClick={() => void confirm(latest, rev)}>Restore</button>
        </div>
      </div>}
    </>;
  };
  const named = (e: HistoryEvent) => ({ ...e, who: e.brindle || e.who === "You" ? e.who : nameOf?.(e.who) ?? "A teammate",
    detail: e.releasedAt != null && lastRelease?.reason && lastRelease.at === e.releasedAt
      ? [e.detail, `an admin's release · reason: ${lastRelease.reason}`].filter(Boolean).join(" · ") : e.detail });
  const namedEvents = events?.map(named) ?? null;
  if (page) {
    const preview = !loading && !compareError && comparison?.revision.rev === selectedRev ? comparison : null;
    return <HistoryPage {...page} events={namedEvents} latest={latest} selected={selected && named(selected)}
      onSelect={(rev) => {
        if (rev === selectedRev) return;
        close();
        setCompareError(false);
        setConfirmation(null);
        setSelection(rev);
      }} error={error} compareError={compareError}
      actions={selectedRev == null ? null : actions(selectedRev, () => { if (preview) page.onView(preview); }, !preview)}
      blocked={restore?.blocked && <p id={blockedId} className="rounded border border-line bg-canvas-2 px-3 py-2 text-sm text-ink-2">{restore.blocked}</p>}
      preview={preview && <DocHistoryComparison key={preview.revision.rev} comparison={preview} preview />} />;
  }

  return <div className="flex min-h-0 flex-col" aria-busy={loading}>
    <div className={onOpenPage ? "min-h-0 overflow-y-auto" : undefined} data-testid="history-scroll">
      {(error || compareError) && <p role="alert" className="px-3.5 py-3 text-fail">History could not be loaded.</p>}
      <DocHistory events={namedEvents} latest={latest} actions={(rev) => actions(rev, () => void pick(rev))} />
    </div>
    {(onOpenPage || restore?.blocked) && <div className="shrink-0 border-t border-line px-3.5 py-2.5" data-testid="history-footer">
      {restore?.blocked && <p id={blockedId} className="pb-2 text-xs text-ink-3">{restore.blocked}</p>}
      {onOpenPage && <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs text-ink-3">{events && revisionCount(events)}</span>
        <button type="button" className={`${button} ml-auto text-xs`} onClick={() => { close(); onOpenPage(); }}>Open full history</button>
      </div>}
    </div>}
    {comparison && (onCompare
      ? <button type="button" className={quiet} onClick={close}>Back to the latest</button>
      : <DocHistoryComparison key={comparison.revision.rev} comparison={comparison} onClose={close} />)}
  </div>;
}

/* Render in the reader's document pane: the complete revision, with deletions retained in place.
   Text is escaped by React, including SVG and diagram source in historical changes. */
/* `zoom`: the reader's zoom (DocZoom.tsx), applied to the sections below the toolbar, which stays its size. */
export function DocHistoryComparison({ comparison, onClose, zoom, preview = false, initialOriginal = false }: {
  comparison: DocRevisionComparison; onClose?(): void; zoom?: { level: number; style: CSSProperties | undefined };
  preview?: boolean; initialOriginal?: boolean;
}) {
  const { revision, previous, changes } = comparison;
  const [active, setActive] = useState(0);
  const baselineAvailable = comparison.baseline_available ?? (previous != null || revision.rev === 1);
  const [showOriginal, setShowOriginal] = useState(initialOriginal);
  const original = showOriginal || !baselineAvailable;
  const blocks = useRef(new Map<string, HTMLElement>());
  const targets = changes.flatMap((change) => change.spans.length
    ? change.spans.map((_, span) => ({ section: change.section, span: span as number | null }))
    : [{ section: change.section, span: null }]);
  const jump = (index: number) => {
    setActive(index);
    const target = targets[index];
    (blocks.current.get(`${target.section}:${target.span}`) ?? blocks.current.get(target.section))?.scrollIntoView?.({ block: "center" });
  };
  const sections: { id: string; title: string; markdown: string }[] = preview ? changes.map(({ section, before, after }) => ({
    id: section, title: after?.title ?? before?.title ?? section, markdown: after?.markdown ?? before?.markdown ?? "",
  })) : [...(comparison.document ?? [
    { id: "lede", title: "Overview", markdown: revision.lede }, ...revision.sections,
  ])];
  for (const change of changes) {
    if (!preview && !change.after && change.before && !original) sections.push({ id: change.section, ...change.before });
  }
  const text = (id: string, markdown: string): ReactNode => {
    const change = changes.find((c) => c.section === id);
    if (original || !change) return markdown;
    const result: ReactNode[] = [];
    const body = change.after?.markdown ?? "";
    // Engine offsets count Unicode code points; JavaScript string offsets count UTF-16 units.
    const characters = Array.from(body);
    const context = 120;
    const slice = (start: number, end?: number) => characters.slice(start, end).join("");
    if (preview && change.spans.length === 0) return characters.length > 2 * context
      ? `${characters.slice(0, 2 * context).join("")}…` : body;
    let position = 0;
    change.spans.forEach((span, i) => {
      if (preview && i === 0 && span.start > context) {
        result.push(`…${slice(span.start - context, span.start)}`);
      } else if (preview && span.start - position > 2 * context) {
        result.push(`${slice(position, position + context)}…${slice(span.start - context, span.start)}`);
      } else {
        result.push(slice(position, span.start));
      }
      result.push(<span key={i} data-active-change={targets[active]?.section === id && targets[active]?.span === i}
        ref={(node) => { if (node) blocks.current.set(`${id}:${i}`, node); else blocks.current.delete(`${id}:${i}`); }}>
        {span.before && <del className="bg-fail-soft text-fail">{span.before}</del>}
        {span.after && <ins className="bg-pass-soft text-pass no-underline">{span.after}</ins>}
      </span>);
      position = span.end;
    });
    result.push(preview && characters.length - position > context
      ? `${slice(position, position + context)}…` : slice(position));
    return result;
  };
  return <section aria-label="Revision comparison" data-revision={revision.rev} data-state={!baselineAvailable ? "unavailable-baseline" : original ? "original" : "changes"}>
    {preview ? <p className="my-2 text-sm text-ink-2">
      {previous ? `Changes since revision ${previous.rev}` : baselineAvailable ? "First revision" : "Earlier revision unavailable"}
    </p> : <div className="flex flex-wrap items-center gap-2 border-b border-line p-3">
      <b>{`Revision ${revision.rev}${previous ? ` against revision ${previous.rev}` : baselineAvailable ? " · first revision" : " · earlier revision unavailable"}`}</b>
      <button type="button" className={quiet} disabled={original || active === 0 || !targets.length} onClick={() => jump(active - 1)}>Previous change</button>
      <button type="button" className={quiet} disabled={original || active >= targets.length - 1} onClick={() => jump(active + 1)}>Next change</button>
      <button type="button" className={quiet} disabled={!baselineAvailable} onClick={() => setShowOriginal(!showOriginal)}>{!baselineAvailable ? "Comparison unavailable" : original ? "Show changes" : "Open revision as it was"}</button>
      <button type="button" className={quiet} onClick={onClose}>Back to the latest</button>
    </div>}
    <div data-testid="revision-body" data-zoom={zoom?.level ?? 1} style={zoom?.style}>
    {preview && baselineAvailable && changes.length === 0 && <p className="text-sm text-ink-3">No passages changed.</p>}
    {sections.map((s) => {
      const change = changes.find((c) => c.section === s.id);
      return <section key={s.id} ref={(node) => { if (node) blocks.current.set(s.id, node); else blocks.current.delete(s.id); }}
        className={preview ? "border-t border-line py-4" : "p-3"} data-section={s.id} data-changed={!!change} data-active={!preview && !original && targets[active]?.section === s.id}>
        <h3 className={preview ? "font-serif text-lg font-semibold text-ink" : undefined}>{!original && change && change.before?.title !== change.after?.title
          ? <>{change.before && <del className="text-fail">{change.before.title}</del>}{" "}{change.after && <ins className="text-pass no-underline">{change.after.title}</ins>}</>
          : s.title}</h3>
        {!original && change && <p className="text-ink-3">{!change.after ? "Section removed" : !change.before ? "Section added" : "Section changed"}</p>}
        <div className={`whitespace-pre-wrap break-words${preview ? " mt-2 font-serif leading-relaxed text-ink-2" : ""}`}>{text(s.id, s.markdown)}</div>
        {!original && change && change.before?.caption !== change.after?.caption && <p>
          {change.before?.caption && <del className="text-fail">{change.before.caption}</del>}{" "}
          {change.after?.caption && <ins className="text-pass no-underline">{change.after.caption}</ins>}
        </p>}
      </section>;
    })}
    </div>
  </section>;
}

export function WorkItems({ items }: { items: WorkItem[] | null }) {
  return (
    <div className="grid gap-2 border-t border-line px-3.5 py-3" data-testid="doc-work-items" data-state={items ? "ready" : "pending"}>
      <span className={`${label} text-[11px]`}>Work items</span>
      {!items ? <p className="text-ink-3">Items in Azure Boards or Jira linked to this plan and its tasks will be listed here, with their state.</p>
        : items.length === 0 ? <p className="text-ink-3">No work items are linked to this plan.</p>
        : items.map((w) => (
          <div key={w.key} className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-2 gap-y-0.5">
            <b className="truncate font-medium text-ink">{w.title}</b>
            <span className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-sm border border-line px-1.5 font-mono text-[11px] leading-[17px] text-ink-2">
              <StateMark mark={w.done ? "done" : w.active ? "working" : "none"} label={w.done || w.active ? w.state : undefined} />
              <span className={w.done ? "text-pass" : w.active ? "text-work" : "text-ink-2"}>{`${w.key} · ${w.state}`}</span>
            </span>
            {w.from && <span className="col-span-full text-[11.5px] text-ink-3">{w.from}</span>}
          </div>
        ))}
    </div>
  );
}
