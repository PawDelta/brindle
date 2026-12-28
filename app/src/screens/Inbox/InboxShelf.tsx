import { Component, createRef, useId, useLayoutEffect, useRef, useState, type ReactNode, type Ref, type RefObject } from "react";
import { PersonAvatar } from "../../components/PersonAvatar";
import { formatAgo } from "../Session/GoalPanel";
import { isSentWork, itemKey, type SentWorkItem } from "./items";
import type { ShelfRemind } from "./Remind";
import type { ShelfItem } from "./ShelfDetail";
import { hasUnfinishedReplacement, missingReplacements, SetAsideActions, useSetAside, type SetAsideChat } from "./SetAside";
import "./InboxShelf.css";

type ShelfRow = ShelfItem | SentWorkItem;

export interface InboxShelfProps {
  items: readonly ShelfRow[];
  queue?: RefObject<HTMLDivElement | null>;
  renderDetail(item: ShelfItem): ReactNode;
  sessionTitle?(item: ShelfRow): string | null;
  remind?: ShelfRemind;
  openWork?(request: string): void;
  unavailable?: boolean;
  chat?: SetAsideChat;
}

const askedAt = (item: ShelfRow) => isSentWork(item) ? item.created_at : item.waiting_approval.asked_at;
const versionKey = (item: ShelfRow) => isSentWork(item) ? itemKey(item) : JSON.stringify([
  itemKey(item), item.waiting_approval.version, item.waiting_approval.needs === "revision" ? item.item_key : null,
]);

/** Capture a visible source before React replaces the queue and shelf rows. */
export class InboxShelf extends Component<InboxShelfProps> {
  private section = createRef<HTMLElement>();
  private flights = new Map<string, Animation>();

  getSnapshotBeforeUpdate(previous: InboxShelfProps): Map<string, DOMRect> | null {
    const queue = this.props.queue?.current;
    if (!queue || typeof Element.prototype.animate !== "function" || !window.matchMedia?.("(prefers-reduced-motion: no-preference)").matches) return null;
    const existing = new Set(previous.items.map(versionKey));
    const arrived = this.props.items.filter((item) => !existing.has(versionKey(item)));
    if (!arrived.length) return null;
    const source = [...queue.querySelectorAll<HTMLElement>("[data-waiting-plan]")];
    const viewport = queue.getBoundingClientRect();
    const origins = new Map<string, DOMRect>();
    for (const item of arrived) {
      if (isSentWork(item)) continue;
      const row = source.find((el) => el.dataset.waitingPlan === String(item.waiting_approval.plan));
      const rect = row?.getBoundingClientRect();
      if (rect && rect.height > 0 && rect.top >= viewport.top && rect.top < viewport.bottom) {
        origins.set(versionKey(item), rect);
      }
    }
    return origins;
  }

  componentDidUpdate(_previous: InboxShelfProps, _state: unknown, origins: Map<string, DOMRect> | null) {
    for (const [key, flight] of this.flights) {
      if (!this.props.items.some((item) => versionKey(item) === key)) flight.cancel();
    }
    if (!origins?.size) return;
    const list = this.section.current?.querySelector("[data-shelf-body]");
    const viewport = list?.getBoundingClientRect();
    if (!list || !viewport) return;
    for (const row of list.querySelectorAll<HTMLElement>("[data-shelf-key]")) {
      const key = row.dataset.shelfKey ?? "";
      const from = origins.get(key);
      const to = row.getBoundingClientRect();
      if (!from || to.top < viewport.top || to.top >= viewport.bottom) continue;
      const ghost = document.createElement("div");
      ghost.className = "inbox-shelf-flight";
      ghost.textContent = row.querySelector("[data-shelf-title]")?.textContent ?? "";
      ghost.setAttribute("aria-hidden", "true");
      Object.assign(ghost.style, { left: `${to.left}px`, top: `${to.top}px`, width: `${to.width}px` });
      document.body.append(ghost);
      row.dataset.flight = "true";
      const flight = ghost.animate([
        { transform: `translate(${from.left - to.left}px, ${from.top - to.top}px)` },
        { transform: "translate(0, 0)", opacity: 0.75 },
      ], { duration: 380, easing: "ease-in-out" });
      this.flights.set(key, flight);
      const clear = () => {
        delete row.dataset.flight;
        ghost.remove();
        if (this.flights.get(key) === flight) this.flights.delete(key);
      };
      void flight.finished.then(clear, clear);
    }
  }

