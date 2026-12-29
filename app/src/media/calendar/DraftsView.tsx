import { useEffect, useMemo, useRef, useSyncExternalStore } from "react";
import type { DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { PageHeader } from "../../components/PageHeader";
import { useDrawn } from "../composer/files";
import type { Attached } from "../composer/rules";
import { button, EMPTY, LIST, MarkSlots, PAGE_HEAD, ROW_PAD, rowTone, SectionHead } from "../parts";
import { useMediaSessionRevision } from "../serverSignIn";
import { firstTime, KIND_LABEL, KindIcon, Marks } from "./CalendarView";
import { dayLabel } from "./dates";
import type { CalPost, SourceDraft } from "./types";

/* Drafts: posts saved but not scheduled, soonest first. A row opens the draft in Write a post. */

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

/* A picture kept on this computer is read from the engine first: its `brindle-file:` address draws nothing. */
function Thumb({ client, image }: { client?: DaemonClient | null; image: Attached }) {
  const [drawn] = useDrawn(client, [image]);
  const src = drawn.src ?? drawn.url;
  return /^(blob:|https?:|data:image\/)/.test(src ?? "") ? <img src={src} alt="" className="m-photo hidden size-12 shrink-0 @min-[450px]:block rounded-[var(--m-r-sm)] object-cover" /> : null;
}

export function DraftsView({ posts, onOpen, onWrite, client, onDraft, onChanged }: {
  posts: CalPost[]; onOpen(id: string): void; onWrite(): void; client?: DaemonClient | null;
  onDraft(generate: () => Promise<SourceDraft>): Promise<void>;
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
    if (client && !busy) client.unpostedMediaItems().then((data) => {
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
      await onDraft(() => client.draftFromMediaSource(item.sourceId, item.id));
      const state = shared.get();
      shared.set({ ...state, items: state.items.filter((row) => row.id !== item.id), writes: state.writes + 1 });
    } catch (error) {
      shared.set({ ...shared.get(), errors: { ...shared.get().errors, [item.id]: error instanceof DaemonError ? error.message : "Encore could not draft from that just now." } });
    } finally {
      shared.set({ ...shared.get(), busy: "" });
    }
  };
  const drafts = posts.filter((p) => p.status === "draft").sort((a, b) => `${a.date} ${firstTime(a)}`.localeCompare(`${b.date} ${firstTime(b)}`));
  const available = items.filter((item) => !item.reason).length;
  return (
    <div className="@container min-w-0 flex min-h-0 flex-1 flex-col">
      <div className={`${PAGE_HEAD} !px-4 @min-[650px]:!px-10`}>
        <PageHeader title="Drafts" lede={`${drafts.length} saved · ${available} ready to draft`}>
          <button type="button" className={button} onClick={onWrite}>Write a post</button>
        </PageHeader>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto px-4 pb-s4 pt-2 @min-[650px]:px-10">
        <div className="pb-2">
          <SectionHead count={drafts.length}>Saved</SectionHead>
        </div>
        {drafts.length === 0 ? (
          <p data-empty className={EMPTY}>Nothing saved yet.</p>
        ) : (
          <ul aria-label="Saved drafts" className={LIST}>
            {drafts.map((p) => {
              const image = p.media?.find((item) => item.kind === "image");
              return (
                <li key={p.id} className={`flex items-center gap-4 ${rowTone(false)}`}>
                  <button type="button" onClick={() => onOpen(p.id)} className={`grid min-w-0 flex-1 grid-cols-[72px_minmax(0,1fr)_72px] items-center gap-x-3 ${ROW_PAD} text-left`}>
                    <span className="flex flex-col gap-0.5">
                      <span className="text-sm text-ink">{dayLabel(p.date)}</span>
                      <span className="flex items-center gap-1.5 whitespace-nowrap text-[13px] text-ink-3">
                        {firstTime(p) || <><KindIcon kind={p.kind} />{KIND_LABEL[p.kind]}</>}
                      </span>
                    </span>
                    <span className="flex min-w-0 items-center gap-3">
                      {image && <Thumb client={client} image={image} />}
                      <span className="min-w-0">
                        <span className="block truncate text-sm font-medium leading-5">{p.title}</span>
                        <span className="block truncate text-[13px] leading-[19px] text-ink-2">{p.summary}</span>
                      </span>
                    </span>
                    {p.kind === "email" ? <Marks post={p} /> : <MarkSlots slots={p.slots.flatMap(({ platform, flagged }) => platform === "email" ? [] : [{ platform, flagged }])} />}
                  </button>
                </li>
              );
            })}
          </ul>
        )}
        <p aria-live="polite" className="sr-only">{busy ? "Writing a draft…" : ""}</p>
        {items.length > 0 && <section className="mt-10">
          <div className="mb-2"><SectionHead>Not posted about yet</SectionHead></div>
          <ul className={LIST}>
            {items.map((item) => {
              const writing = busy === item.id;
              const layout = `flex w-full items-center gap-3 ${ROW_PAD} text-left`;
              const content = <>
                <time className="w-[72px] shrink-0 text-[13px] text-ink-3" dateTime={item.date}>
                  {new Date(item.date).toLocaleDateString(undefined, { month: "short", day: "numeric" })}
                </time>
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-medium leading-5">{item.title}</span>
                  <span role={errors[item.id] ? "alert" : undefined} className="block text-[13px] leading-[19px] text-ink-2">{errors[item.id] || item.reason || item.sourceName}</span>
                </span>
              </>;
              return <li key={item.id}>
                {item.reason ? <div className={layout}>{content}</div> :
                  <button type="button" aria-label={`Draft a post from ${item.title}`} aria-busy={writing || undefined}
                    aria-disabled={!!busy && !writing || undefined} onClick={() => void draft(item)}
                    className={`${layout} ${rowTone(false)} focus-visible:bg-[var(--m-hover)] focus-visible:shadow-[var(--m-bleed-hover)]`}>
                    {content}
                    <span className="shrink-0 text-[13px] text-ink-2">{writing ? "Writing…" : "Draft →"}</span>
                  </button>}
              </li>;
            })}
          </ul>
        </section>}
      </div>
    </div>
  );
}
