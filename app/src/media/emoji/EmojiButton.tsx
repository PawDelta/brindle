import { useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { Icon, SearchGlyph } from "../icons";
import { GROUPS, loadEmoji, searchEmoji, type EmojiEntry } from "./data";
import { insertAt } from "./count";
import { typeInto } from "../typeInto";
import { useDismiss } from "../useDismiss";

/* An emoji button for a text field: it opens a small picker, and the emoji lands where the caret was. The field
   keeps its own state; the button hands back the whole new text through `onChange`, as typing would. */

const SmileIcon = ({ size = 16 }: { size?: number }) => (
  <Icon size={size}>
    <circle cx="12" cy="12" r="8.5" />
    <path d="M8.5 14c.9 1.4 2.1 2 3.5 2s2.6-.6 3.5-2M9 9.5h.01M15 9.5h.01" />
  </Icon>
);

type Field = HTMLTextAreaElement | HTMLInputElement;

const POPOVER_WIDTH = 324;
const POPOVER_HEIGHT = 380;

export function EmojiButton({ field, value, onChange, disabled, label = "Add an emoji", className }: {
  /* The text field the emoji goes into. */
  field: RefObject<Field | null>;
  value: string;
  onChange(text: string): void;
  disabled?: boolean;
  label?: string;
  className?: string;
}) {
  const [open, setOpen] = useState(false);
  const [all, setAll] = useState<EmojiEntry[]>([]);
  const [query, setQuery] = useState("");
  const [group, setGroup] = useState(GROUPS[0].id);
  const [place, setPlace] = useState({ above: false, alignEnd: true });
  const root = useRef<HTMLSpanElement>(null);
  /* Where the emoji goes, taken when the picker opens (the field loses its caret to the search box). */
  const selection = useRef<[number, number]>([0, 0]);
  const caret = useRef<number | null>(null);

  useEffect(() => {
    if (!open) return;
    let current = true;
    void loadEmoji().then((list) => { if (current) setAll(list); });
    return () => { current = false; };
  }, [open]);

  useDismiss(open, () => setOpen(false), root);

  // once the new text is in the field, put the caret after the emoji
  useLayoutEffect(() => {
    const el = field.current;
    if (caret.current === null || !el) return;
    el.focus();
    el.setSelectionRange(caret.current, caret.current);
    caret.current = null;
  }, [value, field]);

  const toggle = () => {
    if (!open) {
      const el = field.current;
      selection.current = [el?.selectionStart ?? value.length, el?.selectionEnd ?? value.length];
      setQuery("");
      // the popover opens on the side with room: above a button near the bottom edge, from the left near the left edge
      const at = root.current?.getBoundingClientRect();
      if (at) setPlace({ above: window.innerHeight - at.bottom < POPOVER_HEIGHT && at.top > POPOVER_HEIGHT, alignEnd: at.right >= POPOVER_WIDTH + 16 });
    }
    setOpen(!open);
  };
  const pick = (emoji: string) => {
    const [start, end] = selection.current;
    const next = insertAt(value, emoji, start, end);
    selection.current = [next.caret, next.caret];
    setOpen(false);
    // typed by the browser where it can be, so ⌘Z takes it out again
    if (typeInto(field.current, emoji, start, end)) return;
    caret.current = next.caret;
    onChange(next.text);
  };

  const searching = query.trim() !== "";
  const shown = searching ? searchEmoji(all, query).slice(0, 120) : all.filter((e) => e.group === group);

  return (
    <span ref={root} className="relative inline-flex">
      <button
        type="button"
        aria-label={label}
        aria-expanded={open}
        aria-haspopup="dialog"
        disabled={disabled}
        // the field keeps its focus and caret while the button is pressed
        onMouseDown={(e) => e.preventDefault()}
        onClick={toggle}
        className={className ?? "grid size-8 place-items-center rounded-[var(--m-r-sm)] text-ink-3 transition-colors hover:bg-surface-2 hover:text-ink focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-line-strong disabled:opacity-40"}
      >
        <SmileIcon size={20} />
      </button>
      {open && (
        <div
          role="dialog"
          aria-label="Pick an emoji"
          style={{ width: POPOVER_WIDTH }}
          className={`absolute z-30 rounded-[var(--m-r-md)] bg-popover p-3 shadow-[var(--m-shadow-float)] ${place.above ? "bottom-full mb-2" : "top-full mt-2"} ${place.alignEnd ? "right-0" : "left-0"}`}
        >
          <div className="relative">
            <SearchGlyph size={14} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-ink-3" />
            <input
              aria-label="Search emoji"
              autoFocus
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              // the picker sits inside forms (a phrase being added): Enter here must not submit them
              onKeyDown={(e) => { if (e.key === "Enter") e.preventDefault(); }}
              placeholder="Search"
              className="h-9 w-full rounded-[var(--m-r-sm)] bg-surface-2 pl-8 pr-3 text-[14px] text-ink placeholder:text-ink-3 focus:outline-none"
            />
          </div>
          {!searching && (
            <div role="tablist" aria-label="Emoji groups" className="mt-2 flex items-center justify-between">
              {GROUPS.map((g) => (
                <button
                  key={g.id}
                  type="button"
                  role="tab"
                  aria-label={g.name}
                  aria-selected={group === g.id}
                  onClick={() => setGroup(g.id)}
                  className={`grid size-8 place-items-center rounded-[var(--m-r-sm)] text-[15px] leading-none transition-opacity focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-line-strong ${group === g.id ? "bg-surface-2" : "opacity-45 grayscale hover:opacity-90"}`}
                >
                  {g.icon}
                </button>
              ))}
            </div>
          )}
          <p className="mb-1 mt-3 px-1 text-[12px] font-medium text-ink-3">{searching ? "Results" : GROUPS.find((g) => g.id === group)?.name}</p>
          <div className="grid max-h-[236px] grid-cols-8 gap-0.5 overflow-y-auto">
            {shown.map((e) => (
              <button
                key={e.emoji}
                type="button"
                aria-label={e.label}
                title={e.label}
                onClick={() => pick(e.emoji)}
                className="grid aspect-square place-items-center rounded-[var(--m-r-sm)] text-[21px] leading-none transition-colors hover:bg-surface-2 focus-visible:bg-surface-2 focus-visible:outline-none"
              >
                {e.emoji}
              </button>
            ))}
            {all.length > 0 && shown.length === 0 && <p className="col-span-8 px-1 py-3 text-[13px] text-ink-3">No emoji found.</p>}
          </div>
        </div>
      )}
    </span>
  );
}