  componentWillUnmount() {
    for (const flight of this.flights.values()) flight.cancel();
  }

  render() {
    return <ShelfContent {...this.props} sectionRef={this.section} />;
  }
}

/** The bottom shelf owns expansion and selection. The screen supplies session-scoped rows. */
function ShelfContent({ items: feed, renderDetail, sectionRef, remind, openWork, unavailable, chat, sessionTitle }: InboxShelfProps & { sectionRef: Ref<HTMLElement> }) {
  const [open, setOpen] = useState(false);
  const [shelfWidth, setShelfWidth] = useState(0);
  const [selected, setSelected] = useState<ShelfItem>();
  const [lastItems, setLastItems] = useState(feed);
  const [arrivals, setArrivals] = useState(new Set<string>());
  const heading = useRef<HTMLButtonElement>(null);
  const body = useRef<HTMLDivElement>(null);
  const savedScroll = useRef(0);
  const focusRow = useRef(false);
  const id = useId();
  const { setAside, refreshAside } = useSetAside(chat?.account);
  const missing = chat ? missingReplacements(chat.account, new Set(feed.filter(isSentWork).map((item) => item.request_id))) : [];
  const items = missing.length ? [...feed, ...missing] : feed;
  const selectedKey = selected && versionKey(selected);
  const liveSelection = selectedKey && items.find((item): item is ShelfItem => !isSentWork(item) && versionKey(item) === selectedKey);
  const writingKey = remind?.writing && versionKey(remind.writing);
  const visible = items.length > 0 || !!selected || !!writingKey;
  const wasWriting = useRef(writingKey);

  // Cancel, Escape and Send give the keyboard back to the row's Remind, or the heading if the row left.
  useLayoutEffect(() => {
    const before = wasWriting.current;
    wasWriting.current = writingKey;
    if (!before || writingKey || document.activeElement !== document.body) return;
    const button = [...body.current?.querySelectorAll<HTMLElement>("[data-remind]") ?? []].find((el) => el.dataset.remind === before);
    (button ?? heading.current)?.focus({ preventScroll: true });
  }, [writingKey]);

  useLayoutEffect(() => {
    const shelf = heading.current?.parentElement;
    if (!shelf || !visible) return;
    setShelfWidth(shelf.clientWidth);
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(([entry]) => setShelfWidth(entry.contentRect.width));
    observer.observe(shelf);
    return () => observer.disconnect();
  }, [visible]);

  if (lastItems !== feed) {
    setLastItems(feed);
    const previous = new Set(lastItems.map(versionKey));
    const next = new Set(feed.map(versionKey));
    if (next.size !== previous.size || [...next].some((key) => !previous.has(key))) {
      setArrivals(new Set([...next].filter((key) => !previous.has(key))));
    }
    if (liveSelection && liveSelection !== selected) setSelected(liveSelection);
    if (!liveSelection && selected?.waiting_approval.needs === "revision") setSelected(undefined);
    if (!items.length && !writingKey && (!selected || selected.waiting_approval.needs === "revision")) setOpen(false);
  }

  useLayoutEffect(() => {
    if (open && body.current) body.current.scrollTop = savedScroll.current;
  }, [open]);

  useLayoutEffect(() => {
    if (!focusRow.current) return;
    focusRow.current = false;
    const row = body.current?.querySelector<HTMLButtonElement>('button[aria-expanded="true"]');
    row?.focus({ preventScroll: true });
    row?.scrollIntoView?.({ block: "nearest" });
  }, [open, selectedKey]);

  const status = unavailable && <p className="inbox-shelf-empty" role="status">Can't reach Team chat right now</p>;
  if (!visible) return status || null;

  // A feed update can arrive before an action's response. Keep the same keyed
  // detail mounted so it can show the response even after its row has left the feed.
  const shown = open && selected && !liveSelection ? [...items, selected] : [...items];
  // So does a row being written on, to say there why it can't be sent.
  if (writingKey && !shown.some((item) => versionKey(item) === writingKey)) shown.push(remind!.writing!);
  const alerts = new Map(shown.flatMap((item) => {
    const alert = isSentWork(item) && setAside(item);
    return alert ? [[versionKey(item), alert] as const] : [];
  }));
  const sorted = shown.sort((a, b) => Number(alerts.has(versionKey(b))) - Number(alerts.has(versionKey(a)))
    || Number(arrivals.has(versionKey(b))) - Number(arrivals.has(versionKey(a)))
    || (askedAt(a) ?? Infinity) - (askedAt(b) ?? Infinity));
  const namesByFirst = new Map<string, Set<string>>();
  for (const item of items) {
    const people = isSentWork(item) ? item.to_person ? [item.to_person] : [] : item.waiting_approval.waiting_on;
    for (const person of people) {
      const first = person.name?.trim().split(/\s+/)[0];
      if (!first) continue;
      const subs = namesByFirst.get(first) ?? new Set<string>();
      subs.add(person.sub);
      namesByFirst.set(first, subs);
    }
  }
  const closeSelection = () => {
    setSelected(undefined);
    if (!items.length) setOpen(false);
  };
  const toggle = () => {
    if (open) {
      savedScroll.current = body.current?.scrollTop ?? 0;
      setSelected(undefined);
    }
    setOpen(!open);
  };
  // Reserve space for the disclosure when another card would leave it outside the shelf.
  const previews = shelfWidth === 0 ? 3 : [4, 3, 2].find((count) =>
    shelfWidth >= 190 * count + 8 * (count - 1) + (items.length > count ? 48 : 0)) ?? 1;
  const more = items.length - previews;
  const row = (item: ShelfRow) => {
    const key = versionKey(item);
    const session = sessionTitle?.(item);
    const work = isSentWork(item);
    const waiting = work ? item.to_person ? [item.to_person] : [] : item.waiting_approval.waiting_on;
    const asked = askedAt(item);
    const approved = work ? 0 : item.waiting_approval.approved_by.length;
    const needs = work ? undefined : item.waiting_approval.needs;
    const revision = needs === "revision";
    const person = waiting[0];
    const alert = open ? alerts.get(key) : undefined;
    const names = waiting.map((p) => {
      const name = p.name?.trim();
      const first = name?.split(/\s+/)[0];
      return !open && first && namesByFirst.get(first)?.size === 1 ? first : name;
    }).filter(Boolean);
    const who = names.length === waiting.length && names.length ? names.join(", ")
      : work && !person ? "The organization" : revision || work ? "A teammate" : `${waiting.length} ${waiting.length === 1 ? "person" : "people"}`;
    const landed = arrivals.has(key);
    const sentAt = open && !work ? remind?.offer(item)?.sentAt : undefined;
    return <button type="button" className="inbox-shelf-row" data-arrived={landed || undefined} data-shelf-key={key}
      aria-describedby={alert && item.set_aside_note ? `${id}-aside-${key}` : undefined}
      aria-expanded={work ? undefined : open && selectedKey === key} onClick={() => {
        if (work) {
          openWork?.(item.request_id);
          return;
        }
        remind?.cancel();
        if (!open) {
          focusRow.current = true;
          setOpen(true);
        }
        if (open && selectedKey === key) closeSelection();
        else setSelected(item);
      }}>
      <PersonAvatar name={person?.name ?? ""} sub={person?.sub} size={open ? "md" : "sm"} quiet />
      <span className="min-w-0">
        <span className="block truncate font-medium text-ink" data-shelf-title>{item.detail || item.reason}</span>
        {session && <span className="block truncate text-xs text-ink-2">{session}</span>}
        <span className="block truncate text-xs text-ink-2">
          {who}{alert ? <> <span className="text-sap">set this aside{alert.date && ` until ${alert.date}`}</span></>
            : ` to ${work ? "do" : revision ? "revise" : "approve"}`}
          {asked != null && <span className={open ? undefined : "inbox-shelf-age"}> · {open ? "asked " : ""}{formatAgo(asked)}</span>}
          {open && !revision && approved > 0 && ` · ${approved} approved`}
          {sentAt !== undefined && ` · reminded ${formatAgo(sentAt / 1000)}`}
        </span>
      </span>
      {landed && !work && <span className="inbox-shelf-sent" aria-label={revision ? "Changes requested" : "Sent for approval"}>Sent</span>}
    </button>;
  };

  return <section ref={sectionRef} className="inbox-shelf" aria-label="Sent to teammates" data-expanded={open}>
    {status}
    <button ref={heading} type="button" className="inbox-shelf-heading" aria-expanded={open} aria-controls={id} onClick={toggle}>
      <span>Sent to teammates <span className="inbox-shelf-count">{items.length}</span></span>
      <svg aria-hidden="true" viewBox="0 0 12 12" width="12" height="12" fill="none" stroke="currentColor" strokeWidth="1.5">
        <path d={open ? "M3 4.5 6 7.5 9 4.5" : "M3 7.5 6 4.5 9 7.5"} strokeLinecap="round" strokeLinejoin="round" />
      </svg>
    </button>
    <div id={id} ref={body} data-shelf-body className={open ? "inbox-shelf-list" : "inbox-shelf-previews"}>
      {(open ? sorted : sorted.slice(0, previews)).map((item) => {
        const key = versionKey(item);
        const writing = open && writingKey === key;
        const plan = isSentWork(item) ? undefined : item;
        const offer = plan && open && !writing ? remind?.offer(plan) : undefined;
        const sent = !!offer && (offer.sending || offer.sentAt !== undefined);
        const alert = open ? alerts.get(key) : undefined;
        return <div key={key} className="inbox-shelf-item min-w-0" data-selected={open && (selectedKey === key || writing) || undefined}
          data-alert={alert ? true : undefined}
          data-remind-state={offer ? sent ? "sent" : "ready" : undefined}>
          {row(item)}
          {open && chat && isSentWork(item) && (alert || hasUnfinishedReplacement(chat.account, item))
            && <SetAsideActions item={item} chat={chat} noteId={`${id}-aside-${key}`} alert={alert} onResolved={refreshAside} />}
          {offer && plan && <span className="inbox-shelf-remind">
            <button type="button" className="btn btn-quiet text-xs" data-remind={key} aria-disabled={sent || undefined}
              aria-describedby={sent ? `${id}-${key}` : undefined} onClick={() => {
                if (sent) return;
                setSelected(undefined);
                remind!.start(plan);
              }}>Remind {offer.name}</button>
            {sent && <span id={`${id}-${key}`} className="-ml-2 mr-2 text-xs text-ink-3">{offer.sending ? "sending…" : "again tomorrow"}</span>}
          </span>}
          {writing && remind!.box()}
          {plan && open && !writing && selectedKey === key && renderDetail(plan)}
        </div>;
      })}
      {!open && more > 0 && <button type="button" className="inbox-shelf-more" onClick={() => {
        heading.current?.focus({ preventScroll: true });
        setOpen(true);
      }} aria-label={`Show ${more} more`}>+{more}</button>}
    </div>
  </section>;
}
