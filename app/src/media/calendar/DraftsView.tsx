import { useEffect, useMemo, useRef, useSyncExternalStore } from "react";
import type { DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { PageHeader } from "../../components/PageHeader";
import { PenIcon, SparkleIcon } from "../icons";
import { button, CARD, main, PAGE_HEAD, SectionHead } from "../parts";
import { useMediaSessionRevision } from "../serverSignIn";
import { firstTime, KIND_LABEL, KindIcon, Marks } from "./CalendarView";
import { dayLabel } from "./dates";
import type { CalPost } from "./types";

/* Drafts: posts saved but not scheduled, soonest first. A row, or its Edit, opens the draft in Write a post. */

type Items = Awaited<ReturnType<DaemonClient["unpostedMediaItems"]>>["items"];
type Drafting = { busy: string; errors: Record<string, string>; items: Items; writes: number };
function draftingState() {
  let state: Drafting = { busy: "", errors: {}, items: [], writes: 0 };
  const listeners = new Set<() => void>();
  return {
    get: () => state,
    subscribe: (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener); }; },
    set: (next: Drafting) => { state = next; listeners.forEach((listener) => listener()); },
  };
}
const draftingByClient = new WeakMap<DaemonClient, { revision: number; state: ReturnType<typeof draftingState> }>();
const noClient = draftingState();
function stateFor(client: DaemonClient | null | undefined, revision: number) {
  if (!client) return noClient;
  let entry = draftingByClient.get(client);
  if (!entry || entry.revision !== revision) {
    entry = { revision, state: draftingState() };
    draftingByClient.set(client, entry);
  }
  return entry.state;
}

export function DraftsView({ posts, onOpen, onWrite, client, onDraft, onChanged }: {
  posts: CalPost[]; onOpen(id: string): void; onWrite(): void; client?: DaemonClient | null;
  onDraft(text: string, sourceItemIds: string[]): Promise<void>;
  onChanged?(): void;
}) {
  const revision = useMediaSessionRevision(client);
  const shared = useMemo(() => stateFor(client, revision), [client, revision]);
  const { busy, errors, items } = useSyncExternalStore(shared.subscribe, shared.get);
  const previousBusy = useRef(busy);
  useEffect(() => {
    if (previousBusy.current && !busy) onChanged?.();
    previousBusy.current = busy;
  }, [busy, onChanged]);
  useEffect(() => {
    let current = true;
    const before = shared.get().writes;
    if (client) client.unpostedMediaItems().then((data) => {
      if (!current || before !== shared.get().writes) return;
      const state = shared.get();
      shared.set({ ...state, items: data.items });
    }, () => {});
    return () => { current = false; };
  }, [client, posts, busy, shared]);
  const draft = async (item: typeof items[number]) => {
    if (!client || shared.get().busy) return;
    shared.set({ ...shared.get(), busy: item.id, errors: { ...shared.get().errors, [item.id]: "" } });
    try {
      const answer = await client.draftFromMediaSource(item.sourceId, item.id);
      await onDraft(answer.text, answer.sourceItemIds);
      const state = shared.get();
      shared.set({ ...state, items: state.items.filter((row) => row.id !== item.id), writes: state.writes + 1 });
    } catch (error) {
      shared.set({ ...shared.get(), errors: { ...shared.get().errors, [item.id]: error instanceof DaemonError ? error.message : "Encore could not draft from that just now." } });
    } finally {
      shared.set({ ...shared.get(), busy: "" });
    }
  };
  const drafts = posts.filter((p) => p.status === "draft").sort((a, b) => `${a.date} ${firstTime(a)}`.localeCompare(`${b.date} ${firstTime(b)}`));
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <PageHeader title="Drafts">
          <button type="button" className={main} onClick={onWrite}>
            <PenIcon size={14} />
            Write a post
          </button>
        </PageHeader>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto px-10 pb-s4 pt-2">
        <div className="pb-3">
          <SectionHead count={drafts.length}>Saved</SectionHead>
        </div>
        {drafts.length === 0 ? (
          <div data-empty className={`${CARD} flex flex-col items-start gap-3 px-6 py-6 text-sm text-ink-2`}>
            <p>Nothing saved yet. Save a post as a draft and it waits here until you're ready.</p>
            <button type="button" className={button} onClick={onWrite}>
              <PenIcon size={14} />
              Write a post
            </button>
          </div>
        ) : (
          <ul aria-label="Saved drafts" className={`${CARD} space-y-0.5 p-2`}>
            {drafts.map((p) => (
              <li key={p.id} className="flex items-center gap-3 pr-2">
                <button type="button" onClick={() => onOpen(p.id)} className="grid min-w-0 flex-1 grid-cols-[104px_minmax(0,1fr)_auto] items-center gap-x-4 rounded-2xl px-4 py-3.5 text-left hover:bg-[var(--m-hover)]">
                  <span className="flex flex-col gap-0.5">
                    <span className="text-sm text-ink">{dayLabel(p.date)}</span>
                    <span className="flex items-center gap-1.5 whitespace-nowrap text-xs text-ink-3">
                      <KindIcon kind={p.kind} />
                      {KIND_LABEL[p.kind]}
                    </span>
                  </span>
                  <span className="min-w-0">
                    <span id={`draft-${p.id}`} className="block truncate text-sm font-medium leading-5">{p.title}</span>
                    <span className="block truncate text-[13px] leading-[19px] text-ink-2">{p.summary}</span>
                  </span>
                  <Marks post={p} />
                </button>
                <button type="button" aria-describedby={`draft-${p.id}`} onClick={() => onOpen(p.id)} className={`${button} shrink-0`}>
                  <PenIcon size={14} />
                  Edit
                </button>
              </li>
            ))}
          </ul>
        )}
        {items.length > 0 && <section className="mt-10">
          <div className="mb-3"><SectionHead>Not posted about yet</SectionHead></div>
          <ul className={`${CARD} space-y-0.5 p-2`}>
            {items.map((item) => <li key={item.id} className="flex items-center gap-3 px-4 py-3.5">
              <span className="min-w-0 flex-1">
                <span id={`source-item-${item.id}`} className="block truncate text-sm font-medium">{item.title}</span>
                <span role={errors[item.id] ? "alert" : undefined} className="block text-[13px] text-ink-2">{errors[item.id] || item.reason || `${item.sourceName}, ${new Date(item.date).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" })}`}</span>
              </span>
              {!item.reason && (busy === item.id ? <span className="text-sm text-ink-2">Writing…</span> :
                <button type="button" aria-describedby={`source-item-${item.id}`} className={button} disabled={!!busy} onClick={() => void draft(item)}>
                  <SparkleIcon size={14} /> Draft with Encore
                </button>)}
            </li>)}
          </ul>
        </section>}
      </div>
    </div>
  );
}
