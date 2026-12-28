import { useState } from "react";
import { PageHeader } from "../../components/PageHeader";
import { CheckIcon, ChevronRightIcon } from "../../components/icons";
import { ImageIcon, LinkGlyph, MailIcon, MoonIcon, PenIcon, TextIcon, ThreadIcon } from "../icons";
import { button, CARD, FlaggedMark,PAGE_HEAD, PREVIEWED, segment, SEGMENTS } from "../parts";
import { MarkLink } from "../PostLinks";
import type { PostKind } from "../types";
import { addDays, dayLabel, dayOfMonth, monthOf, monthTitle, monthWeeks, shiftMonth, weekday } from "./dates";
import type { CalendarData, CalPost } from "./types";

/* Calendar: what is going out and when, as a feed of days or as a month. Clicking a post opens it. */

const KIND_LABEL: Record<PostKind | "email", string> = { image: "Image", text: "Text", link: "Link", thread: "Thread", email: "Email" };

function KindIcon({ kind }: { kind: PostKind | "email" }) {
  if (kind === "email") return <MailIcon size={14} />;
  if (kind === "image") return <ImageIcon size={14} />;
  if (kind === "link") return <LinkGlyph size={14} />;
  if (kind === "thread") return <ThreadIcon size={14} />;
  return <TextIcon size={14} />;
}

const firstTime = (p: CalPost) => p.slots.map((s) => s.time).filter(Boolean).sort()[0] ?? "";
const byTime = (a: CalPost, b: CalPost) => firstTime(a).localeCompare(firstTime(b));
export const postsOn = (posts: CalPost[], day: string) => posts.flatMap((post) => {
  const slots = post.slots.filter((slot) => (slot.date ?? post.date) === day);
  return slots.length || (!post.slots.length && post.date === day) ? [{ ...post, date: day, slots }] : [];
}).sort(byTime);

/* The platforms a post goes to, packed to the right of its row. */
function Marks({ post, size = 16, className = "justify-end", links }: { post: CalPost; size?: number; className?: string; links?: boolean }) {
  return (
    <span className={`flex items-center gap-2 ${className}`}>
      {post.slots.map((s) => {
        const mark = <FlaggedMark slot={s} size={size} />;
        return links ? <MarkLink key={s.platform} platform={s.platform} url={s.url}>{mark}</MarkLink> : <span key={s.platform} className="inline-flex">{mark}</span>;
      })}
    </span>
  );
}

function HeldDot() {
  return <span aria-hidden className="size-1.5 shrink-0 rounded-full bg-sap" />;
}

const ROW = "grid w-full grid-cols-[104px_minmax(0,1fr)_auto_132px] items-center gap-x-4 rounded-2xl px-4 py-3.5 text-left";

function FeedRow({ post, onOpen }: { post: CalPost; onOpen(): void }) {
  const linked = post.slots.some((s) => s.url);
  const sent = post.email?.state === "sent" || post.slots.some((s) => s.state === "sent");
  const previewed = post.status === "sent" && !sent && post.slots.some((s) => s.state === "previewed");
  return (
    <li className="relative">
      <button type="button" onClick={onOpen} data-status={previewed ? "previewed" : post.status} className={`${ROW} hover:bg-[var(--m-hover)]`}>
        <span className="flex flex-col gap-0.5">
          {post.status === "held" ? (
            <span className="flex items-center gap-2 text-[13px] text-ink">
              <HeldDot />
              Held
            </span>
          ) : (
            <span className="font-mono text-sm text-ink">{firstTime(post)}</span>
          )}
          <span className="flex items-center gap-1.5 whitespace-nowrap text-xs text-ink-3">
            <KindIcon kind={post.kind} />
            {KIND_LABEL[post.kind]}
            {post.parts ? ` ${post.parts}` : ""}
          </span>
        </span>
        <span className="min-w-0">
          <span className="block truncate text-sm font-medium leading-5">{post.title}</span>
          <span className="block truncate text-[13px] leading-[19px] text-ink-2">{post.summary}</span>
        </span>
        {/* linked marks are drawn over these, which then only keep their room */}
        <span aria-hidden={linked || undefined} className={linked ? "invisible" : undefined}><Marks post={post} /></span>
        <span className="flex min-w-0 items-center justify-end gap-1.5 whitespace-nowrap text-[13px] text-ink-2">
          {post.status === "sent" && (
            <>
              <CheckIcon size={14} className="text-pass" />
              {previewed ? PREVIEWED : post.stat}
            </>
          )}
          {post.status === "draft" && "Draft"}
          {/* the column is narrow: its first sentence, and the whole of it on hover */}
          {post.status !== "sent" && post.status !== "draft" && post.note && (
            <span className="truncate" title={post.note}>{post.note.split(". ")[0]}</span>
          )}
        </span>
      </button>
      {/* a link cannot sit in a button: the linked marks are laid over the row's own, on the same columns */}
      {linked && (
        <div className={`${ROW} pointer-events-none absolute inset-0`}>
          <Marks post={post} links className="col-start-3 justify-end" />
        </div>
      )}
    </li>
  );
}

