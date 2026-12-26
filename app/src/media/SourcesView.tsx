import { useEffect, useRef, useState } from "react";
import type { DaemonClient } from "../api/client";
import { DaemonError } from "../api/errors";
import { PageHeader } from "../components/PageHeader";
import { PlusIcon } from "../components/icons";
import { readingOf } from "./fixtures";
import { GithubMark, GlobeIcon, MailIcon, NotionMark, RssIcon, UploadIcon } from "./icons";
import type { MediaSource, SourceKind, SourcesData } from "./types";
import { button, CARD, EMPTY, PAGE_HEAD, SectionHead, SourceAddressInput } from "./parts";
import { useCaptureMediaAction } from "./serverSignIn";

/* Sources: what posts are written from, public and private, each with its rule in plain words. Picking one
   opens a side panel to edit the rule: suggestion chips, and a reading of what was typed. */

export function KindIcon({ kind, size = 18 }: { kind: SourceKind; size?: number }) {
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
    <li>
      <button
        type="button"
        onClick={onSelect}
        aria-current={selected || undefined}
        className={`grid w-full grid-cols-[40px_minmax(0,1fr)] items-center min-[1440px]:grid-cols-[40px_minmax(0,1.15fr)_minmax(0,1fr)] gap-x-4 rounded-2xl px-4 py-3.5 text-left ${selected ? "bg-[var(--m-selected-row)]" : "hover:bg-[var(--m-hover)]"}`}
      >
        <span className="grid size-10 place-items-center self-start rounded-xl bg-surface-2"><KindIcon kind={source.kind} /></span>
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
    <aside aria-label={`${source.name} rule`} className={`${CARD} self-start`}>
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
            onKeyDown={(e) => { if (e.key === "Enter") e.currentTarget.blur(); }}
            className="mt-s1 block min-h-[42px] w-full rounded-xl border border-line-strong bg-transparent px-3.5 py-2 text-sm leading-5 text-ink focus:border-ink-3"
          />
          <ul className="mt-s1 flex flex-wrap gap-2" aria-label="Suggestions">
            {suggestions.map((s) => (
              <li key={s}>
                <button
                  type="button"
                  onClick={() => { onRule(s); onSettle(s); }}
                  className="whitespace-nowrap rounded-[var(--m-r-sm)] bg-surface-2 px-3 py-[5px] text-[13px] text-ink-2 hover:bg-[var(--m-press)] hover:text-ink"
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
                <li key={w.id} className="flex items-center justify-between gap-s2 rounded-xl bg-surface-2 px-3.5 py-2.5 text-[13px] text-ink-2">
                  <span className="min-w-0 truncate">{w.text}</span>
                  <span className="shrink-0 text-xs text-ink-3">{w.ref}</span>
                </li>
              ))}
            </ul>
          </section>
        )}
        <section aria-label="Never used">
          <h3 className="text-[13px] font-medium text-ink-2">Never posted, wherever it comes from</h3>
          <ul className="mt-s1 flex flex-wrap gap-2">
            {neverUsed.map((n) => (
              <li key={n} className="rounded-md bg-surface-2 px-2.5 py-1 text-[13px] text-ink-2">{n}</li>
            ))}
          </ul>
        </section>
      </div>
    </aside>
  );
}

export function SourcesView({ data, onAdded, client, focus, visit }: {
  data: SourcesData; onAdded?: (source: MediaSource) => void; client?: DaemonClient; focus?: string; visit?: number;
}) {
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
  const captureAction = useCaptureMediaAction(client);
  const [address, setAddress] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [addError, setAddError] = useState("");
  const addButton = useRef<HTMLButtonElement>(null);
  const closeAddress = () => {
    setAddress(null);
    setAddError("");
    addButton.current?.focus();
  };
  const saveAddress = async () => {
    const name = address?.trim();
    if (!client || !onAdded || !name || saving) return;
    const { canWrite, acceptReply } = captureAction();
    if (!canWrite()) return;
    setSaving(true);
    setAddError("");
    try {
      const source = await client.addMediaSource(name);
      if (!(await acceptReply())) return;
      onAdded(source);
      closeAddress();
    } catch (error) {
      if (!(await acceptReply())) return;
      setAddError(error instanceof DaemonError && error.code === "invalid"
        ? `${error.message.charAt(0).toUpperCase()}${error.message.slice(1)}.` : "Couldn't add this source.");
    } finally {
      setSaving(false);
    }
  };
  const settle = (source: MediaSource, rule: string) => {
    if (!client) return;
    const { canWrite, acceptReply } = captureAction();
    queue.current[source.id] = (queue.current[source.id] ?? Promise.resolve()).then(async () => {
      if (!canWrite()) return;
      const was = held.current[source.id] ?? source.rule;
      if (rule.trim() === was) return;
      try {
        // The engine's own wording of the rule is the baseline for the next save.
        const kept = await client.setMediaSourceRule(source.id, rule, was);
        if (!(await acceptReply())) return;
        held.current[source.id] = kept.rule;
        setFailed((f) => ({ ...f, [source.id]: false }));
      } catch {
        if (await acceptReply()) setFailed((f) => ({ ...f, [source.id]: true }));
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
          {client && onAdded && (
            <button ref={addButton} type="button" className={button} aria-expanded={address !== null}
              onClick={() => setAddress((current) => current ?? "")}>
              <PlusIcon size={14} /> Add source
            </button>
          )}
        </PageHeader>
      </div>
      <div className="grid min-h-0 flex-1 grid-cols-[minmax(0,1fr)] items-start gap-x-6 gap-y-s4 min-[1280px]:grid-cols-[minmax(0,1fr)_420px] overflow-y-auto px-10 pb-s4 pt-2">
        <div className="space-y-s4">
          {address !== null && (
            <form className={`${CARD} px-s2 py-[11px]`} onSubmit={(e) => { e.preventDefault(); void saveAddress(); }}
              onKeyDown={(e) => {
                if (e.key === "Escape" && !saving) {
                  e.preventDefault();
                  closeAddress();
                }
              }}>
              <div className="flex items-center gap-s1">
                <SourceAddressInput autoFocus value={address} disabled={saving}
                  aria-describedby={addError ? "media-source-address-error" : undefined}
                  onChange={(e) => { setAddress(e.target.value); setAddError(""); }} />
                <button type="submit" className={button} disabled={saving || !address.trim()}>Add</button>
              </div>
              {addError && <p id="media-source-address-error" role="alert" className="mt-s1 text-[13px] text-fail">{addError}</p>}
            </form>
          )}
          {groups.map((g) => (
            <section key={g.name} aria-label={g.name}>
              <div className="pb-3"><SectionHead>{g.name}</SectionHead></div>
              {g.items.length === 0 && <p data-empty className={EMPTY}>{g.name === "Public" ? "Add your blog or newsroom so posts can be written from it." : "Nothing private is connected."}</p>}
              <ul className={g.items.length ? `${CARD} space-y-0.5 p-2` : ""}>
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
