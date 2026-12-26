import { useEffect, useRef, useState } from "react";
import { CheckIcon } from "./icons";
import { ChevronsUpDownIcon } from "../media/icons";
import { useDismiss } from "../media/useDismiss";
import Logo from "./Logo";

/* brindle and its social product. The coding side is plain "brindle"; the other adds its name. Each one's colour is a thread of the braid; its tile is the braid in that colour. */
const PRODUCTS = [
  { id: "dev", name: "", about: "Builds software with agents", ink: "text-[var(--thread-out)]" },
  { id: "encore", name: "Encore", about: "Your social team, in one app", ink: "text-[var(--thread-top)]" },
] as const;
export type Product = (typeof PRODUCTS)[number]["id"];

/* The top of both sidebars while Encore is on: the brindle logo and the product's name, which open the menu that
   goes to the other one. */
export function ProductSwitch({ current, onSwitch, compact }: { current: Product; onSwitch(product: Product): void; /* the slim rail: the mark alone */ compact?: boolean }) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  useDismiss(open, () => setOpen(false), root);
  const items = () => [...root.current?.querySelectorAll<HTMLElement>("[role=menuitemradio]") ?? []];
  useEffect(() => { if (open) items().find((item) => item.getAttribute("aria-checked") === "true")?.focus(); }, [open]);
  const onArrow = (e: React.KeyboardEvent) => {
    const step = e.key === "ArrowDown" ? 1 : e.key === "ArrowUp" ? -1 : 0;
    if (!step) return;
    e.preventDefault();
    const all = items();
    all[(all.indexOf(document.activeElement as HTMLElement) + step + all.length) % all.length].focus();
  };
  const choose = (id: Product) => {
    setOpen(false);
    if (id !== current) onSwitch(id);
    else root.current?.querySelector("button")?.focus();
  };
  const here = PRODUCTS.find((p) => p.id === current)!;
  return (
    <div ref={root} className="relative">
      <button type="button" aria-haspopup="menu" aria-expanded={open} aria-label={`${["brindle", here.name].filter(Boolean).join(" ")}, switch product`} data-testid="product-switch"
        onClick={() => setOpen((o) => !o)} className={`flex items-center rounded-md py-1 text-ink hover:bg-surface-2 ${compact ? "gap-0.5 px-0.5 text-[15px]" : "-ml-1.5 gap-1 px-1.5 text-[17px]"}`}>
        <Logo mark={compact} />
        {!compact && here.name && <span className={`font-semibold leading-6 tracking-[-0.02em] ${here.ink}`}>{here.name}</span>}
        <ChevronsUpDownIcon size={compact ? 12 : 14} className={`shrink-0 text-ink-3 ${compact ? "" : "ml-1"}`} />
      </button>
      {open && (
        <div role="menu" aria-label="Switch product" onKeyDown={onArrow} className={`absolute top-full z-20 mt-1.5 w-[312px] rounded-[14px] border border-line-strong bg-[var(--popover)] p-1.5 shadow-[var(--popover-shadow)] ${compact ? "left-1" : "-left-1.5"}`}>
          {PRODUCTS.map((p) => (
            <button key={p.id} type="button" role="menuitemradio" aria-checked={p.id === current} data-testid={`product-${p.id}`}
              onClick={() => choose(p.id)}
              className="flex w-full items-center gap-3 rounded-[10px] px-2.5 py-2.5 text-left outline-none hover:bg-surface-2 focus-visible:bg-surface-2">
              <span aria-hidden className={`product-tile product-${p.id}`}><Logo mark className="text-[13.6px]" /></span>
              <span className="min-w-0 flex-1">
                <span className="block text-[14px] font-semibold leading-5 tracking-[-0.01em] text-ink">brindle{p.name && <span className={p.ink}> {p.name}</span>}</span>
                <span className="block truncate text-[12px] leading-[17px] text-ink-2">{p.about}</span>
              </span>
              {p.id === current && <CheckIcon size={14} className="mr-1 shrink-0 text-ink-2" />}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
