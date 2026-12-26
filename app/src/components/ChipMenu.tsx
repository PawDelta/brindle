/* A chip in a composer's toolbar that opens a menu under it (New session's
   project and CLI chips): the chip says what is picked, the menu lists the
   choices (the picked one ticked) and any actions after a rule. ↑ ↓ move
   through the items, Enter or a click picks one, Escape or a click outside
   closes it and focus goes back to the chip. A searchable menu opens on a
   search box that narrows the choices as you type (actions stay listed);
   ↓ goes into the list and Enter picks the first choice left. */

import { useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { CheckIcon, ChevronDownIcon, SearchIcon } from "./icons";

export interface ChipMenuItem {
  key: string;
  label: ReactNode;
  /* Picked (ticked) or not, for a choice; left out for an action. */
  checked?: boolean;
  /* An action's icon, in the tick's place. */
  icon?: ReactNode;
  /* Quiet words at the item's right (a project's running count, "signed in"). */
  detail?: ReactNode;
  onSelect(): void;
}

/* A rule between the choices and the actions. */
export const SEPARATOR = "separator" as const;

/* A group's name over the choices that follow it (New session's "In its own terminal", "In brindle"). */
export interface ChipMenuGroup {
  group: string;
}

type Entry = ChipMenuItem | ChipMenuGroup | typeof SEPARATOR;
const isGroup = (item: Entry): item is ChipMenuGroup => item !== SEPARATOR && "group" in item;

const CHIP_BASE = "inline-flex h-7 items-center gap-1.5 whitespace-nowrap border px-2.5 text-[13px] hover:bg-ink/8 disabled:opacity-50";
/* The chip's and the search box's looks that differ by shape (see SHAPES). */
const TINTED = {
  chipAt: (open: boolean, ask: boolean) => `text-ink ${open ? "border-transparent bg-here" : `bg-ink/5 ${ask ? "border-line-strong" : "border-transparent"}`}`,
  search: "border-line focus-within:border-ink",
};
/* The corners, the chip's focus, its look at rest and open, the footer leading and a row's states: the app's own,
   "soft" (New session's composer: 6px chips and rows, a 10px menu; the picked row keeps its tint, and keyboard
   focus is a branch ring on any row), or "outline" (message search's filters: a quiet outlined chip and no tint
   anywhere; lines and the text's own weight carry what is open, focused or picked). */
const SHAPES = {
  app: {
    chip: "rounded-[var(--r)]", focus: "focus-visible:outline-2 focus-visible:outline-ink", menu: "rounded-[var(--r)]", scroll: "", row: "rounded-[var(--r)]", footer: "",
    chipAt: TINTED.chipAt, search: TINTED.search,
    item: (checked?: boolean) => `text-ink hover:bg-ink/6 focus-visible:bg-ink/6 ${checked ? "bg-here" : ""}`,
  },
  soft: {
    chip: "rounded-[6px]", focus: "focus-visible:outline-2 focus-visible:outline-ink", menu: "rounded-[10px]", scroll: "", row: "rounded-[6px]", footer: "leading-[17px]",
    chipAt: TINTED.chipAt, search: TINTED.search,
    item: (checked?: boolean) =>
      `text-ink focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ink ${checked ? "bg-here" : "hover:bg-ink/6 focus-visible:bg-ink/6"}`,
  },
  outline: {
    chip: "rounded-[var(--r-ctl)]", focus: "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-line-strong", menu: "rounded-[var(--r-ctl)]", scroll: "max-h-[min(44vh,320px)] max-w-[calc(100vw-2rem)] overflow-y-auto", row: "rounded-[var(--r)]", footer: "leading-[17px]",
    chipAt: (open: boolean) => `border-line-strong bg-transparent ${open ? "text-ink" : "text-ink-2 hover:text-ink"}`,
    search: "border-line bg-[var(--search-field,var(--field))] focus-within:border-line-strong",
    item: (checked?: boolean) =>
      `hover:bg-ink/6 focus-visible:bg-ink/6 ${checked ? "font-medium text-ink" : "text-ink-2 hover:text-ink focus-visible:text-ink"}`,
  },
};
export const CHIP = `${CHIP_BASE} text-ink ${SHAPES.app.chip} ${SHAPES.app.focus}`;

/* The space an outline menu keeps from its chip and from the clipping pane's edges. */
const OUTLINE_GAP = 8;

/* The conversation section a menu must stay inside horizontally (ChannelView's <section>), else the window. */
function sectionBounds(el: HTMLElement): { left: number; right: number } {
  for (let p = el.parentElement; p; p = p.parentElement) {
    if (p.tagName === "SECTION") return p.getBoundingClientRect();
  }
  return { left: 0, right: window.innerWidth };
}

/* The nearest ancestor that clips or scrolls its overflow (the pane a menu must stay inside), else the window. */
function clipBounds(el: HTMLElement): { top: number; bottom: number; left: number; right: number } {
  for (let p = el.parentElement; p; p = p.parentElement) {
    const s = getComputedStyle(p);
    if (/hidden|auto|scroll|clip/.test(`${s.overflow} ${s.overflowX} ${s.overflowY}`)) return p.getBoundingClientRect();
  }
  return { top: 0, left: 0, right: window.innerWidth, bottom: window.innerHeight };
}

/* A choice whose label is text is kept when it holds the query, ignoring case;
   actions, rules and choices with no text label always stay. */
function matches(item: Entry, query: string) {
  if (!query || item === SEPARATOR || isGroup(item) || item.checked === undefined || typeof item.label !== "string") return true;
  return item.label.toLowerCase().includes(query.toLowerCase());
}

export function ChipMenu({ label, value, chip, heading, items, footer, width = 320, disabled = false, tone, searchable = false, soft = false, outline = false }: {
  /* The menu's accessible name; the chip's is "<label>: <value>". */
  label: string;
  value: string;
  /* What the chip shows: the pick, with its icon. */
  chip: ReactNode;
  /* A small heading over the items. */
  heading?: string;
  items: Entry[];
  footer?: ReactNode;
  width?: number;
  disabled?: boolean;
  /* "ask": nothing picked yet, the chip asks for a pick. */
  tone?: "ask";
  /* A search box at the menu's top that filters the choices as you type. */
  searchable?: boolean;
  /* New session's softer corners (see SHAPES). */
  soft?: boolean;
  /* Message search's untinted, outlined chips (see SHAPES). */
  outline?: boolean;
}) {
  const shape = SHAPES[outline ? "outline" : soft ? "soft" : "app"];
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const box = useRef<HTMLSpanElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const id = useId();
  // An outline menu stays inside its room: horizontally the conversation section (and any clipping pane it sits
  // in), vertically the clipping pane. Its width is capped to that room and its left edge is clamped into it;
  // it opens upward when there is more room above the chip, and its height is capped to the room it opens into.
  // Measured before paint, again from its natural size when the section changes size; reset on close.
  const [place, setPlace] = useState<{ left: number; up: boolean; w: number; maxW: number; maxH: number }>();
  const [resized, setResized] = useState(0);
  useLayoutEffect(() => {
    const m = menu.current;
    const b = button.current;
    if (!open || !outline || !m || !b) { setPlace(undefined); return; }
    const clip = clipBounds(b);
    const section = sectionBounds(b);
    const left = Math.max(clip.left, section.left);
    const right = Math.min(clip.right, section.right);
    if (right <= left || clip.bottom <= clip.top) return;              // not laid out (no geometry to place by)
    const c = b.getBoundingClientRect();
    const h = m.getBoundingClientRect().height;
    const below = clip.bottom - c.bottom - OUTLINE_GAP;
    const above = c.top - clip.top - OUTLINE_GAP;
    const up = h > below && above > below;
    const maxW = right - left - 2 * OUTLINE_GAP;
    const w = Math.min(width, maxW);
    const at = Math.min(Math.max(c.left, left + OUTLINE_GAP), right - OUTLINE_GAP - w);
    setPlace({ left: at - c.left, up, w, maxW, maxH: up ? above : below });
  }, [open, outline, width, resized]);
  useEffect(() => {
    const section = button.current?.closest("section");
    if (!open || !outline || !section || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => { setPlace(undefined); setResized((n) => n + 1); });
    observer.observe(section);
    return () => observer.disconnect();
  }, [open, outline]);

  useEffect(() => {
    if (!open) {
      setQuery("");
      return;
    }
    const outside = (e: MouseEvent) => {
      if (!box.current?.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", outside);
    if (search.current) {
      search.current.focus();
    } else {
      // The picked item, else the first, takes focus: the arrow keys start there.
      const entries = [...(menu.current?.querySelectorAll<HTMLElement>("[role^=menuitem]") ?? [])];
      (entries.find((el) => el.getAttribute("aria-checked") === "true") ?? entries[0])?.focus();
    }
    return () => document.removeEventListener("mousedown", outside);
  }, [open]);

  const close = () => {
    setOpen(false);
    button.current?.focus();
  };
  const keys = (e: KeyboardEvent) => {
    const entries = [...(menu.current?.querySelectorAll<HTMLElement>("[role^=menuitem]") ?? [])];
    const at = entries.indexOf(document.activeElement as HTMLElement);
    const inSearch = search.current !== null && document.activeElement === search.current;
    if (inSearch && e.key === "Enter") {
      // Enter in the search box picks the first choice still listed.
      e.preventDefault();
      entries.find((el) => el.getAttribute("role") === "menuitemradio")?.click();
    } else if (search.current && !inSearch && e.key.length === 1 && e.key !== " " && !e.metaKey && !e.ctrlKey && !e.altKey) {
      // Typing on a row goes on in the search box.
      search.current.focus();
    } else if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      close();
    } else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      const step = e.key === "ArrowDown" ? 1 : -1;
      const next = at < 0 ? (step > 0 ? 0 : entries.length - 1) : (at + step + entries.length) % entries.length;
      entries[next]?.focus();
    } else if ((e.key === "Enter" || e.key === " ") && at >= 0) {
      e.preventDefault();
      entries[at].click();
    } else if (e.key === "Tab") {
      setOpen(false);
    }
  };

  return (
    <span ref={box} className={`relative inline-flex ${outline ? "max-w-full" : ""}`}>
      <button
        ref={button}
        type="button"
        className={`${CHIP_BASE} ${outline ? "min-w-0 max-w-full" : ""} ${shape.chip} ${shape.focus} ${shape.chipAt(open, tone === "ask")}`}
        aria-label={`${label}: ${value}`}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? id : undefined}
        disabled={disabled}
        onClick={() => setOpen((o) => !o)}
        onKeyDown={(e) => {
          if (e.key === "ArrowDown" && !open) {
            e.preventDefault();
            setOpen(true);
          }
        }}
      >
        {chip}
        {outline ? <ChevronDownIcon size={12} className="-mr-0.5 shrink-0 text-ink-3" /> : (
          <span className="text-[10px] text-ink-3" aria-hidden>
            ▾
          </span>
        )}
      </button>
      {open && (
        <div
          ref={menu}
          id={id}
          role="menu"
          aria-label={label}
          className={`absolute left-0 ${place?.up ? "bottom-[calc(100%+8px)]" : "top-[calc(100%+8px)]"} z-20 flex flex-col ${shape.menu} ${shape.scroll} border border-line-strong bg-surface-2 p-1.5 shadow-xl`}
          style={place ? { width: place.w, maxWidth: place.maxW, maxHeight: place.maxH, left: place.left } : { width }}
          onKeyDown={keys}
        >
          {searchable && (
            <label className={`mb-1 flex items-center gap-2 ${shape.row} border px-2.5 py-[5px] text-ink-3 ${shape.search}`}>
              <SearchIcon />
              <input
                ref={search}
                type="search"
                aria-label={`Search ${label}`}
                className="min-w-0 flex-1 bg-transparent text-[13px] text-ink outline-none placeholder:text-ink-3"
                placeholder="Search…"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
            </label>
          )}
          {heading && <div className="px-2.5 pb-1 pt-1.5 text-[11px] font-semibold uppercase tracking-[0.08em] text-ink-3">{heading}</div>}
          {items.filter((item) => matches(item, query)).map((item, i) =>
            item === SEPARATOR ? (
              <div key={`sep-${i}`} role="separator" className="mx-1 my-1.5 h-px bg-line" />
            ) : isGroup(item) ? (
              <div key={`group-${item.group}`} className="px-2.5 pb-0.5 pt-2 text-[11.5px] font-medium text-ink-2">
                {item.group}
              </div>
            ) : (
              <button
                key={item.key}
                type="button"
                role={item.checked === undefined ? "menuitem" : "menuitemradio"}
                aria-checked={item.checked}
                className={`flex w-full items-center gap-2.5 whitespace-nowrap ${shape.row} px-2.5 py-[7px] text-left text-[13px] outline-none ${shape.item(item.checked)}`}
                onClick={() => {
                  close();
                  item.onSelect();
                }}
              >
                <span className="flex w-4 shrink-0 justify-center" aria-hidden>
                  {item.checked ? <CheckIcon /> : item.icon}
                </span>
                <span className={outline && !item.detail ? "min-w-0 truncate" : "max-w-[70%] shrink-0 truncate"}>{item.label}</span>
                {item.detail && <span className="ml-auto min-w-0 truncate pl-4 text-[11.5px] text-ink-3">{item.detail}</span>}
              </button>
            ),
          )}
          {footer && <div className={`px-2.5 pb-1 pt-1.5 text-[11.5px] ${shape.footer} text-ink-3`}>{footer}</div>}
        </div>
      )}
    </span>
  );
}
