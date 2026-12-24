import { useId, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { flushSync } from "react-dom";
import { CheckIcon, ChevronDownIcon, PlusIcon } from "../../components/icons";
import { PlatformMark } from "../parts";
import { type Platform } from "../types";
import { useDismiss } from "../useDismiss";
import { rulesOf, type RulesTable } from "./rules";

/* The one row of networks beside the byline: only where this post goes, as marks with a status dot, the one on screen
   named. Pressing that one opens its menu (on or off this post, and the preview's shape); + holds the rest. */

/* A network: whether this post goes there, whether it is the person's (an account, or named by the post) or only being
   looked at, whether this post can be sent there, and what is wrong with the post there. */
export interface NetworkTab { platform: Platform; on: boolean; connected: boolean; sendable: boolean; problems: string[] }

export type Width = "desktop" | "phone";

export interface NetworkSwitcherProps {
  tabs: NetworkTab[];
  active: Platform;
  table: RulesTable;
  onPick(p: Platform): void;
  /* Puts a network on the post or takes it off. */
  onSet(p: Platform, on: boolean): void;
  /* The post cannot be changed. */
  readOnly?: boolean;
  /* Said in place of the switch where this post cannot be sent to the network on screen. */
  unavailable?: string;
  formats: { id: string; label: string }[];
  format: string;
  onFormat(id: string): void;
  width?: Width;
  onWidth(width: Width): void;
  /* The networks nobody has connected: each a way to Accounts, and each able to be previewed first. */
  unconnected: Platform[];
  onPreview(p: Platform): void;
  onAccounts?(): void;
  email?: { selected: boolean; added: boolean; pick(): void; options?: { id: string; label: string; add(): void }[]; connect?: () => void };
}

const PILL = "inline-flex h-[var(--m-h-sm)] items-center whitespace-nowrap rounded-[var(--m-r-sm)] text-[13px] focus-visible:outline-2 focus-visible:outline-branch";

const Mark = ({ platform, size = 14 }: { platform: Platform | "email"; size?: number }) => <span aria-hidden className="inline-flex"><PlatformMark platform={platform} size={size} /></span>;

/* Green: goes out and fits. Red: will not fit. An empty ring: not on this post. */
const Dot = ({ tab }: { tab: NetworkTab }) => (
  <span aria-hidden data-dot={tab.on ? tab.problems.length ? "over" : "ok" : undefined} className={`size-1.5 shrink-0 rounded-full ${!tab.on ? "opacity-60 ring-1 ring-inset ring-current" : tab.problems.length ? "bg-fail" : "bg-pass"}`} />
);

const said = (tab: NetworkTab) => (!tab.on ? tab.connected ? "not on this post" : "not connected" : tab.problems.length ? "needs a look" : "fits");

/* A button and the menu it opens under the row's right end. */
function Popover({ trigger, label, children, disabled }: {
  trigger(open: boolean, toggle: () => void, id: string): ReactNode; label: string; children(close: () => void): ReactNode;
  /* No menu for now; the button stays the same element, so it keeps the focus. */
  disabled?: boolean;
}) {
  const [wanted, setOpen] = useState(false);
  const open = wanted && !disabled;
  if (disabled && wanted) setOpen(false);
  const id = useId();
  const root = useRef<HTMLSpanElement>(null);
  useDismiss(open, () => setOpen(false), root);
  return (
    <span ref={root} onBlur={(e) => { if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setOpen(false); }} className="inline-flex">
      {trigger(open, () => setOpen(!open), id)}
      {open && (
        /* pressing inside keeps focus where it is, so the blur above never closes the menu under the pointer */
        <div id={id} role="menu" aria-label={label} onMouseDown={(e) => e.preventDefault()} className="absolute right-0 top-full z-20 mt-2 w-64 rounded-[var(--m-r-md)] bg-[var(--card)] p-1.5 text-left shadow-[var(--m-shadow-float)]">
          {children(() => setOpen(false))}
        </div>
      )}
    </span>
  );
}

const ROW = "flex w-full items-center rounded-[var(--m-r-sm)] px-3 text-ink hover:bg-surface-2";

/* The shape and width of the preview. */
function Choices({ formats, format, onFormat, width, onWidth }: Pick<NetworkSwitcherProps, "formats" | "format" | "onFormat" | "width" | "onWidth">) {
  const group = (label: string, options: { id: string; label: string }[], value: string, pick: (id: string) => void) => (
    <div role="group" aria-label={label}>
      <p aria-hidden className="px-3 pb-1 pt-2 text-xs text-ink-3">{label}</p>
      {options.map((o) => (
        <button key={o.id} type="button" role="menuitemradio" aria-checked={o.id === value} onClick={() => pick(o.id)} className={`${ROW} justify-between py-1.5 text-[13.5px]`}>
          {o.label}
          {o.id === value && <CheckIcon size={14} />}
        </button>
      ))}
    </div>
  );
  return (
    <>
      {formats.length > 1 && group("Preview as", formats, format, onFormat)}
      {width && group("Width", [{ id: "desktop", label: "Desktop" }, { id: "phone", label: "Phone" }], width, (id) => onWidth(id as Width))}
    </>
  );
}

export function NetworkSwitcher(props: NetworkSwitcherProps) {
  const { tabs, active, table, onPick, onSet, readOnly, unavailable, unconnected, onPreview, onAccounts, email } = props;
  const list = useRef<HTMLDivElement>(null);
  const row = useRef<HTMLDivElement>(null);
  // where the post goes, and one that cannot be sent to while it is being previewed
  const shown = tabs.filter((t) => t.on || (t.platform === active && (!t.sendable || readOnly)));
  const connect = onAccounts ? unconnected : [];
  // a network with no account is offered to connect, unless the post already names it
  const rest = tabs.filter((t) => !shown.includes(t) && (t.sendable || (t.connected && !connect.includes(t.platform))));
  // one the post names but nobody has connected stays offered: this is its way to Accounts
  const others = connect.filter((p) => !rest.some((t) => t.platform === p));
  const focusTab = (p: Platform | "email") => list.current?.querySelector<HTMLElement>(`[data-platform="${p}"]`)?.focus();
  // arrow keys along the tabs: the selection and the keyboard focus move together
  const arrow = (e: KeyboardEvent, at: number) => {
    const by = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
    if (!by) return;
    e.preventDefault();
    const keys = [...shown.map((t) => t.platform), ...(email?.added ? ["email" as const] : [])];
    const next = keys[(at + by + keys.length) % keys.length];
    focusTab(next);
    if (next === "email") email?.pick();
    else onPick(next);
  };
  // taking a network off the post shows, and focuses, the next one it still goes to; with none left, +
  const set = (p: Platform, on: boolean) => {
    const next = shown.find((t) => t.platform !== p && t.on)?.platform;
    if (on) return onSet(p, on);
    if (next) { onSet(p, on); focusTab(next); onPick(next); return; }
    // + may only exist once this network is off
    flushSync(() => onSet(p, on));
    row.current?.querySelector<HTMLElement>("[data-add]")?.focus();
  };
  const item = (p: Platform, pick: () => void, data?: Platform) => (
    <button key={p} type="button" role="menuitem" data-connect={data} onClick={pick} className={`${ROW} min-w-0 gap-3 py-2 text-left text-[14px]`}>
      <Mark platform={p} size={16} />
      {rulesOf(table, p).name}
    </button>
  );
  return (
    <div ref={row} data-network-row className="inline-flex items-center gap-0.5 rounded-[var(--m-r-md)] bg-[var(--tabs)] p-1">
      <div ref={list} role="tablist" aria-label="Networks" className="inline-flex items-center gap-0.5">
        {shown.map((t, i) => {
          const selected = t.platform === active && !email?.selected;
          const name = rulesOf(table, t.platform).name;
          return (
            <Popover
              key={t.platform}
              label={`${name} options`}
              disabled={!selected}
              trigger={(open, toggle, id) => (
                <button
                  role="tab"
                  type="button"
                  aria-selected={selected}
                  aria-haspopup={selected ? "menu" : undefined}
                  aria-expanded={selected ? open : undefined}
                  aria-controls={selected ? id : undefined}
                  aria-label={`${name}, ${said(t)}`}
                  title={`${name}, ${said(t)}`}
                  data-platform={t.platform}
                  data-state={t.on ? "on" : t.connected ? "off" : "preview"}
                  // with nothing selected in the strip, its first tab is still reachable by keyboard
                  tabIndex={selected || (!email?.selected && i === 0 && !shown.some((s) => s.platform === active)) ? 0 : -1}
                  onClick={() => (selected ? toggle() : onPick(t.platform))}
                  onKeyDown={(e) => arrow(e, i)}
                  className={`${PILL} gap-1.5 px-2 ${selected ? "bg-[var(--m-selected)] font-medium text-ink shadow-[var(--m-shadow-thumb)]" : "text-ink-2 hover:text-ink"}`}
                >
                  <Mark platform={t.platform} />
                  {selected && name}
                  <Dot tab={t} />
                  {selected && <ChevronDownIcon size={14} className="text-ink-3" />}
                </button>
              )}
            >
              {() => (
                <>
                  {unavailable ? <p data-unavailable className="px-3 py-2 text-[13px] text-ink-3">{unavailable}</p> : (
                    <button type="button" role="switch" aria-checked={t.on} disabled={readOnly} onClick={() => set(t.platform, !t.on)} className={`${ROW} justify-between gap-3 py-2 text-[14px] disabled:opacity-40`}>
                      Post to {name}
                      <span aria-hidden className={`flex h-[18px] w-8 shrink-0 items-center rounded-full p-0.5 ${t.on ? "justify-end bg-pass" : "justify-start bg-line-strong"}`}>
                        <span className="size-3.5 rounded-full bg-white" />
                      </span>
                    </button>
                  )}
                  {(props.formats.length > 1 || props.width) && <div className="border-t border-line"><Choices {...props} /></div>}
                </>
              )}
            </Popover>
          );
        })}
        {email?.added && (
          <button type="button" role="tab" data-platform="email" aria-selected={email.selected}
            tabIndex={email.selected || shown.length === 0 ? 0 : -1} onClick={email.pick} onKeyDown={(e) => arrow(e, shown.length)}
            aria-label="Email newsletter"
            className={`${PILL} gap-1.5 px-2 ${email.selected ? "bg-[var(--m-selected)] font-medium text-ink shadow-[var(--m-shadow-thumb)]" : "text-ink-2 hover:text-ink"}`}>
            <Mark platform="email" />
            {email.selected && "Email"}
          </button>
        )}
      </div>
      {shown.length === 0 && !email?.added && <span className="px-2 text-[13px] text-ink-3">No network yet</span>}
      {(rest.length > 0 || others.length > 0 || !!email?.options?.length || email?.connect) && (
        <Popover
          label="Add network"
          trigger={(open, toggle, id) => (
            <button type="button" data-add title="Add network" aria-label="Add network" aria-haspopup="menu" aria-expanded={open} aria-controls={id} onClick={toggle} className={`${PILL} w-8 justify-center text-ink-2 hover:text-ink`}>
              <PlusIcon size={14} />
            </button>
          )}
        >
          {(close) => (
            <>
              {rest.length > 0 && <p className="px-3 pb-1 pt-2 text-xs text-ink-3">Add to this post</p>}
              {rest.map((t) => item(t.platform, () => { close(); if (t.sendable && !readOnly) onSet(t.platform, true); else onPick(t.platform); }))}
              {email?.options?.map(({ id, label, add }) => (
                <button key={id} type="button" role="menuitem" onClick={() => { close(); add(); }}
                  className={`${ROW} gap-3 py-2 text-[14px]`}>
                  <Mark platform="email" size={16} />
                  {label}
                </button>
              ))}
              {email?.connect && (
                <button type="button" role="menuitem" onClick={() => { close(); email.connect?.(); }}
                  className={`${ROW} gap-3 py-2 text-[14px]`}>
                  <Mark platform="email" size={16} />
                  Connect an email tool
                </button>
              )}
              {others.length > 0 && (
                <div className={rest.length > 0 ? "mt-1 border-t border-line pt-1" : ""}>
                  {others.map((p) => (
                    <div key={p} role="none" className="flex items-center gap-1">
                      {item(p, () => { close(); onAccounts!(); }, p)}
                      <button type="button" role="menuitem" aria-label={`Preview ${rulesOf(table, p).name}`} onClick={() => { close(); onPreview(p); }} className="rounded-lg px-2.5 py-2 text-xs text-ink-3 hover:bg-surface-2 hover:text-ink">
                        Preview
                      </button>
                    </div>
                  ))}
                  <p className="border-t border-line px-3 pb-1 pt-2 text-xs text-ink-3">Pick a name to connect it in Accounts.</p>
                </div>
              )}
            </>
          )}
        </Popover>
      )}
    </div>
  );
}
