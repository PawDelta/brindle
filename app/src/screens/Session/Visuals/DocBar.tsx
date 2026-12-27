/* The design doc reader's toolbar (PlanReader.tsx): Back and the title with its one number ("rev 3",
   or "Version 2" while a version is frozen), then who else is in the doc, the Markdown switch, the
   mode, Share and the doc's own actions. Share opens over the doc instead of pushing it down. */

import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { useTopEffect } from "../../../lib/inFront";
import { button, quiet } from "../../../components/ui";
import { Menu } from "./PlanDesignDoc";
import type { Mode } from "./PlanReader";

export function MarkdownButton({ pressed, onToggle }: { pressed: boolean; onToggle(): void }) {
  return (
    <button type="button" aria-pressed={pressed} title="Show the plan as Markdown, or as the page" data-testid="doc-markdown-switch" onClick={onToggle}
      className={`${button} text-xs ${pressed ? "!border-transparent bg-here text-ink" : ""}`}>
      <svg viewBox="0 0 16 16" aria-hidden className="size-3.5 fill-none stroke-current stroke-[1.5]" strokeLinecap="round" strokeLinejoin="round"><path d="M5.5 4.5L2 8l3.5 3.5M10.5 4.5L14 8l-3.5 3.5" /></svg>
      Markdown
    </button>
  );
}

/* Whether the planning doc's comment margin is hidden: this person's choice, kept on this device
   across plans and restarts. */
export const COMMENTS_HIDDEN_KEY = "brindle.plan.commentsHidden";
export function useCommentsHidden(): [boolean, (hidden: boolean) => void] {
  const [hidden, setHidden] = useState(() => {
    try {
      return localStorage.getItem(COMMENTS_HIDDEN_KEY) === "1";
    } catch {
      return false;
    }
  });
  const set = useCallback((next: boolean) => {
    setHidden(next);
    try {
      if (next) localStorage.setItem(COMMENTS_HIDDEN_KEY, "1");
      else localStorage.removeItem(COMMENTS_HIDDEN_KEY);
    } catch {
      // Not kept on this device: it still applies until the reader closes.
    }
  }, []);
  return [hidden, set];
}

/* The toolbar's comments button (design: comments-button): a bubble and the count of unresolved
   threads the person can see, rust while one of them is a reviewer's change request. Pressing it
   hides the margin or brings it back; the button looks the same either way, and its tip says which. */
