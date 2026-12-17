import { useEffect, useRef, useState } from "react";
import { PageHeader } from "../components/PageHeader";
import { PlusIcon } from "../components/icons";
import { button, quiet } from "../components/ui";
import { readingOf } from "./fixtures";
import { GithubMark, GlobeIcon, MailIcon, NotionMark, RssIcon, UploadIcon } from "./icons";
import type { MediaSource, SourceKind, SourcesData } from "./types";
import { PAGE_HEAD, SectionHead } from "./parts";

/* Sources: what brindle may read, public and private, each with its rule in plain words. Picking one
   opens a side panel to edit the rule: suggestion chips, and brindle's reading of what was typed. */

function KindIcon({ kind, size = 18 }: { kind: SourceKind; size?: number }) {
  const props = { size, className: "text-ink-2" };
  switch (kind) {
    case "site": return <GlobeIcon {...props} />;
    case "feed": return <RssIcon {...props} />;
    case "github": return <GithubMark {...props} />;
    case "notion": return <NotionMark {...props} />;
    case "mail": return <MailIcon {...props} />;
    default: return <UploadIcon {...props} />;
  }
}

function SourceRow({ source, rule, selected, onSelect }: { source: MediaSource; rule: string; selected: boolean; onSelect: () => void }) {
  return (
    <li className="border-t border-line first:border-t-0">
      <button
        type="button"
        onClick={onSelect}
        aria-current={selected || undefined}
        className={`grid w-full grid-cols-[28px_minmax(0,1fr)] items-center min-[1440px]:grid-cols-[28px_minmax(0,1.15fr)_minmax(0,1fr)] gap-x-s1 px-3 py-[13px] text-left ${selected ? "rounded-md bg-surface-2" : "hover:bg-surface-2/60"}`}
      >
        <span className="self-start pt-0.5"><KindIcon kind={source.kind} /></span>
        <span className="min-w-0">
          <span className="block truncate text-sm font-medium leading-5">{source.name}</span>
          <span className="block truncate text-[13px] leading-[19px] text-ink-2">{source.detail}</span>
        </span>
        <span data-rule className={`col-start-2 truncate text-sm min-[1440px]:col-start-auto ${selected ? "text-ink" : "text-ink-2"}`}>{rule}</span>
      </button>
    </li>
  );
}

