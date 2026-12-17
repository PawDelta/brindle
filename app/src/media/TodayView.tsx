import { useEffect, useRef, useState } from "react";
import { PageHeader } from "../components/PageHeader";
import { CheckIcon, ChevronRightIcon } from "../components/icons";
import { main } from "../components/ui";
import { ImageIcon, LinkGlyph, MoonIcon, ReturnIcon, TextIcon, ThreadIcon } from "./icons";
import type { PostKind, TodayData, TodayPost } from "./types";
import { FlaggedMark, MarkSlots, PAGE_HEAD, PlatformMark, SectionHead } from "./parts";

/* Today: an agenda led by time. Posts and replies on the left, what comes up through the day on the right. */

const KIND_LABEL: Record<PostKind, string> = { image: "Image", text: "Text", link: "Link", thread: "Thread" };

function KindIcon({ kind }: { kind: PostKind }) {
  if (kind === "image") return <ImageIcon size={13} />;
  if (kind === "link") return <LinkGlyph size={13} />;
  if (kind === "thread") return <ThreadIcon size={13} />;
  return <TextIcon size={13} />;
}

/* The row's columns: its time or state, the title and preview, the platform marks in their slots, a note. */
const ROW = "grid w-full grid-cols-[80px_minmax(0,1fr)_72px] items-center min-[1280px]:grid-cols-[80px_minmax(0,1fr)_72px_112px] gap-x-3 px-3 py-[13px] text-left";

function PostRow({ post, selected, onSelect }: { post: TodayPost; selected: boolean; onSelect: () => void }) {
  const first = post.slots[0]?.time;
  return (
    <li className="border-t border-line first:border-t-0">
      <button
        type="button"
        onClick={onSelect}
        aria-current={selected || undefined}
        data-held={post.held || undefined}
        className={`${ROW} ${selected ? "rounded-md bg-surface-2" : "hover:bg-surface-2/60"}`}
      >
        <span className="flex flex-col gap-0.5 text-ink-2">
          {post.held ? (
            <span className="flex items-center gap-2 text-[13px] text-ink">
              <span aria-hidden className="size-1.5 rounded-full bg-sap" />
              Held
            </span>
          ) : (
            <span className="font-mono text-sm text-ink">{first}</span>
          )}
          <span className="flex items-center gap-1.5 whitespace-nowrap text-xs text-ink-3">
            <KindIcon kind={post.kind} />
            {KIND_LABEL[post.kind]}
            {post.parts ? ` ${post.parts}` : ""}
          </span>
        </span>
        <span className="min-w-0">
          <span className="block text-sm font-medium leading-5 min-[1440px]:truncate">{post.title}</span>
          <span className="block text-[13px] leading-[19px] text-ink-2 min-[1440px]:truncate">{post.body}</span>
        </span>
        <MarkSlots slots={post.slots} />
        <span className="hidden whitespace-nowrap text-right text-[13px] text-ink-2 min-[1280px]:block">{post.note}</span>
      </button>
    </li>
  );
}

/* The day's scale: 08 to 18, an hour to PX pixels. An event or the current-time marker sits at its time. */
const FROM = 8;
const TO = 18;
const PX = 46;
const TOP = 12; // room above the first hour line
const RAIL = 56; // the hour labels' column, then the line, then the events
const at = (time: string) => {
  const [h, m] = time.split(":").map(Number);
  return TOP + (h + m / 60 - FROM) * PX;
};
/* 08 to 16 every second hour; 18 is the quiet panel's own label. */
const HOUR_LINES = Array.from({ length: (TO - FROM) / 2 }, (_, i) => FROM + i * 2);

