import { dateTimeTitle, formatTime, useTimeFormat } from "../../../lib/timeFormat";
import { createPortal } from "react-dom";
import { createContext, Fragment, useContext, useEffect, useId, useRef, useState, type CSSProperties, type ReactNode } from "react";
import type { DocHistoryEntry, DocRevisionComparison } from "../../../api/client";
import type { PlanLastReleaseDTO, PlanSectionDTO } from "../../../api/schema";
import { button, label, main } from "../../../components/ui";
import { StateMark } from "../../../components/StateMark";
import { FENCE, inline, TABLE_SEP } from "../../Knowledge/Markdown";
import { useDrawing } from "./DocDiagram";
import { DocText, type Mark } from "./DocText";
import { docLayout } from "./PlanDesignDoc";
import { Avatar } from "./PlanCards";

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
  observed?: boolean;
  at: number;
  detail?: string;
  /* A revision's number: picking it shows what it changed in the doc. */
  rev?: number;
  summary?: DocHistoryEntry["summary"];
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

function Timeline({ events, latest, selected, onSelect, saving }: {
  events: HistoryEvent[]; latest: number; selected: number | null; onSelect(rev: number): void; saving: boolean;
}) {
  useTimeFormat();
  const today = new Date();
  const yesterday = new Date(today);
  yesterday.setDate(today.getDate() - 1);
  return <ol className="m-0 list-none p-2" data-testid="doc-history" data-state={events.length ? "ready" : "empty"}>
    {events.map((e) => {
      const date = new Date(e.at * 1000);
      const title = `${e.observed ? "Observed " : ""}${dateTimeTitle(date)}`;
      const rev = e.rev;
      const active = rev === selected;
      const day = date.toDateString() === today.toDateString() ? "Today"
        : date.toDateString() === yesterday.toDateString() ? "Yesterday" : date.toLocaleDateString([], {
        weekday: rev == null ? undefined : "short", month: "short", day: "numeric",
        year: date.getFullYear() === today.getFullYear() ? undefined : "numeric",
      });
      const lines = e.summary ?? [];
      return <li key={e.id} data-kind={e.kind} data-revision={rev} aria-current={rev === latest || undefined}>
        {rev == null ? <div className="flex items-center gap-2.5 px-3 py-2 text-ink-2">
          <span className="grid w-5 shrink-0 place-items-center">{e.kind === "sign_off" && <StateMark mark="done" label="Approved" />}</span>
          <span className="min-w-0 flex-1 truncate" title={[e.lead, e.who, e.what, e.detail].filter(Boolean).join(" ")}>
            {e.kind === "freeze" && e.brindle ? "Sent for approval" : <>{e.lead}<b className="font-normal">{e.lead && e.who === "You" ? "you" : e.who}</b>{e.what && " " + e.what}</>}{e.detail && " · " + e.detail}
          </span>
          <time className="text-xs text-ink-3" title={title}>{day}</time>
        </div> : <button type="button" disabled={saving} aria-pressed={active} onClick={() => onSelect(rev)}
          className="grid w-full cursor-pointer grid-cols-[20px_minmax(0,1fr)] gap-x-2.5 gap-y-1 rounded bg-transparent px-3 py-2.5 text-left text-ink-2 hover:bg-surface-2 aria-pressed:bg-here aria-pressed:text-ink">
          <span className="grid place-items-center"><Avatar small who={e.brindle ? "supervisor" : e.who === "You" ? "person" : e.who} /></span>
          <span className="flex items-baseline gap-1.5">
            <span className="shrink-0 font-medium text-ink">{day}</span>
            <span className="truncate text-ink-2">· {e.who}</span>
            <time className="ml-auto shrink-0 text-xs text-ink-3" title={title}>
              {rev === latest ? "Latest · " : e.discarded ? "Discarded · " : ""}{formatTime(date, { hour: "numeric", minute: "2-digit" })}
            </time>
          </span>
          <span className="col-start-2 grid grid-cols-[62px_minmax(0,1fr)] leading-5">
            {(active ? lines : lines.slice(0, 2)).map(({ kind, text }, i) => <Fragment key={i}>
              <span className="text-ink-3">{kind[0].toUpperCase() + kind.slice(1)}</span>
              <span data-change={kind} className={`${active ? "[overflow-wrap:anywhere]" : "truncate"} ${kind === "removed" ? "line-through text-ink-2" : ""}`}>{inline(text)}</span>
            </Fragment>)}
            {!active && lines.length > 2 && <span data-more={lines.length - 2} className="col-start-2 text-ink-3">and {lines.length - 2} more</span>}
            {!lines.length && <span className="col-span-full truncate text-ink-3">{rev === 1 ? "First version." : e.summary ? "No passages changed." : e.detail}</span>}
          </span>
        </button>}
      </li>;
    })}
  </ol>;
}

