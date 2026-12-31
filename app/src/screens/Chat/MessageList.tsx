/* A conversation's messages, oldest at the top, with a line for each day, the messages still on their way
   (pending) at the foot, and "Show older" while the cache holds more above (Team chat card c1;
   docs/design/team-chat/spec.md, section 5.8). It stays at the foot while new rows arrive if the person was
   there, and says when they reach the end (`onEnd`, which c2 turns into a read marker). */

import { useTimeFormat } from "../../lib/timeFormat";
import { PageOnTop } from "../../lib/inFront";
import { useContext, useEffectEvent, useLayoutEffect,useRef, useState, type ReactElement, type ReactNode } from "react";
import { quiet } from "../../components/ui";
import type { ChatBy, ChatPendingDTO, ChatPostDTO } from "../../store/chat";
import { dayLabel } from "./messageTime";
import { isTeamSuggestion } from "./RuleSuggestion";

export interface MessageListProps {
  visible?: boolean;
  messages: ChatPostDTO[];
  pending: ChatPendingDTO[];
  more: boolean;
  onOlder(): void;
  /* After each of these seqs, rows are missing up to the next row (the window's gaps): "Show newer" there reads on. */
  gaps?: number[];
  onNewer?(after: number): void;
  renderRow(message: ChatPostDTO, continued: boolean): ReactNode;
  readSeq: number;
  openingUnread?: { after: number; through?: number };
  onEnd(seq: number | null): void; // null withdraws a deferred read when the end is no longer visible
  /* The newest event (an edit or a delete as well as a message) read from the server's cache: the foot is read
     through it, though the rows end at an earlier message. */
  watermark?: number;
  /* The rows are a kept copy not read since: reaching their end reads nothing. */
  restored?: boolean;
  /* A pending row; plain text with its state when absent. */
  renderPending?(pending: ChatPendingDTO): ReactNode;
  /* A message to bring into view (ChannelView's `at`). Each explicit pick is a new object, so picking the
     same message again scrolls to it again. */
  at?: Chosen;
  /* Shown when there are no messages yet. */
  empty?: ReactNode;
  intro?: ReactNode;
  label: string;
  thread?: boolean;
}

/* A message chosen to be shown (a search hit): its seq in this log. */
export interface Chosen { seq: number }

const dayOf = (at?: number) => (at ? new Date(at * 1000).toDateString() : "");
const RUN_GAP_SECONDS = 15 * 60;

function sameSender(a?: ChatBy, b?: ChatBy) {
  if (!a || !b || a.kind !== b.kind) return false;
  switch (a.kind) {
    case "brindle": return true;
    case "person":
    case "slack": return !!a.sub && a.sub === b.sub;
    case "agent":
    case "supervisor": return !!a.session && a.session === b.session && a.sub === b.sub;
    default: return false;
  }
}

/* Use proximity for a tail that has no measurable message row. */
const NEAR = 48;