/* The line between what has gone out today and what has not. */
function NowLine({ now }: { now: string }) {
  return (
    <li data-now={now} aria-label={`Now, ${now}`} className="flex items-center px-2 py-1">
      <span aria-hidden className="size-2 rounded-full bg-ink-3" />
      <span aria-hidden className="h-px flex-1 bg-line-strong" />
      <span className="pl-2 font-mono text-xs text-ink-2">{now}</span>
    </li>
  );
}

function FeedDay({ day, label, sub, children }: { day: string; label: string; sub?: string; children: React.ReactNode }) {
  return (
    <section data-day={day} aria-label={`${label}${sub ? ` ${sub}` : ""}`} className="grid grid-cols-[120px_minmax(0,1fr)] gap-x-4">
      <div className="px-2 pt-6 text-sm leading-5 text-ink-2">
        <p className={sub === "Today" ? "text-[15px] font-semibold text-ink" : "font-medium"}>{sub === "Today" ? "Today" : label}</p>
        {sub && <p className="text-ink-3">{sub === "Today" ? label : sub}</p>}
      </div>
      <div className={`${CARD} p-2`}>{children}</div>
    </section>
  );
}

const Quiet = ({ children }: { children: React.ReactNode }) => (
  <p className="flex items-center gap-2 px-4 py-3.5 text-sm text-ink-3">
    {children}
  </p>
);

function Feed({ data, posts, onOpen }: { data: CalendarData; posts: CalPost[]; onOpen(id: string): void }) {
  const days = Array.from({ length: 7 }, (_, i) => addDays(data.today, i - 3));
  const quiet = data.quiet;
  const out: React.ReactNode[] = [];
  for (let i = 0; i < days.length; i++) {
    const day = days[i];
    const list = postsOn(posts, day);
    const next = days[i + 1];
    if (list.length === 0 && weekday(day) === 6 && next && postsOn(posts, next).length === 0) {
      out.push(
        <FeedDay key={day} day={day} label={dayLabel(day)} sub={dayLabel(next)}>
          <Quiet><MoonIcon size={16} />Quiet weekend</Quiet>
        </FeedDay>,
      );
      i++;
      continue;
    }
    const today = day === data.today;
    // today's posts that have gone out sit above the line, the rest below it, each half by time
    const hasGone = (p: CalPost) => p.status === "sent" || (p.status === "scheduled" && firstTime(p) <= data.now);
    const above = today ? list.filter(hasGone) : [];
    const rows = today ? [...above, ...list.filter((p) => !hasGone(p))] : list;
    const gone = above.length;
    out.push(
      <FeedDay key={day} day={day} label={dayLabel(day)} sub={today ? "Today" : undefined}>
        {list.length === 0 ? (
          <Quiet>{quiet && day >= quiet.from && day <= quiet.to ? <><MoonIcon size={16} />Quiet until {quiet.until}</> : "Nothing planned"}</Quiet>
        ) : (
          <ul>
            {rows.flatMap((p, n) => [
              ...(today && n === gone ? [<NowLine key="now" now={data.now} />] : []),
              <FeedRow key={p.id} post={p} onOpen={() => onOpen(p.id)} />,
            ])}
          </ul>
        )}
      </FeedDay>,
    );
  }
  return <div className="space-y-4">{out}</div>;
}

const MAX_IN_CELL = 3;

function MonthPost({ post, past, onOpen }: { post: CalPost; past: boolean; onOpen(): void }) {
  return (
    <button
      type="button"
      onClick={onOpen}
      data-status={post.status}
      className={`flex w-full flex-col gap-0.5 rounded-md px-2 py-1 text-left text-[13px] leading-4 ${past ? "text-ink-2 hover:bg-surface-2/60" : "bg-surface-2 text-ink hover:bg-[var(--m-press)]"}`}
    >
      <span className="flex items-center gap-1.5 whitespace-nowrap">
        <Marks post={post} size={14} className="gap-1" />
        {post.status === "held" ? (
          <span className="flex items-center gap-1.5"><HeldDot />Held</span>
        ) : (
          <span className="font-mono text-xs text-ink-2">{firstTime(post)}</span>
        )}
      </span>
      <span className="truncate font-medium">{post.short ?? post.title}</span>
    </button>
  );
}

