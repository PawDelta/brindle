import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import { createPortal } from "react-dom";
import { GROUPS, loadEmoji, searchEmoji } from "../media/emoji/data";
import type { EmojiEntry } from "../media/emoji/data";
import { Emoji } from "./Emoji";
import { emojiKey } from "./art";

const RECENTS = "brindle.emoji.recents";
const TONE = "brindle.emoji.tone";
const tones = ["🏻", "🏼", "🏽", "🏾", "🏿"];
const rowHeight = 34;
const recentLimit = 24;
type Variants = Record<string, Record<string, string>>;

function readPreference(key: string): unknown {
  try { return JSON.parse(localStorage.getItem(key) ?? "null"); }
  catch { return null; }
}

function savePreference(key: string, value: unknown) {
  try { localStorage.setItem(key, JSON.stringify(value)); }
  catch { /* The picker remains usable when storage is unavailable. */ }
}

interface EmojiPickerProps {
  anchor: HTMLElement;
  /** Pass the thread panel to constrain the popover to that panel as well as the window. */
  boundary?: HTMLElement;
  onPick: (emoji: string) => void;
  onDismiss: () => void;
}

export function EmojiPicker({ anchor, boundary, onPick, onDismiss }: EmojiPickerProps) {
  const listId = useId();
  const popup = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const grid = useRef<HTMLDivElement>(null);
  const [entries, setEntries] = useState<EmojiEntry[]>([]);
  const [variants, setVariants] = useState<Variants>();
  const [failed, setFailed] = useState(false);
  const [query, setQuery] = useState("");
  const [group, setGroup] = useState(GROUPS[0].id);
  const [recents, setRecents] = useState<string[]>(() => {
    const saved = readPreference(RECENTS);
    return Array.isArray(saved) ? saved.filter((item): item is string => typeof item === "string").slice(0, recentLimit) : [];
  });
  const [tone, setTone] = useState(() => {
    const saved = readPreference(TONE);
    return typeof saved === "string" && tones.includes(saved) ? saved : "";
  });
  const [active, setActive] = useState(0);
  const [hovered, setHovered] = useState<number>();
  const [firstRow, setFirstRow] = useState(0);
  const [{ columns, visibleRows }, setGridSize] = useState({ columns: 8, visibleRows: 6 });
  const [placement, setPlacement] = useState({ left: 0, top: 0, width: 288, height: 0 });

  useEffect(() => {
    let current = true;
    void Promise.all([loadEmoji(), import("./art/variants.json")]).then(([all, { default: skins }]) => {
      if (current) {
        setEntries(all);
        setVariants(skins);
      }
    }, () => { if (current) setFailed(true); });
    return () => { current = false; };
  }, []);

  useLayoutEffect(() => {
    const place = () => {
      const within = boundary?.getBoundingClientRect();
      const rect = anchor.getBoundingClientRect();
      const left = Math.max(0, within?.left ?? 0) + 6;
      const right = Math.min(window.innerWidth, within?.right ?? window.innerWidth) - 6;
      const top = Math.max(0, within?.top ?? 0) + 6;
      const bottom = Math.min(window.innerHeight, within?.bottom ?? window.innerHeight) - 6;
      const below = Math.max(0, bottom - Math.max(top, rect.bottom + 6));
      const above = Math.max(0, Math.min(bottom, rect.top - 6) - top);
      const openAbove = below < 336 && above > below;
      const height = Math.min(336, openAbove ? above : below);
      const width = Math.max(0, Math.min(288, right - left));
      const next = {
        left: Math.max(left, Math.min(rect.left, right - width)),
        top: openAbove ? Math.min(bottom, rect.top - 6) - height : Math.max(top, rect.bottom + 6),
        width,
        height,
      };
      setPlacement((previous) => previous.left === next.left && previous.top === next.top &&
        previous.width === next.width && previous.height === next.height ? previous : next);
    };
    const updateOnScroll = (event: Event) => {
      if (!(event.target instanceof Node) || !popup.current?.contains(event.target)) place();
    };
    place();
    const observer = typeof ResizeObserver === "undefined" ? undefined : new ResizeObserver(place);
    observer?.observe(anchor);
    if (boundary) observer?.observe(boundary);
    window.addEventListener("resize", place);
    window.addEventListener("scroll", updateOnScroll, true);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", updateOnScroll, true);
    };
  }, [anchor, boundary]);

  useLayoutEffect(() => {
    const element = grid.current;
    if (!element || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      setGridSize({
        columns: Math.max(1, Math.floor(element.clientWidth / rowHeight)),
        visibleRows: Math.max(1, Math.ceil(element.clientHeight / rowHeight)),
      });
      setFirstRow(Math.floor(element.scrollTop / rowHeight));
    });
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  useEffect(() => { input.current?.focus(); }, []);
  useEffect(() => {
    const outside = (event: PointerEvent) => {
      if (event.target instanceof Node && !popup.current?.contains(event.target) &&
        !anchor.contains(event.target)) onDismiss();
    };
    document.addEventListener("pointerdown", outside);
    return () => document.removeEventListener("pointerdown", outside);
  }, [anchor, onDismiss]);

  const recentEntries = useMemo(() => {
    const byEmoji = new Map<string, EmojiEntry>();
    for (const entry of entries) {
      byEmoji.set(emojiKey(entry.emoji), entry);
      for (const skin of Object.values(variants?.[emojiKey(entry.emoji)] ?? {})) {
        byEmoji.set(emojiKey(skin), entry);
      }
    }
    return recents.flatMap((emoji) => {
      const entry = byEmoji.get(emojiKey(emoji));
      return entry ? [{ ...entry, emoji }] : [];
    });
  }, [entries, recents, variants]);

  const searching = Boolean(query.trim());
  const options = useMemo(() => {
    if (searching) return searchEmoji(entries, query);
    return group === -1 ? recentEntries : entries.filter((entry) => entry.group === group);
  }, [entries, group, query, recentEntries, searching]);
  const display = (entry: EmojiEntry) =>
    (group !== -1 || searching ? variants?.[emojiKey(entry.emoji)]?.[tone] : undefined) ?? entry.emoji;
  const rows = Math.ceil(options.length / columns);
  const start = Math.max(0, firstRow - 2) * columns;
  const end = Math.min(options.length, (firstRow + visibleRows + 2) * columns);
  const optionId = (index: number) => `${listId}-${index}`;

  function resetGrid() {
    setActive(0);
    setHovered(undefined);
    setFirstRow(0);
    if (grid.current) grid.current.scrollTop = 0;
  }

  function pick(entry: EmojiEntry) {
    const emoji = display(entry);
    const next = [emoji, ...recents.filter((recent) => emojiKey(recent) !== emojiKey(emoji))].slice(0, recentLimit);
    setRecents(next);
    savePreference(RECENTS, next);
    onPick(emoji);
  }

  function navigate(event: KeyboardEvent<HTMLInputElement>) {
    if (event.nativeEvent.isComposing || !options.length) return;
    if (event.key === "Enter") {
      event.preventDefault();
      if (options[active]) pick(options[active]);
      return;
    }
    const offset = { ArrowDown: columns, ArrowUp: -columns, ArrowRight: 1, ArrowLeft: -1 }[event.key];
    if (offset === undefined) return;
    const { selectionStart, selectionEnd, value } = event.currentTarget;
    if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
      const edge = event.key === "ArrowLeft" ? 0 : value.length;
      if (selectionStart !== edge || selectionEnd !== edge || event.shiftKey ||
        event.metaKey || event.ctrlKey || event.altKey) return;
    }
    event.preventDefault();
    const next = Math.max(0, Math.min(options.length - 1, active + offset));
    setActive(next);
    setHovered(undefined);
    const element = grid.current;
    if (!element) return;
    const top = Math.floor(next / columns) * rowHeight;
    if (top < element.scrollTop) element.scrollTop = top;
    else if (top + rowHeight > element.scrollTop + element.clientHeight) {
      element.scrollTop = top + rowHeight - element.clientHeight;
    }
    setFirstRow(Math.floor(element.scrollTop / rowHeight));
  }

  return createPortal(
    <div
      ref={popup}
      role="dialog"
      aria-label="Emoji picker"
      className="brindle-emoji-picker"
      style={placement}
      onKeyDown={(event) => {
        if (event.key === "Escape") {
          event.stopPropagation();
          onDismiss();
          anchor.focus();
        }
      }}
    >
      <input
        ref={input}
        role="combobox"
        aria-label="Search emoji"
        aria-controls={listId}
        aria-expanded="true"
        aria-autocomplete="list"
        aria-activedescendant={active >= start && active < end ? optionId(active) : undefined}
        placeholder="Search emoji"
        value={query}
        onChange={(event) => { setQuery(event.target.value); resetGrid(); }}
        onKeyDown={navigate}
      />
      <div className="brindle-emoji-controls">
        <select
          aria-label="Emoji group"
          value={searching ? "" : group}
          onChange={(event) => { setGroup(Number(event.target.value)); setQuery(""); resetGrid(); input.current?.focus(); }}
        >
          {searching && <option value="" disabled>Search results</option>}
          <option value={-1}>Recent</option>
          {GROUPS.map(({ id, name }) => <option key={id} value={id}>{name}</option>)}
        </select>
        <select
          aria-label="Skin tone"
          value={tone}
          onChange={(event) => {
            setTone(event.target.value);
            savePreference(TONE, event.target.value);
          }}
        >
          <option value="">Tone</option>
          {tones.map((value, index) => <option key={value} value={value} aria-label={`Skin tone ${index + 1}`}>{value}</option>)}
        </select>
      </div>
      <div
        ref={grid}
        id={listId}
        role="listbox"
        aria-label="Emoji"
        className="brindle-emoji-grid"
        onMouseLeave={() => setHovered(undefined)}
        onScroll={(event) => setFirstRow(Math.floor(event.currentTarget.scrollTop / rowHeight))}
      >
        <div style={{ position: "relative", height: rows * rowHeight }}>
          {options.slice(start, end).map((entry, index) => {
            const position = start + index;
            return (
              <button
                key={entry.emoji}
                id={optionId(position)}
                type="button"
                role="option"
                tabIndex={-1}
                aria-label={entry.label}
                aria-selected={position === active}
                aria-posinset={position + 1}
                aria-setsize={options.length}
                onMouseDown={(event) => event.preventDefault()}
                onMouseEnter={() => setHovered(position)}
                onClick={() => pick(entry)}
                style={{
                  top: Math.floor(position / columns) * rowHeight,
                  left: `${position % columns / columns * 100}%`,
                  width: `${100 / columns}%`,
                  height: rowHeight,
                }}
              ><Emoji emoji={display(entry)} size={24} /></button>
            );
          })}
        </div>
      </div>
      <div className="brindle-emoji-caption">
        {options[hovered ?? active]?.label ?? (failed ? "Emoji could not be loaded" : !entries.length ? "Loading emoji…" :
          searching ? "No matching emoji" : "No recent emoji")}
      </div>
    </div>,
    document.body,
  );
}