/* History's panel, a plan's and a kept doc's: beside the page, or under it where the reader is
   narrow. Its reader is the `@container/history`. */
export function HistoryPanel({ children }: { children: ReactNode }) {
  return <section aria-label="History" className="flex min-h-0 min-w-0 flex-col border-line bg-canvas-2 text-[12.5px] max-h-[40%] border-t @min-[900px]/history:max-h-none @min-[900px]/history:w-[min(40%,416px)] @min-[900px]/history:shrink-0 @min-[900px]/history:border-l @min-[900px]/history:border-t-0">
    {children}
  </section>;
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
    id: e.id, kind: e.kind, summary: e.summary,
    // A build from the board is recorded under the account that built it, which is this machine's.
    who: e.id.startsWith("as_built:") ? "brindle" : e.actor === "person" || e.kind === "built" || e.kind === "returned" ? "You" : e.actor === "supervisor" ? "brindle" : e.actor.replace(/^teammate:/, ""),
    brindle: e.actor === "supervisor" || e.id.startsWith("as_built:"),
    lead: e.kind === "passed" ? "Passed to " : e.kind === "released" ? "Released by " : undefined,
    releasedAt: e.kind === "released" ? Number(e.id.split(":")[1]) || undefined : undefined,
    what: e.id.startsWith("as_built:") ? "updated the plan to match the code"
      : e.kind === "built" ? "built this plan from the Library board"
      : e.kind === "returned" ? "have this plan back: it is yours again"
      : e.kind === "passed" || e.kind === "released" ? ""
      : e.kind === "revision" ? ""
      : e.kind === "freeze" ? "sent for approval"
      : e.kind === "reopen" ? `reopened version ${e.version} · approvals withdrawn`
      : e.kind === "sign_off" ? "approved"
      : e.kind === "pick" ? `picked ${(e.decision && e.option && choiceOf?.(e.decision, e.option)) || "an option"}${e.after_approval ? " after approving" : ""}`
      : "requested changes",
    at: e.at, observed: e.observed, detail: e.changed?.join(", "),
    rev: e.kind === "revision" ? e.rev ?? undefined : undefined, discarded: e.discarded,
  }));
}

