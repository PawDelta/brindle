/* Knowledge › Kept visuals: every visual kept from a session's reader (Keep), newest first, and
   the same reader opened read-only. A kept copy lives on its own (.brindle/kept/visuals/), so it
   reads after its session is gone. Not per repo: the list says which repo each came from. */

import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { isTauri } from "@tauri-apps/api/core";
import type { KeptVisualDTO } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { useStore } from "../../store/useStore";
import type { HistoryEvent } from "../Session/Visuals/DocHistory";
import { HistoryPage } from "../Session/Visuals/HistoryPage";
import { inertSource } from "../Session/Visuals/frame";
import { plain } from "../../api/wording";
import { notice, button, card } from "../../components/ui";
import { formatAge } from "../../store/overview";
import type { KeptVisualsClient } from "../Session/Visuals/client";
import { ReaderChrome } from "../Session/Visuals/VisualReader";

const repoName = (path: string) => path.split(/[\\/]/).filter(Boolean).at(-1) ?? path;
const ago = (at: number) => {
  const age = formatAge(Math.max(0, Date.now() / 1000 - at));
  return age === "just now" ? age : `${age} ago`;
};

function useKeptChange(id?: string) {
  const store = useStore();
  const [generation, advance] = useState(0);
  // Observe each dispatch, including bursts between renders. Evicting an old
  // notification from recent must never invalidate a page that's still open.
  useLayoutEffect(() => {
    let previous = store.getState();
    return store.subscribe(() => {
      const current = store.getState();
      const event = current.recent.at(-1);
      const changed = current.snapshotVersion !== previous.snapshotVersion ||
        (event && event !== previous.recent.at(-1) &&
          (event.kind === "visual.kept" || event.kind === "visual.published" || event.kind === "visual.answered") &&
          (id == null || event.payload.visual == null || event.payload.visual === id));
      previous = current;
      if (changed) advance(n => n + 1);
    });
  }, [store, id]);
  return generation;
}