function RulePanel({ source, rule, suggestions, neverUsed, onRule, onSettle, failed }: {
  source: MediaSource; rule: string; suggestions: string[]; neverUsed: string[]; onRule: (r: string) => void; onSettle: (r: string) => void; failed: boolean;
}) {
  const waiting = source.waiting ?? [];
  return (
    <aside aria-label={`${source.name} rule`} className="self-start rounded-card border border-line-strong">
      <header className="flex items-baseline gap-2 border-b border-line px-s3 py-s2">
        <span className="self-center"><KindIcon kind={source.kind} size={18} /></span>
        <h2 className="text-sm font-semibold">{source.name}</h2>
        <span className="text-xs text-ink-3">{source.visibility === "private" ? "Private" : "Public"}</span>
      </header>
      <div className="space-y-s3 px-s3 py-s3">
        <div>
          <label htmlFor="media-rule" className="text-[13px] font-medium text-ink-2">Rule</label>
          <input
            id="media-rule"
            value={rule}
            onChange={(e) => onRule(e.target.value)}
            onBlur={(e) => onSettle(e.target.value)}
            className="mt-s1 block min-h-[38px] w-full rounded-[8px] border border-ink-2 bg-transparent px-3 py-2 text-sm leading-5 text-ink focus:border-ink focus:outline-none focus:ring-2 focus:ring-ink-3/40"
          />
          <ul className="mt-s1 flex flex-wrap gap-2" aria-label="Suggestions">
            {suggestions.map((s) => (
              <li key={s}>
                <button
                  type="button"
                  onClick={() => { onRule(s); onSettle(s); }}
                  className="whitespace-nowrap rounded-full border border-line-strong px-3 py-[5px] text-[13px] text-ink-2 hover:bg-surface-2 hover:text-ink"
                >
                  {s}
                </button>
              </li>
            ))}
          </ul>
          {failed && <p role="alert" data-failed className="mt-s1 text-[13px] text-fail">Couldn't save this rule.</p>}
          <p data-reading className="mt-s2 flex items-start gap-2 text-[13px] text-ink-2">
            <span aria-hidden className="text-ink-3">↳</span>
            {readingOf(rule)}
          </p>
        </div>
        {waiting.length > 0 && (
          <section aria-label="Waiting">
            <SectionHead count={waiting.length}>Waiting</SectionHead>
            <ul className="mt-s1 space-y-1">
              {waiting.map((w) => (
                <li key={w.id} className="flex items-center justify-between gap-s2 rounded-md border-l-2 border-line-strong bg-surface-2 px-s2 py-2 text-[13px] text-ink-2">
                  <span className="min-w-0 truncate">{w.text}</span>
                  <span className="shrink-0 font-mono text-[11px] text-ink-3">{w.ref}</span>
                </li>
              ))}
            </ul>
          </section>
        )}
        <section aria-label="Never used">
          <h3 className="text-[13px] font-medium text-ink-2">Never used from any source</h3>
          <ul className="mt-s1 flex flex-wrap gap-2">
            {neverUsed.map((n) => (
              <li key={n} className="rounded-md bg-surface-2 px-2.5 py-1 text-[13px] text-ink-2">{n}</li>
            ))}
          </ul>
        </section>
      </div>
      <footer className="flex justify-end gap-s1 border-t border-line px-s3 py-s1">
        <button type="button" className={quiet}>Pause reading</button>
        <button type="button" className={quiet}>Disconnect</button>
      </footer>
    </aside>
  );
}

export function SourcesView({ data, onAdd, onRule, focus, visit }: { data: SourcesData; onAdd?: () => void; /* A rule settled: picked from a suggestion, or typed and left. */ onRule?: (id: string, rule: string, was: string) => Promise<string>; focus?: string; visit?: number }) {
  const [selectedId, setSelectedId] = useState(data.sources.find((s) => s.id === focus)?.id ?? data.sources.find((s) => s.visibility === "private")?.id ?? data.sources[0]?.id);
  // a search that opens a source selects it again on each visit, even when it is the one searched for before
  useEffect(() => {
    const hit = data.sources.find((s) => s.id === focus);
    if (hit) setSelectedId(hit.id);
  }, [data.sources, focus, visit]);
  /* A rule being edited is kept per source, so switching to another and back keeps what was typed. */
  const [edits, setEdits] = useState<Record<string, string>>({});
  const ruleOf = (s: MediaSource) => edits[s.id] ?? s.rule;
  /* What the engine holds for each source as far as this screen knows, and the saves in flight (one after another per
     source, so an older value can't land last). Only a rule that differs from what the engine holds is sent. */
  const held = useRef<Record<string, string>>({});
  const queue = useRef<Record<string, Promise<void>>>({});
  const [failed, setFailed] = useState<Record<string, boolean>>({});
  const settle = (source: MediaSource, rule: string) => {
    if (!onRule) return;
    queue.current[source.id] = (queue.current[source.id] ?? Promise.resolve()).then(async () => {
      const was = held.current[source.id] ?? source.rule;
      if (rule.trim() === was) return;
      try {
        // The engine's own wording of the rule is the baseline for the next save.
        held.current[source.id] = await onRule(source.id, rule, was);
        setFailed((f) => ({ ...f, [source.id]: false }));
      } catch {
        setFailed((f) => ({ ...f, [source.id]: true }));
      }
    });
  };
  const selected = data.sources.find((s) => s.id === selectedId);
  const groups = [
    { name: "Public", items: data.sources.filter((s) => s.visibility === "public") },
    { name: "Private", items: data.sources.filter((s) => s.visibility === "private") },
  ];
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <PageHeader title="Sources">
          <button type="button" className={button} onClick={onAdd}>
            <PlusIcon size={14} /> Add source
          </button>
        </PageHeader>
      </div>
      <div className="grid min-h-0 flex-1 grid-cols-[minmax(0,1fr)] items-start gap-s4 min-[1280px]:grid-cols-[minmax(0,1fr)_400px] overflow-y-auto px-7 pb-s3 pt-7">
        <div className="space-y-s4">
          {groups.map((g) => (
            <section key={g.name} aria-label={g.name}>
              <div className="px-3 pb-s1"><SectionHead>{g.name}</SectionHead></div>
              <ul>
                {g.items.map((s) => (
                  <SourceRow key={s.id} source={s} rule={ruleOf(s)} selected={s.id === selectedId} onSelect={() => setSelectedId(s.id)} />
                ))}
              </ul>
            </section>
          ))}
        </div>
        {selected && (
          <RulePanel
            source={selected}
            rule={ruleOf(selected)}
            suggestions={data.suggestions}
            neverUsed={data.neverUsed}
            onRule={(r) => setEdits((e) => ({ ...e, [selected.id]: r }))}
            onSettle={(r) => settle(selected, r)}
            failed={failed[selected.id] === true}
          />
        )}
      </div>
    </div>
  );
}