export function DocumentHistory({ client, planId, latest, refresh, enabled = true, onCompare, restoreHost, nameOf, choiceOf, restore }: {
  client: HistoryClient; planId: string; latest: number; refresh?: unknown; enabled?: boolean;
  nameOf?(sub: string): string;
  choiceOf?(decision: string, option: string): string | undefined;
  onCompare?(comparison: DocRevisionComparison | null, at: number, original: boolean): void;
  restoreHost?: HTMLElement | null;
  restore?: { blocked?: string; busy?: boolean; run(rev: number, from: number): Promise<boolean> };
}) {
  const [timeline, setTimeline] = useState<{ client: HistoryClient; planId: string; refresh: unknown; events: HistoryEvent[] }>();
  const events = timeline?.client === client && timeline.planId === planId ? timeline.events : null;
  const lastRelease = useContext(LastRelease);
  const [comparison, setComparison] = useState<DocRevisionComparison | null>(null);
  const [error, setError] = useState(false);
  const [compareError, setCompareError] = useState(false);
  const [selection, setSelection] = useState<number | null>(null);
  const [marks, setMarks] = useState(true);
  const [confirmation, setConfirmation] = useState<{ latest: number; from: number; failed?: boolean } | null>(null);
  const restoring = useRef(false);
  const [saving, setSaving] = useState(false);
  const blockedId = useId();
  const confirmationId = useId();
  const compareCallback = useRef(onCompare);
  compareCallback.current = onCompare;
  const choice = useRef(choiceOf);
  choice.current = choiceOf;
  const selected = enabled ? events?.find(e => e.rev === (selection ?? latest)) : undefined;
  const rev = selected?.rev;
  const at = selected?.at ?? 0;
  useEffect(() => {
    setSelection(null);
    setMarks(true);
    return () => compareCallback.current?.(null, 0, false);
  }, [client, planId, enabled]);
  useEffect(() => {
    if (!enabled || (events && Object.is(timeline?.refresh, refresh))) return;
    let active = true;
    setError(false);
    void client.planHistory(planId).then((result) => {
      if (active) setTimeline({ client, planId, refresh, events: historyEvents(result.events, (d, o) => choice.current?.(d, o)) });
    }, () => { if (active) setError(true); });
    return () => { active = false; };
  }, [client, planId, refresh, enabled, events, timeline]);
  // Timeline refreshes don't invalidate a comparison of immutable revisions.
  useEffect(() => {
    let active = true;
    setComparison(null);
    setCompareError(false);
    if (rev != null) void client.planRevisionChanges(planId, rev).then(result => {
      if (active) setComparison(result);
    }, () => { if (active) setCompareError(true); });
    return () => { active = false; };
  }, [client, planId, rev]);
  const shown = comparison?.revision.rev === rev ? comparison : null;
  useEffect(() => {
    compareCallback.current?.(shown, at, !marks);
  }, [shown, at, marks]);
  useEffect(() => { setConfirmation(null); }, [client, planId, latest, rev, restore?.blocked]);
  const confirm = async () => {
    if (!restore || restore.blocked || restore.busy || restoring.current || !confirmation ||
        confirmation.latest !== latest || confirmation.from !== rev) return;
    restoring.current = true;
    setSaving(true);
    try {
      const done = await restore.run(latest, rev);
      if (done) {
        setConfirmation(null);
        setSelection(null);
      } else setConfirmation(current => current === confirmation ? { ...current, failed: true } : current);
    } finally {
      restoring.current = false;
      setSaving(false);
    }
  };
  if (!enabled) return null;
  const namedEvents = events?.map(e => ({ ...e, who: e.brindle || e.who === "You" ? e.who : nameOf?.(e.who) ?? "A teammate",
    detail: e.releasedAt != null && lastRelease?.reason && lastRelease.at === e.releasedAt
      ? [e.detail, `an admin's release · reason: ${lastRelease.reason}`].filter(Boolean).join(" · ") : e.detail }));
  const canRestore = restore && shown && rev != null && rev < latest;
  const restoreButton = canRestore && <button type="button" className={`${button} text-xs`} disabled={!!restore.blocked || restore.busy || saving}
    aria-describedby={restore.blocked ? blockedId : undefined} aria-expanded={!!confirmation}
    onClick={() => setConfirmation({ latest, from: rev })}>Restore</button>;
  return <>
    <HistoryPanel>
      <div className="mx-5 flex items-center justify-between border-b border-line py-3.5">
        <label htmlFor={blockedId + "-marks"}>Show what changed</label>
        <button type="button" id={blockedId + "-marks"} role="switch" aria-checked={marks} onClick={() => setMarks(!marks)}
          className="flex h-5 w-9 cursor-pointer items-center rounded-full bg-ink-3 p-[3px] aria-checked:justify-end aria-checked:bg-pass">
          <span className="size-3.5 rounded-full bg-canvas" />
        </button>
      </div>
      {restoreHost ? createPortal(restoreButton, restoreHost) : restoreButton}
      {canRestore && restore.blocked && <p id={blockedId} className="px-5 py-2 text-ink-2">{restore.blocked}</p>}
      {canRestore && confirmation && <div role="dialog" aria-labelledby={confirmationId} aria-busy={saving}
        className="mx-3 my-1 grid gap-2 rounded-md border border-line-strong bg-canvas p-3 shadow-md">
        <b id={confirmationId} className="text-ink">Restore this version?</b>
        <p className="text-ink-2">This makes a new version with the selected text. Earlier versions stay in History.</p>
        {confirmation.failed && !saving && <p role="alert" className="text-fail">Restore could not be confirmed.</p>}
        <div className="flex justify-end gap-2">
          <button type="button" className={button} disabled={saving} onClick={() => setConfirmation(null)}>Cancel</button>
          <button type="button" className={main} disabled={saving || restore.busy} onClick={() => void confirm()}>Restore</button>
        </div>
      </div>}
      <div className="min-h-0 overflow-y-auto" data-testid="history-scroll">
        {(error || compareError) && <p role="alert" className="px-5 py-3 text-fail">History could not be loaded.</p>}
        {namedEvents?.length ? <Timeline events={namedEvents} latest={latest} selected={rev ?? null} saving={saving}
          onSelect={value => setSelection(value === latest ? null : value)} />
          : !error && <p role="status" data-testid="doc-history" data-state={namedEvents ? "empty" : "pending"} className="p-5 text-ink-3">{namedEvents ? "No versions yet." : "Loading history…"}</p>}
      </div>
    </HistoryPanel>
    {!onCompare && shown && <DocHistoryComparison comparison={shown} original={!marks} />}
  </>;
}

