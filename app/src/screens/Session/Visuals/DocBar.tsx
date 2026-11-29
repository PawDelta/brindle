/* The design doc reader's toolbar (PlanReader.tsx): Back and the title with its one number ("rev 3",
   or "Version 2" while a version is frozen), then who else is in the doc, the Markdown switch, the
   mode, Share and the doc's own actions. Share opens over the doc instead of pushing it down. */

import { useCallback, useEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { button, quiet } from "../../../components/ui";
import { Menu } from "./PlanDesignDoc";
import type { Mode } from "./PlanReader";

export function MarkdownButton({ pressed, onToggle }: { pressed: boolean; onToggle(): void }) {
  return (
    <button type="button" aria-pressed={pressed} title="Show the plan as Markdown, or as the page" data-testid="doc-markdown-switch" onClick={onToggle}
      className={`${button} text-xs ${pressed ? "!border-transparent bg-branch-soft text-branch" : ""}`}>
      <svg viewBox="0 0 16 16" aria-hidden className="size-3.5 fill-none stroke-current stroke-[1.5]" strokeLinecap="round" strokeLinejoin="round"><path d="M5.5 4.5L2 8l3.5 3.5M10.5 4.5L14 8l-3.5 3.5" /></svg>
      Markdown
    </button>
  );
}

/* A toolbar button with its panel over the page under it. Escape or a click outside closes it. */
export function Popover({ label, open, onOpenChange, children, testid }: { label: string; open: boolean; onOpenChange(open: boolean): void; children: ReactNode; testid?: string }) {
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => {
      if (box.current && !box.current.contains(e.target as Node)) onOpenChange(false);
    };
    const esc = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.stopPropagation();
        onOpenChange(false);
      }
    };
    document.addEventListener("mousedown", away);
    window.addEventListener("keydown", esc, true);
    return () => {
      document.removeEventListener("mousedown", away);
      window.removeEventListener("keydown", esc, true);
    };
  }, [open, onOpenChange]);
  return (
    <div ref={box} className="relative">
      <button type="button" className={`${button} text-xs`} aria-expanded={open} onClick={() => onOpenChange(!open)}>{label}</button>
      {open && (
        <div role="dialog" aria-label={label} data-testid={testid} className="absolute right-0 top-[calc(100%+6px)] z-30 grid w-[440px] max-w-[80vw] gap-2 rounded-lg border border-line-strong bg-canvas-2 p-3.5 text-[12.5px] shadow-[0_16px_40px_-16px_rgba(0,0,0,.6)]">
          {children}
        </div>
      )}
    </div>
  );
}

type ReaderSection = { id: string; title: string };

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
  useEffect(() => {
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
    <div className="min-w-0 max-w-[46vw]">
      <Menu heading="h2" label={<><span className="min-w-0 truncate">{title}</span><span aria-hidden className="font-normal text-ink-2">▾</span></>} title="Go to a section"
        buttonClass={`${quiet} max-w-full !gap-1.5 !px-1.5 font-semibold !text-ink ${open ? "bg-surface-2" : ""}`}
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

export function ReaderBar({ lead, title, sections, onJump, scrollPane, version, badges, presence, markdown, queue, modes, share, actions }: {
  /* Back and any controls before the title. Existing callers can include their title here. */
  lead: ReactNode;
  title?: string;
  sections?: readonly ReaderSection[];
  onJump?(id: string): void;
  scrollPane?: RefObject<HTMLElement | null>;
  /* "rev 3" or "Version 2". */
  version?: ReactNode;
  badges?: ReactNode;
  presence?: ReactNode;
  queue?: ReactNode;
  markdown?: { pressed: boolean; onToggle(): void };
  modes?: { picker: ReactNode; current: Mode };
  share?: ReactNode;
  actions?: ReactNode;
}) {
  return (
    <header className="flex min-h-[45px] flex-wrap items-center gap-x-2 gap-y-1 border-b border-line px-s2 py-2">
      <div className="flex min-w-[min(230px,100%)] flex-1 items-center gap-2">
        {lead}
        {title !== undefined && (sections?.length && onJump
          ? <SectionMenu title={title} sections={sections} onJump={onJump} scrollPane={scrollPane} />
          : <h2 title={title} className="min-w-0 truncate text-[13px] font-semibold">{title}</h2>)}
        {version}
        {badges}
      </div>
      {(presence || markdown || queue || modes || share || actions) && (
        <div data-testid="plan-toolbar-trailing" className="ml-auto flex min-w-0 flex-wrap items-center justify-end gap-x-2 gap-y-1">
          {presence}
          {markdown && <MarkdownButton pressed={markdown.pressed} onToggle={markdown.onToggle} />}
          {queue}
          {modes?.picker}
          {share}
          {actions}
        </div>
      )}
    </header>
  );
}