function Month({ data, posts, month, onOpen }: { data: CalendarData; posts: CalPost[]; month: string; onOpen(id: string): void }) {
  const weeks = monthWeeks(month);
  const quiet = data.quiet;
  const inQuiet = (day: string) => quiet !== null && day >= quiet.from && day <= quiet.to;
  // days whose "+N more" has been opened show every post
  const [opened, setOpened] = useState<Set<string>>(new Set());
  const toggle = (day: string) => setOpened((s) => { const n = new Set(s); if (!n.delete(day)) n.add(day); return n; });
  return (
    <div>
      <div className="grid grid-cols-7 px-1 pb-2 text-[13px] text-ink-2">
        {["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].map((d) => <span key={d} className="px-2">{d}</span>)}
      </div>
      <div className={`${CARD} overflow-hidden`}>
        {weeks.map((week) => {
          // the quiet stretch is one band across the week's cells it covers, spilled-in days included
          const first = week.findIndex(inQuiet);
          const last = week.length - 1 - [...week].reverse().findIndex(inQuiet);
          const band = first >= 0 ? { first, last } : null;
          return (
            <div key={week[0]} className={`relative grid grid-cols-7 border-t border-line first:border-t-0 ${band ? "pb-11" : ""}`}>
              {week.map((day) => {
                const list = postsOn(posts, day);
                const here = monthOf(day) === month;
                const today = day === data.today;
                const open = opened.has(day);
                const shown = open ? list : list.slice(0, MAX_IN_CELL);
                return (
                  <div key={day} data-day={day} data-today={today || undefined} className="min-h-[124px] border-l border-line p-1 first:border-l-0">
                    <p className="px-1.5 pb-1 pt-1 text-sm">
                      <span className={today ? "inline-grid size-[22px] place-items-center rounded-full bg-ink font-medium text-canvas" : here ? "text-ink" : "text-ink-3"}>{dayOfMonth(day)}</span>
                    </p>
                    <div className="flex flex-col gap-1">
                      {shown.map((p) => <MonthPost key={p.id} post={p} past={day < data.today || p.status === "sent"} onOpen={() => onOpen(p.id)} />)}
                      {list.length > MAX_IN_CELL && (
                        <button type="button" aria-expanded={open} onClick={() => toggle(day)} className="px-2 text-left text-[13px] text-ink-2 hover:text-ink">
                          {open ? "Show less" : `+${list.length - MAX_IN_CELL} more`}
                        </button>
                      )}
                    </div>
                  </div>
                );
              })}
              {band && quiet && (
                <div
                  data-quiet-from={week[band.first]}
                  data-quiet-to={week[band.last]}
                  className="absolute bottom-2 flex items-center gap-2.5 rounded-md bg-surface-2 px-3 py-2 text-[13px] text-ink-2"
                  style={{ left: `calc(${(band.first / 7) * 100}% + 4px)`, right: `calc(${((6 - band.last) / 7) * 100}% + 4px)` }}
                >
                  <MoonIcon size={16} />
                  {week[band.first] === quiet.from && `Quiet until ${quiet.until}`}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}

function Toggle({ mode, onMode }: { mode: "feed" | "month"; onMode(m: "feed" | "month"): void }) {
  return (
    <div role="group" aria-label="Calendar view" className={SEGMENTS}>
      {(["feed", "month"] as const).map((m) => (
        <button
          key={m}
          type="button"
          aria-pressed={mode === m}
          onClick={() => onMode(m)}
          className={segment(mode === m)}
        >
          {m === "feed" ? "Feed" : "Month"}
        </button>
      ))}
    </div>
  );
}

export function CalendarView({ data, posts, onOpen, onWrite }: { data: CalendarData; posts: CalPost[]; onOpen(id: string): void; onWrite(): void }) {
  const [mode, setMode] = useState<"feed" | "month">("feed");
  const [month, setMonth] = useState(monthOf(data.today));
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <PageHeader
          title={
            <span className="flex items-baseline gap-4">
              Calendar
              {mode === "month" && (
                <span className="flex items-center gap-3 text-[15px] font-normal tracking-normal text-ink-2">
                  {monthTitle(month)}
                  <span className="flex items-center">
                    <button type="button" aria-label="Previous month" onClick={() => setMonth(shiftMonth(month, -1))} className="grid size-6 place-items-center rounded-md hover:bg-surface-2">
                      <ChevronRightIcon size={14} className="rotate-180" />
                    </button>
                    <button type="button" aria-label="Next month" onClick={() => setMonth(shiftMonth(month, 1))} className="grid size-6 place-items-center rounded-md hover:bg-surface-2">
                      <ChevronRightIcon size={14} />
                    </button>
                  </span>
                </span>
              )}
            </span>
          }
        >
          <Toggle mode={mode} onMode={setMode} />
          <button type="button" className={button} onClick={onWrite}>
            <PenIcon size={14} />
            Write a post
          </button>
        </PageHeader>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto px-10 pb-s4 pt-2">
        {mode === "feed" ? <Feed data={data} posts={posts} onOpen={onOpen} /> : <Month data={data} posts={posts} month={month} onOpen={onOpen} />}
      </div>
    </div>
  );
}

/* The Drafts view draws its rows with the same pieces. */
export { firstTime, KindIcon, KIND_LABEL, Marks };