export function MessageList({ messages: stored, pending, more, onOlder, gaps = [], onNewer, renderRow, readSeq, openingUnread, onEnd, watermark = 0, restored = false, renderPending, at, empty, intro, label, thread = false, visible: shown = true }: MessageListProps): ReactElement {
  useTimeFormat();
  const onTop = useContext(PageOnTop);
  const visible = shown && onTop;
  // brindle's own rule suggestions are decided under Team rules, so the channel shows none of them.
  const messages = stored.filter((m) => !isTeamSuggestion(m));
  const host = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const lastEntry = useRef<HTMLDivElement>(null);
  const lastFootTop = useRef<number | null>(0); // null while the reader is away from the foot
  const lastSize = useRef("");
  const newest = messages[messages.length - 1]?.seq ?? 0;
  // What the foot has read through: the last message, or a later event the rows do not show.
  const foot = Math.max(newest, watermark);
  // Older rows prepended by a page change the oldest seq, and may bring `at` into the list.
  const oldest = messages[0]?.seq ?? 0;
  const hasIntro = !!intro;
  const shownAt = useRef<Chosen | undefined>(undefined);
  const [lit, setLit] = useState<Chosen>(); // the chosen message, highlighted until its animation ends
  // A fill of a gap brings `at` in between rows without moving either end: it is scrolled to once it is there.
  const atLoaded = !!at && messages.some((m) => m.seq === at.seq);
  const firstUnread = !thread && openingUnread ? messages.find((m) => m.seq > openingUnread.after
    && (openingUnread.through === undefined || m.seq <= openingUnread.through))?.seq : undefined;

  const check = (pin = false) => {
    const el = host.current;
    // Scroll events can arrive while older pages are still loading for a search hit.
    if (!visible || !el || (at && shownAt.current !== at)) return;
    const { scrollHeight, clientHeight } = el;
    const remaining = () => scrollHeight - el.scrollTop - clientHeight;
    // A layout change can lower the offset (scroll anchoring, a shorter page) before we pin after it: the reader
    // leaves the foot only by a scroll at an unchanged size.
    const size = `${scrollHeight} ${clientHeight}`;
    const resized = size !== lastSize.current;
    lastSize.current = size;
    if (!pin && !resized && remaining() > 1 && lastFootTop.current !== null && el.scrollTop < lastFootTop.current) lastFootTop.current = null;
    if (pin && lastFootTop.current !== null) el.scrollTop = scrollHeight;
    const atFoot = remaining() <= 1;
    if (atFoot) lastFootTop.current = el.scrollTop;
    const end = lastEntry.current?.getBoundingClientRect();
    const top = el.getBoundingClientRect().top;
    // At the foot the reader has reached the end even if outbox rows fill the viewport.
    const inView = atFoot || (end?.height ? end.bottom > top && end.bottom <= top + clientHeight + 1 : remaining() <= NEAR);
    onEnd(!restored && inView && foot > readSeq ? foot : null);
  };
  const checkEnd = useEffectEvent(check);

  useLayoutEffect(() => {
    if (!visible) return onEnd(null);
    const el = host.current;
    if (!el) return;
    if (at && shownAt.current !== at) {
      const row = el.querySelector(`[data-message-entry] [data-seq="${at.seq}"]`);
      if (!row) return onEnd(null);
      shownAt.current = at;
      setLit(at);
      lastFootTop.current = null;
      row.scrollIntoView?.({ block: "center" });
      // The message may be at the end, with nothing to scroll: that is read too (c2).
      check();
      return;
    }
    check(true);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [newest, foot, oldest, pending.length, hasIntro, at, atLoaded, visible, restored]);

  useLayoutEffect(() => {
    if (!visible) return;
    const recheck = () => checkEnd();
    window.addEventListener("focus", recheck);
    document.addEventListener("visibilitychange", recheck);
    return () => {
      window.removeEventListener("focus", recheck);
      document.removeEventListener("visibilitychange", recheck);
    };
  }, [visible]);

  useLayoutEffect(() => {
    const el = host.current;
    const body = content.current;
    if (!visible || !el || !body || typeof ResizeObserver === "undefined") return;
    // Cards can grow after their messages have already appeared. The scroll host itself may not resize.
    const observer = new ResizeObserver(() => checkEnd(true));
    observer.observe(body);
    observer.observe(el);
    return () => observer.disconnect();
  }, [at, visible]);

  let lastDay = "";
  let gapAt = 0;                                     // the next of `gaps` to show
  const spacing = "mt-4";
  return (
    <div ref={host} role="log" aria-label={label} data-testid="message-list" onScroll={() => check()}
      className={`min-h-0 flex-1 overflow-y-auto pb-2 ${thread ? "px-4 pt-4" : "px-6"}`}>
      <div ref={content} className="flow-root w-full">
        {intro}
        {more && <div className="flex justify-center py-2"><button type="button" className={`${quiet} text-xs`} onClick={onOlder}>Show older messages</button></div>}
        {messages.length === 0 && pending.length === 0 && empty}
        {messages.map((m, i) => {
          const day = dayOf(m.at);
          const divider = !thread && day && day !== lastDay ? (
            <div className="flex items-center gap-3 text-[11px] font-semibold uppercase leading-none tracking-[0.08em] text-ink-3" role="separator">
              {dayLabel(new Date(m.at! * 1000))}<span className="h-px flex-1 bg-line" />
            </div>
          ) : null;
          if (day) lastDay = day;
          let gap: number | undefined;
          while (gapAt < gaps.length && m.seq > gaps[gapAt]) gap = gaps[gapAt++];
          const previous = messages[i - 1];
          const pause = !!previous?.at && !!m.at && Math.abs(m.at - previous.at) >= RUN_GAP_SECONDS;
          const unread = m.seq === firstUnread;
          const continued = gap === undefined && !divider && !unread && !pause && sameSender(previous?.by, m.by);
          return <div key={m.seq} ref={m.seq === newest ? lastEntry : undefined} data-message-entry data-lit={lit?.seq === m.seq || undefined} onAnimationEnd={(e) => { if (e.target === e.currentTarget) setLit(undefined); }}
            className={`flex flex-col ${continued ? "mt-1 [[data-message-entry]:has([data-attachment=plan])+&]:mt-4" : pause && !divider ? "mt-6" : spacing}`}>
            {gap !== undefined && <div className="flex justify-center py-2" data-testid="message-gap"><button type="button" className={`${quiet} text-xs`} onClick={() => onNewer?.(gap)}>Show newer messages</button></div>}
            {divider && <div className="mb-4">{divider}</div>}
            {unread && <div role="separator" aria-label="New" className="mb-4 flex items-center gap-3 text-xs font-semibold text-ink">
              New<span className="h-px flex-1 bg-line-strong" />
            </div>}
            {renderRow(m, continued)}
          </div>;
        })}
        {pending.map((p) => (
          <div key={p.client_id} className={spacing} data-testid="pending-row" data-state={p.state ?? "waiting"}>
            {renderPending ? renderPending(p) : <p className="text-sm text-ink-2">{p.text}</p>}
          </div>
        ))}
      </div>
    </div>
  );
}