function ComingUp({ data }: { data: TodayData }) {
  return (
    <aside aria-label="Coming up" className="border-t border-line px-8 pb-s3 pt-7 min-[1100px]:overflow-y-auto min-[1100px]:border-l min-[1100px]:border-t-0">
      <SectionHead>Coming up</SectionHead>
      <div className="relative mt-s2" style={{ height: at(`${TO}:00`) + 64 }}>
        {HOUR_LINES.map((h) => (
          <div key={h} data-hour={h} className="absolute right-0 border-t border-line" style={{ top: at(`${h}:00`), left: RAIL }}>
            <span className="absolute -top-2 right-full mr-3 font-mono text-[11px] text-ink-3">{String(h).padStart(2, "0")}</span>
          </div>
        ))}
        <div aria-hidden className="absolute top-0 border-l border-line-strong" style={{ left: RAIL, height: at(`${TO}:00`) }} />
        {data.events.map((e) => (
          <div key={e.id} data-event={e.id} className="absolute right-0" style={{ top: at(e.time) - 10, left: RAIL + 22 }}>
            <span
              aria-hidden
              className={`absolute top-[3px] grid size-3.5 place-items-center rounded-full border ${e.done ? "border-pass bg-pass-soft text-pass" : "border-line-strong bg-canvas"}`}
              style={{ left: -29 }}
            >
              {e.done && <CheckIcon size={9} />}
            </span>
            <p className="text-[13px] font-medium leading-5">{e.title}</p>
            <p className="mt-1 flex items-center gap-x-3 whitespace-nowrap text-[11px] text-ink-3">
              {e.done && e.stat && (
                <span className="flex items-center gap-2">
                  <PlatformMark platform={e.slots[0].platform} size={14} />
                  {e.stat}
                </span>
              )}
              {!e.done &&
                e.slots.map((s) => (
                  <span key={s.platform} className="flex items-center gap-1.5">
                    <FlaggedMark slot={s} size={13} />
                    {s.time && <span className="font-mono">{s.time}</span>}
                  </span>
                ))}
              {e.extra && <span>{e.extra}</span>}
            </p>
          </div>
        ))}
        <div data-now={data.now} className="absolute inset-x-0 flex items-center" style={{ top: at(data.now), left: RAIL }}>
          <span aria-hidden className="-ml-1 size-2 rounded-full bg-pass" />
          <span aria-hidden className="h-px flex-1 bg-pass/60" />
          <span className="pl-1 font-mono text-xs text-pass">{data.now}</span>
        </div>
        {data.quietUntil && <div className="absolute inset-x-0 flex items-center rounded-md bg-surface-2 px-[26px] py-2 text-[12.5px] text-ink-2" style={{ top: at(`${TO}:00`) + 12 }}>
          <span className="w-[30px] font-mono text-[11px] text-ink-3">{TO}</span>
          <MoonIcon size={15} />
          <span className="pl-2.5">Quiet until {data.quietUntil}</span>
        </div>}
      </div>
    </aside>
  );
}

export function TodayView({ data, onReview, focus, visit }: { data: TodayData; onReview?: () => void; focus?: string; visit?: number }) {
  // `focus` is the post or reply a search opened: it is selected on each visit and brought into view
  const known = data.posts.some((p) => p.id === focus) || data.replies.some((r) => r.id === focus);
  const [selected, setSelected] = useState(known ? focus : data.posts[0]?.id);
  const [sentOpen, setSentOpen] = useState(false);
  const replyCount = data.replies.reduce((n, r) => n + r.count, 0);
  const root = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (known) setSelected(focus);
  }, [known, focus, visit]);
  useEffect(() => {
    if (known && selected === focus) root.current?.querySelector("[aria-current]")?.scrollIntoView?.({ block: "nearest" });
  }, [known, focus, selected, visit]);
  return (
    <div ref={root} className="flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <PageHeader title={<>Today <span className="ml-1 text-[13px] font-normal text-ink-2">{data.dateLabel}</span></>}>
          <button type="button" className={`${main} gap-2`} onClick={onReview}>
            Review
            <ReturnIcon size={14} />
          </button>
        </PageHeader>
      </div>
      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto min-[1100px]:grid min-[1100px]:grid-cols-[minmax(0,1fr)_336px] min-[1100px]:grid-rows-[minmax(0,1fr)] min-[1100px]:overflow-hidden">
        <div className="px-7 pb-s3 pt-7 min-[1100px]:overflow-y-auto">
          <section aria-label="Posts">
            <div className="px-3 pb-s1">
              <SectionHead count={data.posts.length}>Posts</SectionHead>
            </div>
            <ul>
              {data.posts.map((p) => (
                <PostRow key={p.id} post={p} selected={selected === p.id} onSelect={() => setSelected(p.id)} />
              ))}
            </ul>
          </section>
          <section aria-label="Replies" className="mt-s4">
            <div className="px-3 pb-s1">
              <SectionHead count={replyCount}>Replies</SectionHead>
            </div>
            <ul>
              {data.replies.map((r) => (
                <li key={r.id} aria-current={selected === r.id || undefined} className={`${ROW} border-t border-line first:border-t-0 ${selected === r.id ? "rounded-md bg-surface-2" : ""}`}>
                  <span className="whitespace-nowrap text-[13px] text-ink-2">{r.when}</span>
                  <span className="min-w-0">
                    <span className="block text-sm font-medium leading-5 min-[1440px]:truncate">{r.title}</span>
                    <span className="block text-[13px] leading-[19px] text-ink-2 min-[1440px]:truncate">{r.body}</span>
                  </span>
                  <MarkSlots slots={r.platforms.map((platform) => ({ platform }))} />
                  <span className="hidden min-[1280px]:block" />
                </li>
              ))}
            </ul>
          </section>
          <button
            type="button"
            aria-expanded={sentOpen}
            onClick={() => setSentOpen((o) => !o)}
            className="mt-s4 flex items-center gap-2 px-3 text-[13px] text-ink-2 hover:text-ink"
          >
            <ChevronRightIcon size={14} className={sentOpen ? "rotate-90" : ""} />
            Sent today <span className="font-mono text-xs text-ink-3">{data.sentToday}</span>
          </button>
          {sentOpen && <p className="mt-s1 px-s2 text-sm text-ink-3">Nothing here to show yet.</p>}
        </div>
        <ComingUp data={data} />
      </div>
    </div>
  );
}