export function KeptVisuals({ client, onOpenChange }: { client: KeptVisualsClient; onOpenChange?(open: boolean): void }) {
  const [kept, setKept] = useState<KeptVisualDTO[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [openId, setOpen] = useState<string | null>(null);
  const open = kept?.find(row => row.id === openId);
  const changed = useKeptChange();
  // The page around the list gives the room back to an open reader (it fills the content area).
  const isOpen = !!open;
  // A layout effect, so the page re-renders before paint: with a passive one the reader could be
  // painted (and measured) for a frame inside the list's old layout.
  useLayoutEffect(() => {
    onOpenChange?.(isOpen);
    return () => onOpenChange?.(false);
  }, [isOpen, onOpenChange]);
  const seq = useRef(0);
  const load = useCallback(() => {
    const mine = ++seq.current;
    setError(null);
    client.keptVisuals().then(
      (rows) => {
        if (mine !== seq.current) return;
        setKept([...rows].sort((a, b) => b.kept_at - a.kept_at));
        setOpen(id => rows.some(row => row.id === id) ? id : null);
      },
      (e: unknown) => mine === seq.current && setError(plain(e instanceof Error ? e.message : String(e))),
    );
  }, [client]);
  useEffect(load, [load, changed]);

  if (open) {
    return (
      <div className="flex min-h-0 flex-1 flex-col" data-testid="kept-reader">
        <KeptReader key={open.id} client={client} doc={open} onBack={() => setOpen(null)} />
      </div>
    );
  }
  return (
    <section className="flex flex-col gap-s1" aria-label="Kept docs" data-testid="kept-visuals">
      <p className="text-xs text-ink-3">Docs you kept from a session. They stay after the session is removed.</p>
      {error && (
        <div role="alert" className={`${notice} flex items-center justify-between gap-s2`}>
          <span>Couldn't load the kept docs: {error}</span>
          <button type="button" className={button} onClick={load}>
            Retry
          </button>
        </div>
      )}
      {kept === null && !error && <p className="text-sm text-ink-3">Loading…</p>}
      {kept && kept.length === 0 && <p className="text-sm text-ink-2">Nothing kept yet. Open a doc in a session and press Keep.</p>}
      {kept && kept.length > 0 && (
        <ul className={`${card} flex flex-col divide-y divide-line`}>
          {kept.map((k) => (
            <li key={k.id}>
              <button type="button" className="flex w-full flex-col items-start gap-0.5 px-s1 py-s1 text-left hover:bg-surface-2" data-testid={`kept-${k.id}`} onClick={() => setOpen(k.id)}>
                <span className="text-sm font-medium text-ink">{k.title}</span>
                <span className="text-xs text-ink-3">
                  {k.from_session_name} · {repoName(k.repo)} · kept {ago(k.kept_at)}
                  {k.answer && ` · answered ${k.answer.option}`}
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function KeptReader({ client, doc, onBack }: { client: KeptVisualsClient; doc: KeptVisualDTO; onBack(): void }) {
  const [events, setEvents] = useState<HistoryEvent[]>([]);
  const [history, setHistory] = useState(false);
  const [rev, select] = useState<number>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let active = true;
    void client.keptVisualVersions(doc.id).then(({ versions }) => {
      if (!active) return;
      setFailed(false);
      setEvents(versions.map(({ rev, at, by, saved }) => ({
        id: String(rev), kind: "revision", rev, at, saved, who: by || "Unknown author", when: new Date(at * 1000).toLocaleString(), what: "",
      })));
      select(current => versions.some(v => v.rev === current && v.saved) ? current : undefined);
    }, error => {
      if (!active) return;
      if (error instanceof DaemonError && error.status === 404) {
        setEvents([]);
        setHistory(false);
        select(undefined);
      } else setFailed(true);
    });
    return () => { active = false; };
  }, [client, doc]);
  const latest = events[0]?.rev;
  // Re-keeping replaces the page without changing kept_at. Older engines only
  // signal that replacement through the event stream or a recovery snapshot.
  const changed = useKeptChange(doc.id);
  const reader = <ReaderChrome
    key={rev == null ? `latest-${latest ?? changed}` : rev}
    title={doc.title}
    source={{ kind: "kept", id: doc.id, rev }}
    meta={rev == null ? `kept ${ago(doc.kept_at)} · from ${doc.from_session_name}` : `rev ${rev} · read-only`}
    bleed
    onBack={onBack}
    backLabel="Kept docs"
    actions={<>
      {failed && <span role="alert" className="text-xs text-fail">History unavailable</span>}
      {rev != null && <button type="button" className={button} onClick={() => { select(undefined); setHistory(false); }}>Back to the latest</button>}
      {!history && latest != null && <button type="button" className={button} onClick={() => setHistory(true)}>History</button>}
    </>}
    inline={!isTauri() && latest != null ? zoom => <DemoPage client={client} doc={doc} rev={rev} zoom={zoom} /> : undefined}
    footer={rev == null && doc.answer && (
      <p className="border-t border-line px-s2 py-s1 text-sm" role="status">
        Answered <span className="font-semibold">{doc.answer.option}</span>
        {doc.answer.note && <span className="text-ink-2"> · {doc.answer.note}</span>}
      </p>
    )}
  />;
  return history && latest != null ? <HistoryPage title={doc.title} revisions={undefined} events={events} latest={latest}
    selected={events.find(event => event.rev === (rev ?? latest))} onSelect={n => select(n === latest ? undefined : n)}
    onBack={() => setHistory(false)} keptReader={reader} /> : reader;
}

// Browser demos have no native child webview. Keep their HTML inert and isolated.
function DemoPage({ client, doc, rev, zoom }: { client: KeptVisualsClient; doc: KeptVisualDTO; rev?: number; zoom: number }) {
  const [page, setPage] = useState<string | null>();
  useEffect(() => {
    let active = true;
    void client.keptVisualPage(doc.id, rev).then(html => {
      if (active) setPage(inertSource(html).source);
    }, () => { if (active) setPage(null); });
    return () => { active = false; };
  }, [client, doc.id, rev]);
  if (page === undefined) return <p role="status">Loading page…</p>;
  if (page === null) return <p role="alert">This version could not be loaded.</p>;
  return <iframe className="min-h-0 flex-1 border-0" style={{ zoom }} sandbox="" title={doc.title} srcDoc={page} />;
}