export function CommentsButton({ count, requests, hidden, onToggle, planHeading }: { count: number; requests: { count: number; from: string }; hidden: boolean; onToggle(): void; planHeading?: RefObject<HTMLElement | null> }) {
  const request = requests.count > 0;
  const tipId = useId();
  const anchor = useRef<HTMLSpanElement>(null);
  const tip = useRef<HTMLSpanElement>(null);
  const [pointing, setPointing] = useState(false);
  const [focusVisible, setFocusVisible] = useState(false);
  const open = pointing || focusVisible;

  useLayoutEffect(() => {
    const buttonWrap = anchor.current;
    const panel = tip.current;
    if (!open || !buttonWrap || !panel) return;
    const place = () => {
      // With comments shown, keep the tip on the reading side of the margin.
      const { left, right, top, bottom } = buttonWrap.getBoundingClientRect();
      const preferred = hidden ? left : right - panel.offsetWidth;
      const x = Math.max(16, Math.min(preferred, window.innerWidth - panel.offsetWidth - 16));
      panel.style.left = `${x - left}px`;
      const heading = planHeading?.current?.getBoundingClientRect();
      const belowButton = bottom + 7;
      const overlapsHeading = heading && x < heading.right && x + panel.offsetWidth > heading.left
        && belowButton < heading.bottom && belowButton + panel.offsetHeight > heading.top;
      panel.style.top = `${(overlapsHeading ? heading.bottom + 7 : belowButton) - top}px`;
    };
    place();
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return () => {
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [open, count, requests.count, requests.from, hidden, planHeading]);

  return (
    <span ref={anchor} className="relative inline-flex">
      <button type="button" className={`${quiet} !gap-[5px] !px-[7px]`} data-testid="plan-comments-button" data-count={count} data-request={request || undefined}
        aria-pressed={!hidden} aria-label={`Comments, ${count} unresolved`} aria-describedby={tipId} onClick={onToggle}
        onPointerEnter={(e) => { if (e.pointerType !== "touch") setPointing(true); }}
        onPointerLeave={() => setPointing(false)}
        onPointerDown={() => { setPointing(false); setFocusVisible(false); }}
        onFocus={(e) => setFocusVisible(e.currentTarget.matches(":focus-visible"))}
        onBlur={() => setFocusVisible(false)}
        onKeyDown={(e) => setFocusVisible(e.currentTarget.matches(":focus-visible"))}>
        <svg viewBox="0 0 16 16" aria-hidden className="size-[15px] flex-none fill-none stroke-current stroke-[1.4]" strokeLinecap="round" strokeLinejoin="round">
          <path d="M3 3h10a1.25 1.25 0 0 1 1.25 1.25v5.5A1.25 1.25 0 0 1 13 11H8.25L5 13.6V11H3a1.25 1.25 0 0 1-1.25-1.25v-5.5A1.25 1.25 0 0 1 3 3z" />
        </svg>
        {count > 0 && <span className={`min-w-2 text-center text-[12.5px] leading-none tabular-nums ${request ? "font-semibold text-ink" : "font-medium"}`}>{count}</span>}
      </button>
      <span ref={tip} role="tooltip" id={tipId} data-testid="plan-comments-tip" data-state={open ? "open" : "closed"}
        className={`pointer-events-none absolute left-0 top-[calc(100%+7px)] z-30 hidden w-max gap-[3px] rounded-[6px] border border-line-strong bg-canvas px-[11px] pb-[9px] pt-2 text-left font-sans text-[12.5px] leading-[1.45] text-ink-2 shadow-[0_18px_44px_-18px_rgba(0,0,0,.75)] data-[state=open]:grid ${hidden ? "max-w-[min(300px,calc(100vw-32px))]" : "max-w-[min(232px,calc(100vw-32px))]"}`}>
        <span className="font-medium text-ink">{count === 1 ? "1 unresolved comment" : `${count} unresolved comments`}</span>
        {request && <span className="text-ink">{requests.count === 1 ? `1 is a change request from ${requests.from}` : `${requests.count} are change requests from ${requests.from}`}</span>}
        <span className="text-[12px] text-ink-3">{hidden ? "Comments are hidden. Press to show them." : "Press to hide comments."}</span>
      </span>
    </span>
  );
}

/* A toolbar button with its panel over the page under it. Escape or a click outside closes it. */
export function Popover({ label, trigger, state, open, onClose, children }: { label: string; trigger: ReactNode; state: string | null; open: boolean; onClose(): void; children: ReactNode }) {
  const box = useRef<HTMLDivElement>(null);
  useTopEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => {
      if (box.current && !box.current.contains(e.target as Node)) onClose();
    };
    const esc = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        onClose();
        box.current?.querySelector("button")?.focus();
      }
    };
    document.addEventListener("mousedown", away);
    window.addEventListener("keydown", esc, true);
    return () => {
      document.removeEventListener("mousedown", away);
      window.removeEventListener("keydown", esc, true);
    };
  }, [open, onClose]);
  return (
    <div ref={box} className="relative">
      {trigger}
      {state && (
        <div role="dialog" aria-label={label} data-state={state} hidden={!open} className={open ? "absolute right-0 top-[calc(100%+6px)] z-30 grid w-[280px] max-w-[65vw] gap-2 rounded-md border border-line-strong bg-canvas-2 p-3 text-[12.5px] shadow-[0_16px_40px_-16px_rgba(0,0,0,.6)]" : "hidden"}>
          {children}
        </div>
      )}
    </div>
  );
}

