import { useState } from "react";
import { PageHeader } from "../components/PageHeader";
import { ArchiveIcon, BranchIcon, FileIcon, InboxIcon, LinkIcon, PlusIcon, SitesIcon, TextLinesIcon } from "../components/icons";
import { button, quiet, softField } from "../components/ui";
import { readingOf } from "./fixtures";
import type { MediaSource, SourceKind, SourcesData } from "./types";
import { SectionHead } from "./parts";

/* Sources: what brindle may read, public and private, each with its rule in plain words. Picking one
   opens a side panel to edit the rule: suggestion chips, and brindle's reading of what was typed. */

function KindIcon({ kind }: { kind: SourceKind }) {
  const props = { size: 18, className: "text-ink-2" };
  switch (kind) {
    case "site": return <SitesIcon {...props} />;
    case "feed": return <TextLinesIcon {...props} />;
    case "github": return <BranchIcon {...props} />;
    case "notion": return <FileIcon {...props} />;
    case "mail": return <InboxIcon {...props} />;
    default: return <ArchiveIcon {...props} />;
  }
}

function SourceRow({ source, rule, selected, onSelect }: { source: MediaSource; rule: string; selected: boolean; onSelect: () => void }) {
  return (
    <li>
      <button
        type="button"
        onClick={onSelect}
        aria-current={selected || undefined}
        className={`grid w-full grid-cols-[28px_1fr_minmax(0,1fr)] items-center gap-x-s1 px-s2 py-3 text-left ${selected ? "rounded-md bg-surface-2" : "hover:bg-surface-2/60"}`}
      >
        <span className="self-start pt-0.5"><KindIcon kind={source.kind} /></span>
        <span className="min-w-0">
          <span className="block truncate text-[15px] font-medium">{source.name}</span>
          <span className="block truncate text-sm text-ink-2">{source.detail}</span>
        </span>
        <span data-rule className={`truncate text-sm ${selected ? "text-ink" : "text-ink-2"}`}>{rule}</span>
      </button>
    </li>
  );
}

function RulePanel({ source, rule, suggestions, neverUsed, onRule }: {
  source: MediaSource; rule: string; suggestions: string[]; neverUsed: string[]; onRule: (r: string) => void;
}) {
  const waiting = source.waiting ?? [];
  return (
    <aside aria-label={`${source.name} rule`} className="self-start rounded-card border border-line-strong">
      <header className="flex items-baseline gap-2 border-b border-line px-s3 py-s2">
        <LinkIcon size={16} className="self-center text-ink-2" />
        <h2 className="text-[15px] font-semibold">{source.name}</h2>
        <span className="text-xs text-ink-3">{source.visibility === "private" ? "Private" : "Public"}</span>
      </header>
      <div className="space-y-s3 px-s3 py-s3">
        <div>
          <label htmlFor="media-rule" className="text-sm font-medium text-ink-2">Rule</label>
          <input
            id="media-rule"
            value={rule}
            onChange={(e) => onRule(e.target.value)}
            className={`${softField} mt-s1 block`}
          />
          <ul className="mt-s1 flex flex-wrap gap-2" aria-label="Suggestions">
            {suggestions.map((s) => (
              <li key={s}>
                <button
                  type="button"
                  onClick={() => onRule(s)}
                  className="rounded-full border border-line-strong px-3 py-1 text-sm text-ink-2 hover:bg-surface-2 hover:text-ink"
                >
                  {s}
                </button>
              </li>
            ))}
          </ul>
          <p data-reading className="mt-s2 flex items-start gap-2 text-sm text-ink-2">
            <span aria-hidden className="text-ink-3">↳</span>
            {readingOf(rule)}
          </p>
        </div>
        {waiting.length > 0 && (
          <section aria-label="Waiting">
            <SectionHead count={waiting.length}>Waiting</SectionHead>
            <ul className="mt-s1 space-y-1">
              {waiting.map((w) => (
                <li key={w.id} className="flex items-center justify-between gap-s2 rounded-md border-l-2 border-line-strong bg-surface-2 px-s2 py-2 text-sm text-ink-2">
                  <span>{w.text}</span>
                  <span className="font-mono text-xs text-ink-3">{w.ref}</span>
                </li>
              ))}
            </ul>
          </section>
        )}
        <section aria-label="Never used">
          <h3 className="text-sm font-medium text-ink-2">Never used from any source</h3>
          <ul className="mt-s1 flex flex-wrap gap-2">
            {neverUsed.map((n) => (
              <li key={n} className="rounded-md bg-surface-2 px-3 py-1 text-sm text-ink-2">{n}</li>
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

export function SourcesView({ data, onAdd }: { data: SourcesData; onAdd?: () => void }) {
  const [selectedId, setSelectedId] = useState(data.sources.find((s) => s.visibility === "private")?.id ?? data.sources[0]?.id);
  /* A rule being edited is kept per source, so switching to another and back keeps what was typed. */
  const [edits, setEdits] = useState<Record<string, string>>({});
  const ruleOf = (s: MediaSource) => edits[s.id] ?? s.rule;
  const selected = data.sources.find((s) => s.id === selectedId);
  const groups = [
    { name: "Public", items: data.sources.filter((s) => s.visibility === "public") },
    { name: "Private", items: data.sources.filter((s) => s.visibility === "private") },
  ];
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="border-b border-line px-s4 py-s2">
        <PageHeader title="Sources">
          <button type="button" className={button} onClick={onAdd}>
            <PlusIcon size={14} /> Add source
          </button>
        </PageHeader>
      </div>
      <div className="grid min-h-0 flex-1 grid-cols-[1fr_380px] items-start gap-s4 overflow-y-auto px-s4 py-s3">
        <div className="space-y-s4">
          {groups.map((g) => (
            <section key={g.name} aria-label={g.name}>
              <div className="px-s2 pb-s1"><SectionHead>{g.name}</SectionHead></div>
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
          />
        )}
      </div>
    </div>
  );
}
