import { useState } from "react";
import { PageHeader } from "../components/PageHeader";
import { ChevronRightIcon, CheckIcon, ClockIcon, FileIcon, LinkIcon, TextLinesIcon } from "../components/icons";
import { main } from "../components/ui";
import type { PostKind, TodayData, TodayPost } from "./types";
import { FlaggedMark, PlatformMark, SectionHead } from "./parts";

/* Today: an agenda led by time. Posts and replies on the left, what comes up through the day on the right. */

const KIND_LABEL: Record<PostKind, string> = { image: "Image", text: "Text", link: "Link", thread: "Thread" };

function KindIcon({ kind }: { kind: PostKind }) {
  if (kind === "image") return <FileIcon size={13} />;
  if (kind === "link") return <LinkIcon size={13} />;
  return <TextLinesIcon size={13} />;
}

function PostRow({ post, selected, onSelect }: { post: TodayPost; selected: boolean; onSelect: () => void }) {
  const first = post.slots[0]?.time;
  return (
    <li className="border-t border-line first:border-t-0">
      <button
        type="button"
        onClick={onSelect}
        aria-current={selected || undefined}
        data-held={post.held || undefined}
        className={`grid w-full grid-cols-[88px_1fr_auto_auto] items-center gap-x-s2 px-s2 py-3 text-left ${selected ? "rounded-md bg-surface-2" : "hover:bg-surface-2/60"}`}
      >
        <span className="flex flex-col gap-0.5 text-ink-2">
          {post.held ? (
            <span className="pill text-sap text-sm">Held</span>
          ) : (
            <span className="font-mono text-[15px] text-ink">{first}</span>
          )}
          <span className="flex items-center gap-1 text-xs text-ink-3">
            <KindIcon kind={post.kind} />
            {KIND_LABEL[post.kind]}
            {post.parts ? ` ${post.parts}` : ""}
          </span>
        </span>
        <span className="min-w-0">
          <span className="block truncate text-[15px] font-medium">{post.title}</span>
          <span className="block truncate text-sm text-ink-2">{post.body}</span>
        </span>
        <span className="flex items-center gap-2">
          {post.slots.map((s) => (
            <FlaggedMark key={s.platform} slot={s} />
          ))}
        </span>
        <span className="w-[120px] text-right text-sm text-ink-2">{post.note}</span>
      </button>
    </li>
  );
}

function ComingUp({ data }: { data: TodayData }) {
  return (
    <aside aria-label="Coming up" className="border-l border-line px-s3 py-s3">
      <SectionHead>Coming up</SectionHead>
      <ol className="relative mt-s2 ml-2 border-l border-line pl-s3">
        {data.events.map((e) => (
          <li key={e.id} className="relative pb-s3" data-event={e.id}>
            <span
              aria-hidden
              className={`absolute -left-[31px] top-1 grid size-3 place-items-center rounded-full border ${e.done ? "border-pass bg-pass text-on-fawn" : "border-line-strong bg-canvas"}`}
            >
              {e.done && <CheckIcon size={8} />}
            </span>
            <p className="text-[15px] font-medium leading-5">{e.title}</p>
            <p className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-ink-3">
              {e.done && e.stat && (
                <span className="flex items-center gap-1.5">
                  <PlatformMark platform={e.slots[0].platform} size={14} />
                  {e.stat}
                </span>
              )}
              {!e.done &&
                e.slots.map((s) => (
                  <span key={s.platform} className="flex items-center gap-1.5">
                    <FlaggedMark slot={s} />
                    <span className="font-mono">{s.time || e.time}</span>
                  </span>
                ))}
              {e.extra && <span>{e.extra}</span>}
            </p>
          </li>
        ))}
        <li className="relative -ml-s3 mt-s1 flex items-center gap-2 rounded-md bg-surface-2 px-s2 py-2 text-sm text-ink-2">
          <ClockIcon size={14} />
          Quiet until {data.quietUntil}
        </li>
      </ol>
    </aside>
  );
}

export function TodayView({ data, onReview }: { data: TodayData; onReview?: () => void }) {
  const [selected, setSelected] = useState(data.posts[0]?.id);
  const [sentOpen, setSentOpen] = useState(false);
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="border-b border-line px-s4 py-s2">
        <PageHeader title={<>Today <span className="ml-1 text-sm font-normal text-ink-2">{data.dateLabel}</span></>}>
          <button type="button" className={main} onClick={onReview}>
            Review
          </button>
        </PageHeader>
      </div>
      <div className="grid min-h-0 flex-1 grid-cols-[1fr_320px] overflow-hidden">
        <div className="overflow-y-auto px-s4 py-s3">
          <section aria-label="Posts">
            <div className="px-s2 pb-s1">
              <SectionHead count={data.posts.length}>Posts</SectionHead>
            </div>
            <ul>
              {data.posts.map((p) => (
                <PostRow key={p.id} post={p} selected={selected === p.id} onSelect={() => setSelected(p.id)} />
              ))}
            </ul>
          </section>
          <section aria-label="Replies" className="mt-s4">
            <div className="px-s2 pb-s1">
              <SectionHead count={data.replies.length}>Replies</SectionHead>
            </div>
            <ul>
              {data.replies.map((r) => (
                <li key={r.id} className="grid grid-cols-[88px_1fr_auto] items-center gap-x-s2 border-t border-line px-s2 py-3 first:border-t-0">
                  <span className="text-sm text-ink-2">{r.when}</span>
                  <span className="min-w-0">
                    <span className="block text-[15px] font-medium">{r.title}</span>
                    <span className="block truncate text-sm text-ink-2">{r.body}</span>
                  </span>
                  <span className="flex items-center gap-2 pr-[90px]">
                    {r.platforms.map((p) => (
                      <PlatformMark key={p} platform={p} />
                    ))}
                  </span>
                </li>
              ))}
            </ul>
          </section>
          <button
            type="button"
            aria-expanded={sentOpen}
            onClick={() => setSentOpen((o) => !o)}
            className="mt-s4 flex items-center gap-2 px-s2 text-sm text-ink-2 hover:text-ink"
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