type ReaderSection = { id: string; title: string };

const sectionMenuWidth = "min-w-0 max-w-[46vw]";
const sectionMenuButton = `${quiet} max-w-full !gap-1.5 !px-1.5 font-semibold !text-ink`;

function SectionMenu({ title, sections, onJump, scrollPane }: {
  title: string;
  sections: readonly ReaderSection[];
  onJump(id: string): void;
  scrollPane?: RefObject<HTMLElement | null>;
}) {
  const [open, setOpen] = useState(false);
  const [current, setCurrent] = useState<string | null>(null);
  useEffect(() => {
    const pane = scrollPane?.current;
    if (!pane) return;
    const ids = new Map(sections.map(({ id }) => [`plan-${id}`, id]));
    const read = () => {
      const top = pane.getBoundingClientRect().top;
      let visible: string | null = null;
      let last: string | null = null;
      for (const element of pane.querySelectorAll("[id^='plan-']")) {
        const id = ids.get(element.id);
        if (id === undefined) continue;
        last = id;
        if (element.getBoundingClientRect().top - top < 140) visible = id;
      }
      // A short final section might never reach the top of the pane.
      const atEnd = pane.scrollTop > 0 && pane.scrollHeight - pane.scrollTop - pane.clientHeight < 2;
      setCurrent(atEnd ? last : visible);
    };
    read();
    pane.addEventListener("scroll", read);
    return () => pane.removeEventListener("scroll", read);
  }, [scrollPane, sections]);

  const jump = useCallback((id: string) => {
    setCurrent(id);
    setOpen(false);
    onJump(id);
  }, [onJump]);
  useTopEffect(() => {
    const step = (event: KeyboardEvent) => {
      if (event.key !== "[" && event.key !== "]") return;
      if (event.defaultPrevented || event.isComposing || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
      const target = event.target;
      if (target instanceof Element && target.closest("input, textarea, select, [contenteditable]:not([contenteditable='false'])")) return;
      const index = sections.findIndex(({ id }) => id === current);
      const next = sections[index + (event.key === "]" ? 1 : -1)];
      if (!next) return;
      event.preventDefault();
      jump(next.id);
    };
    window.addEventListener("keydown", step);
    return () => window.removeEventListener("keydown", step);
  }, [current, jump, sections]);

  return (
    <div className={sectionMenuWidth}>
      <Menu heading="h2" label={<><span className="min-w-0 truncate">{title}</span><span aria-hidden className="font-normal text-ink-2">▾</span></>} title="Go to a section"
        buttonClass={`${sectionMenuButton} ${open ? "bg-surface-2" : ""}`}
        place="down" panelClass="!right-auto left-0 w-[288px] max-w-[80vw] max-h-[60vh] overflow-auto !gap-px !p-1.5" open={open} onOpenChange={setOpen} testid="plan-sections-menu">
        <nav aria-label="Sections" className="grid gap-px">
          <div className="px-2 pb-1 pt-1 text-[11px] font-semibold uppercase leading-[1.45] tracking-[0.08em] text-ink-2">Sections</div>
          {sections.map(({ id, title: sectionTitle }, index) => (
            <button key={id} type="button" data-section={id} aria-current={current === id} onClick={() => jump(id)}
              className="flex cursor-pointer items-baseline gap-2.5 rounded-md border-0 bg-transparent px-2 py-[5px] text-left text-[12.5px] leading-[1.4] text-ink-2 hover:bg-surface-2 hover:text-ink aria-[current=true]:bg-surface-2 aria-[current=true]:font-medium aria-[current=true]:text-ink">
              <span className="w-2.5 flex-none font-mono text-[11px] font-normal text-ink-3">{index + 1}</span>
              {sectionTitle}
            </button>
          ))}
        </nav>
      </Menu>
    </div>
  );
}

export function ReaderBar({ lead, title, sections, planningDoc, pendingSections, onJump, scrollPane, version, badges, presence, markdown, queue, comments, modes, share, zoom, actions }: {
  /* Back and any controls before the title. Existing callers can include their title here. */
  lead: ReactNode;
  title?: string;
  sections?: readonly ReaderSection[];
  planningDoc?: boolean;
  pendingSections?: boolean;
  onJump?(id: string): void;
  scrollPane?: RefObject<HTMLElement | null>;
  /* "rev 3" or "Version 2". */
  version?: ReactNode;
  badges?: ReactNode;
  presence?: ReactNode;
  queue?: ReactNode;
  /* The comments button, directly left of the mode. */
  comments?: ReactNode;
  markdown?: { pressed: boolean; onToggle(): void };
  modes?: { picker: ReactNode; current: Mode };
  share?: ReactNode;
  /* The zoom control (DocZoom.tsx), just before the actions, so it sits left of Export. */
  zoom?: ReactNode;
  actions?: ReactNode;
}) {
  const titleControl = title === undefined ? null : sections?.length && onJump
    ? <SectionMenu title={title} sections={sections} onJump={onJump} scrollPane={scrollPane} />
    : pendingSections
      ? <div className={sectionMenuWidth}>
        <h2 title={title} className={`${sectionMenuButton} m-0 !cursor-default`}>
          <span className="min-w-0 truncate">{title}</span>
          <span aria-hidden className="invisible font-normal">▾</span>
        </h2>
      </div>
      : <h2 title={title} className="min-w-0 truncate text-[13px] font-semibold">{title}</h2>;
  const editingControls = <>{comments}{modes?.picker}{share}</>;
  return (
    <header className={planningDoc
      ? "@container/plan-toolbar shrink-0 border-b border-line"
      : "flex min-h-[45px] flex-wrap items-center gap-x-2 gap-y-1 border-b border-line px-s2 py-2"}>
      <div className={planningDoc
        ? "grid grid-cols-[minmax(0,1fr)] items-center gap-x-2 gap-y-1 px-s2 py-2 @min-[760px]/plan-toolbar:grid-cols-[minmax(230px,1fr)_minmax(0,max-content)]"
        : "contents"}>
        <div className={`flex flex-1 items-center gap-2 ${planningDoc ? "h-7 min-w-0" : "min-w-[min(230px,100%)]"}`}>
          {lead}
          {titleControl}
          {version}
          {badges}
        </div>
        {/* Reserve the same compact rows before the reader knows which controls it can offer. */}
        {planningDoc ? (
          <div data-testid="plan-toolbar-trailing" className="grid min-w-0 grid-cols-[minmax(0,1fr)_auto] items-center gap-x-2 gap-y-1 @min-[520px]/plan-toolbar:flex @min-[520px]/plan-toolbar:justify-end">
            <div className="flex min-w-0 items-center gap-2 overflow-hidden [&>ul]:min-w-0 [&>ul]:overflow-hidden">
              {presence}
              {queue}
            </div>
            <div className="flex h-7 shrink-0 items-center justify-end gap-2">{editingControls}</div>
            <div className="col-span-2 flex min-h-7 min-w-0 items-center justify-end [&>div]:min-w-0 [&>div]:flex-nowrap [&>div]:!py-0 [&>div>button]:min-w-0">{zoom}{actions}</div>
          </div>
        ) : (presence || markdown || queue || comments || modes || share || zoom || actions) && (
          <div data-testid="plan-toolbar-trailing" className="ml-auto flex min-w-0 flex-wrap items-center justify-end gap-x-2 gap-y-1">
            {presence}
            {markdown && <MarkdownButton pressed={markdown.pressed} onToggle={markdown.onToggle} />}
            {queue}
            {editingControls}
            {zoom}
            {actions}
          </div>
        )}
      </div>
    </header>
  );
}