function HistoryDiagram({ section }: { section: PlanSectionDTO }) {
  const { node } = useDrawing(section);
  return <figure className="m-0 overflow-x-auto">{node ?? <p>Diagram unavailable.</p>}
    {section.caption && <figcaption className="text-xs text-ink-3">{section.caption}</figcaption>}
  </figure>;
}

type Change = DocRevisionComparison["changes"][number];

function priorSection(id: string, before: NonNullable<Change["before"]>): PlanSectionDTO {
  return { ...before, id, kind: before.kind === "svg" || before.kind === "mermaid" ? before.kind : "markdown" };
}

function passage(section: PlanSectionDTO, change?: Change) {
  const { id, markdown } = section;
  const layout = docLayout(id);
  const render = (part: PlanSectionDTO) => part.kind === "svg" || part.kind === "mermaid"
    ? <HistoryDiagram section={part} /> : <DocText body={part.markdown} layout={layout} />;
  if (!change) return render(section);
  const { before, after, spans } = change;
  if (!before) return <ins className="grid gap-2.5">{render(section)}</ins>;
  if (!after) return <del className="grid gap-2.5">{render(section)}</del>;
  // Don't splice two diagrams, table rows or block delimiters into a single Markdown document.
  const diagram = (part: typeof before) => part.kind === "svg" || part.kind === "mermaid";
  const drawing = diagram(before) || diagram(after);
  const table = (body: string) => body.split("\n").some(line => line.includes("|") && TABLE_SEP.test(line));
  // Even a one-sided edit can change the parse. A deleted delimiter spliced back
  // into the new source would be consumed as formatting instead of marked text.
  const structural = (text: string) => /[\n`*_~#>\[\]]|^\s*(?:[-+]|\d+[.)])(?:\s|$)/.test(text);
  if (drawing || table(before.markdown) || table(markdown) || spans.some(s => structural(s.before) || structural(s.after))) {
    const prior = priorSection(id + "-before", before);
    const next = { ...section };
    // Only trim shared paragraphs when blank lines are safe boundaries. Inside a
    // fence they are literal code, so let DocText parse both complete versions.
    const fenced = (body: string) => body.split("\n").some(line => FENCE.test(line));
    let prefix = "", suffix = "";
    if (!drawing && spans.length && !fenced(before.markdown) && !fenced(markdown)) {
      const chars = Array.from(markdown);
      const head = chars.slice(0, spans[0].start).join("");
      const tail = chars.slice(spans.at(-1)!.end).join("");
      if (head.includes("\n\n")) prefix = head.slice(0, head.lastIndexOf("\n\n") + 2);
      if (tail.includes("\n\n")) suffix = tail.slice(tail.indexOf("\n\n"));
      for (const part of [prior, next]) part.markdown = part.markdown.slice(prefix.length, part.markdown.length - suffix.length);
    }
    return <>
      {prefix && <DocText body={prefix} layout={layout} />}
      {prior.markdown && <del className="grid gap-2.5 border-l-2 border-ink-3 pl-3">{render(prior)}</del>}
      {next.markdown && <ins className="grid gap-2.5 border-l-2 border-pass pl-3">{render(next)}</ins>}
      {suffix && <DocText body={suffix} layout={layout} />}
    </>;
  }
  // The engine counts code points. Build the marked source once, recording UTF-16 offsets
  // as we go so DocText can carry them through emphasis, list markers and inline code.
  const characters = Array.from(markdown);
  let body = "", position = 0;
  const marks: Mark[] = [];
  for (const span of spans) {
    body += characters.slice(position, span.start).join("");
    for (const kind of ["removed", "added"] as const) {
      const value = kind === "removed" ? span.before : span.after;
      if (!value) continue;
      marks.push({ kind, start: body.length, end: body.length + value.length });
      body += value;
    }
    position = span.end;
  }
  return <DocText body={body + characters.slice(position).join("")} layout={layout} marks={marks} />;
}

/* Render in the reader's document pane: the complete revision, with deletions retained in place.
   The normal reader's Markdown and diagram renderers handle the historical content too. */
/* `zoom`: the reader's zoom (DocZoom.tsx), applied to the sections below the toolbar, which stays its size. */
export function DocHistoryComparison({ comparison, title, zoom, preview = false, original = false }: {
  comparison: DocRevisionComparison; title?: string; zoom?: { level: number; style: CSSProperties | undefined };
  preview?: boolean; original?: boolean;
}) {
  const { revision, previous, changes } = comparison;
  const baselineAvailable = comparison.baseline_available ?? (previous != null || revision.rev === 1);
  original ||= !baselineAvailable;
  const sections: PlanSectionDTO[] = preview ? changes.map(({ section, before, after }) => ({
    id: section, title: after?.title ?? before?.title ?? section, markdown: after?.markdown ?? before?.markdown ?? "",
  })) : [...(comparison.document ?? [
    { id: "lede", title: "Overview", markdown: revision.lede }, ...revision.sections,
  ])];
  for (const change of changes) {
    if (!preview && !change.after && change.before && !original) sections.push(priorSection(change.section, change.before));
  }
  const previewText = (id: string, markdown: string): ReactNode => {
    const change = changes.find((c) => c.section === id);
    if (original || !change) return markdown;
    const result: ReactNode[] = [];
    const body = change.after?.markdown ?? "";
    // Engine offsets count Unicode code points; JavaScript string offsets count UTF-16 units.
    const characters = Array.from(body);
    const context = 120;
    const slice = (start: number, end?: number) => characters.slice(start, end).join("");
    if (change.spans.length === 0) return characters.length > 2 * context
      ? `${characters.slice(0, 2 * context).join("")}…` : body;
    let position = 0;
    change.spans.forEach((span, i) => {
      if (i === 0 && span.start > context) {
        result.push(`…${slice(span.start - context, span.start)}`);
      } else if (span.start - position > 2 * context) {
        result.push(`${slice(position, position + context)}…${slice(span.start - context, span.start)}`);
      } else {
        result.push(slice(position, span.start));
      }
      result.push(<span key={i}>
        {span.before && <del>{span.before}</del>}
        {span.after && <ins>{span.after}</ins>}
      </span>);
      position = span.end;
    });
    result.push(characters.length - position > context
      ? `${slice(position, position + context)}…` : slice(position));
    return result;
  };
  return <section aria-label="Revision comparison" data-revision={revision.rev} data-state={!baselineAvailable ? "unavailable-baseline" : original ? "original" : "changes"}>
    {preview ? <p className="my-2 text-sm text-ink-2">
      {previous ? `Changes since revision ${previous.rev}` : baselineAvailable ? "First revision" : "Earlier revision unavailable"}
    </p> : (!previous || !baselineAvailable) && <p role="status" className="px-5 py-3 text-sm text-ink-2">There’s no earlier version available to compare with.</p>}
    <div data-testid="revision-body" data-zoom={zoom?.level ?? 1} style={zoom?.style}
      className={preview ? "[&_del]:text-fail [&_ins]:text-pass" : "mx-auto max-w-[720px] px-10 py-14 font-sans text-[15px] leading-[1.7] text-ink max-[600px]:px-5 [&_del]:text-ink-3 [&_ins]:rounded-sm [&_ins]:bg-here [&_ins]:decoration-ink-3 [&_ins]:underline-offset-2"}>
    {title && <h1 className="mb-5 break-words font-serif text-[36px] font-semibold leading-tight">{title}</h1>}
    {preview && baselineAvailable && changes.length === 0 && <p className="text-sm text-ink-3">No passages changed.</p>}
    {sections.map((s) => {
      const change = changes.find((c) => c.section === s.id);
      const lede = !preview && s.id === "lede";
      return <section key={s.id} className={preview ? "border-t border-line py-4" : lede ? "text-base text-ink-2" : "mt-9"}
        data-section={s.id} data-changed={!!change}>
        {!lede && <h3 className="mb-2 font-serif text-xl font-semibold text-ink">{!original && change && change.before?.title !== change.after?.title
          ? <>{change.before && <del>{change.before.title}</del>}{" "}{change.after && <ins>{change.after.title}</ins>}</>
          : s.title}</h3>}
        {preview && !original && change && <p className="text-ink-3">{!change.after ? "Section removed" : !change.before ? "Section added" : "Section changed"}</p>}
        {preview ? <div className="mt-2 whitespace-pre-wrap break-words font-serif leading-relaxed text-ink-2">{previewText(s.id, s.markdown)}</div>
          : <div className="grid gap-2.5 break-words">{passage(s, original ? undefined : change)}</div>}
        {preview && !original && change && change.before?.caption !== change.after?.caption && <p>
          {change.before?.caption && <del>{change.before.caption}</del>}{" "}
          {change.after?.caption && <ins>{change.after.caption}</ins>}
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
