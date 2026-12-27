import { useId,useRef, useState, type ReactNode, type RefObject } from "react";
import { useTopEffect } from "../../lib/inFront";
import { useDismiss } from "../useDismiss";
import { CheckIcon, ChevronDownIcon, SlidersIcon } from "../../components/icons";
import { shortcut } from "../../lib/platform";
import { CalendarIcon, ImageIcon, MoreIcon, SparkleIcon, UndoIcon } from "../icons";
import { PlatformMark } from "../parts";
import { PLATFORM_NAMES, type Platform } from "../types";
import { ArrowRightIcon, CopyGlyph, HashIcon, ListIcon, TrashIcon, WarnIcon } from "./glyphs";
import { activeTargets, type AccountOption, type PostDoc, type Target } from "./doc";
import { rulesOf, type Attached, type RulesTable } from "./rules";
import { AtIcon, LinkGlyph } from "../icons";
import { formatTime } from "../timeFormat";
import { TimePicker } from "./TimePicker";

/* The editor's furniture around the post card. */

const FIELD = "rounded-lg border border-line-strong bg-transparent px-2.5 py-1.5 text-sm text-ink outline-none focus-visible:border-ink-3";
const GHOST = "inline-flex h-[var(--m-h-sm)] items-center gap-2 rounded-[var(--m-r-sm)] bg-surface-2 px-3 text-sm text-ink hover:bg-[var(--m-press)] focus-visible:outline-2 focus-visible:outline-branch";

/* "Drafted by Media from <where the words came from>", on one line beside the networks. */
export function Byline({ from, place, detail, story, checked }: { from: string; place?: string; detail?: string; story?: string; checked?: boolean }) {
  return (
    <span data-story={story} title={detail} className="flex min-w-0 items-center gap-2.5 whitespace-nowrap">
      <SparkleIcon size={16} className="shrink-0 text-ink-3" />
      <span className="shrink-0">Drafted by Encore from</span>
      <span className="min-w-0 truncate text-ink underline decoration-line-strong underline-offset-4">{from}</span>
      {checked && <span data-checked className="shrink-0">· facts checked</span>}
      {place &&<span className="shrink-0 font-mono text-xs text-ink-3">{place}</span>}
    </span>
  );
}

/* The one plain line under the post. */
export function StatusLine({ id, ok, headline, detail, fixName, onFix, busy }: {
  id: string; ok: boolean; headline: string; detail: string; fixName?: string; onFix?(): void; busy?: boolean;
}) {
  return (
    <div id={id} role="status" data-state={ok ? "ok" : "problem"} className="mt-4 flex flex-wrap items-center gap-x-3 gap-y-2 px-1 text-[15px]">
      <span aria-hidden className={`grid size-5 shrink-0 place-items-center ${ok ? "text-pass" : "text-fail"}`}>
        {ok ? <CheckIcon size={16} /> : <WarnIcon size={16} />}
      </span>
      <span className="min-w-0 flex-1 text-ink-2">
        <span className="text-ink">{headline}</span>{detail ? ` ${detail}` : ""}
      </span>
      {fixName && onFix && (
        <button type="button" onClick={onFix} disabled={busy} className={GHOST}>
          <ScissorsLike />
          Shorten for {fixName}
        </button>
      )}
    </div>
  );
}

function ScissorsLike() {
  return <svg aria-hidden width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round"><circle cx="6" cy="6.500" r="2.500" /><circle cx="6" cy="17.500" r="2.500" /><path d="M8 8l12 9M8 16 20 7" /></svg>;
}

export const CHIPS: { label: string; request: string }[] = [
  { label: "Shorter", request: "Make it shorter" },
  { label: "Less formal", request: "Make it less formal" },
  { label: "Add the date", request: "Add the date" },
];

/* "Ask Media to change it": a plain request, or one of the chips. */
export function AskBox({ onAsk, busy, error, disabled }: { onAsk(request: string): void; busy: boolean; error: string; disabled?: boolean }) {
  const [value, setValue] = useState("");
  const send = (request: string) => {
    if (!request.trim() || busy || disabled) return;
    onAsk(request.trim());
    setValue("");
  };
  return (
    <div className="mt-5">
      <form
        onSubmit={(e) => { e.preventDefault(); send(value); }}
        className="flex items-center gap-2 rounded-2xl border border-line-strong bg-[var(--card)] px-3 py-2 focus-within:border-ink-3"
      >
        <SparkleIcon size={16} className="text-ink-3" />
        <input
          aria-label="Ask Encore to change it"
          value={value}
          disabled={disabled}
          onChange={(e) => setValue(e.target.value)}
          placeholder="Ask Encore to change it"
          className="min-w-0 flex-1 border-0 bg-transparent text-[15px] text-ink outline-none placeholder:text-ink-3"
        />
        {!value && (
          <span role="group" aria-label="Suggestions" className="flex shrink-0 gap-2">
            {CHIPS.map((c) => (
              <button key={c.label} type="button" disabled={busy || disabled} onClick={() => send(c.request)} className="rounded-full bg-surface-2 px-3.5 py-1.5 text-[14px] text-ink-2 hover:text-ink disabled:opacity-50">
                {c.label}
              </button>
            ))}
          </span>
        )}
        <button type="submit" aria-label="Send request" disabled={!value.trim() || busy || disabled} className="grid size-8 place-items-center rounded-full text-ink-2 hover:bg-surface-2 disabled:opacity-40">
          <ArrowRightIcon size={16} />
        </button>
      </form>
      {error && <p role="alert" data-ask-error className="mt-2 px-1 text-sm text-fail">{error}</p>}
    </div>
  );
}

/* What Ask Media (or Shorten) just did: the request, a line saying what changed, and Keep or Undo. */
export function ChangeBar({ request, summary, onKeep, onUndo }: { request?: string; summary: string; onKeep(): void; onUndo(): void }) {
  return (
    <div data-change className="mt-4">
      {request && <div className="mb-3 flex justify-end"><p data-request className="max-w-[80%] rounded-2xl rounded-br-md bg-surface-2 px-4 py-2 text-[15px] text-ink">{request}</p></div>}
      <div className="flex items-center gap-3 px-1">
        <SparkleIcon size={16} className="shrink-0 text-ink-3" />
        <span className="flex-1 text-[15px] text-ink-2">{summary}</span>
        <button type="button" onClick={onKeep} className={`${GHOST} text-[15px]`}><CheckIcon size={14} />Keep</button>
        <button type="button" onClick={onUndo} className="inline-flex items-center gap-2 rounded-lg px-3 py-1.5 text-[15px] text-ink-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-branch"><UndoIcon size={14} />Undo</button>
      </div>
    </div>
  );
}

/* The small row of things a post can carry, inside the card: a picture, a hashtag, a mention, a link. */
/* A button on the toolbar, which the emoji picker's button matches. */
export const TOOL = "grid size-9 place-items-center rounded-lg text-ink-3 hover:bg-surface-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-branch disabled:opacity-40";

export function Toolbar({ onPicture, onInsert, onLink, linkButton, hasLink, emoji, children }: { onPicture?(): void; onInsert(char: "#" | "@"): void; onLink(): void; linkButton?: RefObject<HTMLButtonElement | null>; hasLink: boolean; emoji?: ReactNode; children?: ReactNode }) {
  const tool = TOOL;
  return (
    <div className="mt-5 flex items-center gap-1 border-t border-line pt-3">
      {onPicture && <button type="button" aria-label="Add a picture or video" onClick={onPicture} className={tool}><ImageIcon size={20} /></button>}
      {emoji}
      <button type="button" aria-label="Add a hashtag" onClick={() => onInsert("#")} className={tool}><HashIcon size={20} /></button>
      <button type="button" aria-label="Mention someone" onClick={() => onInsert("@")} className={tool}><AtIcon size={20} /></button>
      <button ref={linkButton} type="button" aria-label="Add a link" aria-pressed={hasLink} onClick={onLink} className={`${tool} ${hasLink ? "text-ink" : ""}`}><LinkGlyph size={20} /></button>
      <span className="flex-1" />
      {children}
    </div>
  );
}

const VIDEO_EXT = /\.(mp4|mov|m4v|webm)(\?|#|$)/i;

/* Reading a picture's size where the browser can, so a network's shape rules can be checked. */
function measure(url: string, kind: "image" | "video", done: (size: { width: number; height: number; seconds?: number }) => void) {
  if (kind === "image" && typeof Image !== "undefined") {
    const img = new Image();
    img.onload = () => done({ width: img.naturalWidth, height: img.naturalHeight });
    img.src = url;
  } else if (kind === "video" && typeof document !== "undefined") {
    const video = document.createElement("video");
    video.preload = "metadata";
    video.onloadedmetadata = () => done({ width: video.videoWidth, height: video.videoHeight, seconds: Math.round(video.duration * 10) / 10 });
    video.src = url.replace(/[<>"]/g, encodeURIComponent);     // an address has none of these unescaped
  }
}

/* A picture or video that is already on the web, added by its address. `opener` is what opens this. */
export function MediaPicker({ onAdd, onClose, opener }: { onAdd(item: Attached): void; onClose(): void; opener: RefObject<HTMLElement | null> }) {
  const [url, setUrl] = useState("");
  const [error, setError] = useState("");
  const root = useRef<HTMLDivElement>(null);
  useDismiss(true, onClose, root, opener);
  const submit = () => {
    const clean = url.trim();
    let parsed: URL | null = null;
    try { parsed = new URL(clean); } catch { /* reported below */ }
    if (!parsed || parsed.protocol !== "https:") { setError("Paste the public web address of the picture or video. It starts with https://"); return; }
    const kind = VIDEO_EXT.test(parsed.pathname) ? "video" : "image";
    onAdd({ kind, url: clean });
    onClose();
  };
  return (
    <div ref={root} role="dialog" aria-label="Add a picture or video" className="mt-3 rounded-[var(--m-r-md)] bg-surface-2 p-3">
      <label className="block text-sm text-ink-2">
        Address of the picture or video
        <input
          autoFocus
          value={url}
          onChange={(e) => { setUrl(e.target.value); setError(""); }}
          onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); submit(); } }}
          placeholder="https://"
          className={`${FIELD} mt-1.5 w-full`}
        />
      </label>
      {error && <p role="alert" className="mt-2 text-sm text-fail">{error}</p>}
      <div className="mt-3 flex gap-2">
        <button type="button" onClick={submit} className={GHOST}>Add</button>
        <button type="button" onClick={onClose} className="rounded-lg px-3 py-1.5 text-sm text-ink-2 hover:text-ink">Cancel</button>
      </div>
    </div>
  );
}

export { measure };

export function whenLabel(date: string, time: string): string {
  const d = new Date(`${date}T${time || "00:00"}`);
  if (Number.isNaN(d.getTime())) return "Pick a time";
  const day = d.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" });
  return `${day}, ${formatTime(d)}`;
}

export function whenSummary(doc: PostDoc): string {
  const on = activeTargets(doc);
  if (on.length === 0) return "Choose where";
  const first = [...on].sort((a, b) => `${a.date}T${a.time}`.localeCompare(`${b.date}T${b.time}`))[0];
  return whenLabel(first.date, first.time);
}

/* Where and when, pinned at the bottom with Skip and Approve. */
export function WhenBar({ doc, whenText, emailWhen, canChange, changing, onChange, primary, onPrimary, blocked, describedBy, skipLabel, onSkip, primaryLabel, versionCount, panel }: {
  doc: PostDoc; whenText?: string; canChange: boolean; changing: boolean; onChange(): void;
  emailWhen?: { stamp: string; label: string };
  primary: boolean; onPrimary(): void; blocked: boolean; describedBy: string;
  skipLabel?: string; onSkip?(): void; primaryLabel: string; versionCount?: number;
  /* Opens upward from the bar: the Change panel. */
  panel?: ReactNode;
}) {
  const on = activeTargets(doc);
  const sheet = useRef<HTMLDivElement>(null);
  const chip = useRef<HTMLDivElement>(null);
  const primaryButton = useRef<HTMLButtonElement>(null);
  useDismiss(!!panel, onChange, chip, sheet);
  useTopEffect(() => {
    if (!primary) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Enter" || !(e.metaKey || e.ctrlKey) || e.repeat) return;
      e.preventDefault();
      // Use the same click as the button so an open time picker can keep its edit first.
      primaryButton.current?.click();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [primary]);
  return (
    <div className="@container relative border-t border-line bg-[var(--canvas)] px-8 py-3.5">
      {panel && <div className="absolute inset-x-8 bottom-full pb-2"><div ref={sheet} className="mx-auto w-full max-w-[680px]">{panel}</div></div>}
      <div className="mx-auto grid w-full max-w-[680px] items-center gap-x-3 gap-y-2 @min-[680px]:grid-cols-[minmax(0,1fr)_auto]">
        <div ref={chip} data-when className="grid max-w-full grid-cols-[minmax(0,1fr)_auto] items-center gap-x-3 gap-y-1 justify-self-start rounded-[var(--m-r-md)] bg-[var(--card)] py-1.5 pl-3.5 pr-1.5 shadow-[var(--m-shadow)]">
          {(whenText || on.length > 0 || !emailWhen) && (
            <div className={`flex flex-wrap items-center gap-x-3 gap-y-1 ${emailWhen ? "col-span-2" : ""}`}>
              <CalendarIcon size={16} className="shrink-0 text-ink-3" />
              <span className="text-[15px] text-ink">{whenText ?? whenSummary(doc)}</span>
              <span className={`flex items-center gap-1.5 ${on.length > 3 ? "@max-[600px]:hidden" : ""}`}>{on.map((t) => <PlatformMark key={t.platform} platform={t.platform} size={16} />)}</span>
            </div>
          )}
          {emailWhen && (
            <div className="flex items-center gap-3 text-sm text-ink-2">
              <PlatformMark platform="email" size={16} />
              <time dateTime={emailWhen.stamp}>{emailWhen.label}</time>
            </div>
          )}
          {canChange && (
            <button type="button" aria-expanded={changing} onClick={onChange} className="inline-flex items-center gap-2 justify-self-end rounded-[var(--m-r-sm)] bg-surface-2 px-3.5 py-1.5 text-sm font-medium text-ink hover:bg-[var(--m-press)] focus-visible:outline-2 focus-visible:outline-branch">
              <SlidersIcon size={14} />
              Change
            </button>
          )}
        </div>
        {((onSkip && skipLabel) || primary) && (
          <div className="flex flex-wrap items-center justify-end gap-x-3 gap-y-2 @min-[680px]:flex-nowrap">
            {onSkip && skipLabel && (
              <button type="button" onClick={onSkip} className="whitespace-nowrap rounded-lg px-3 py-2 text-[15px] text-ink-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-branch">{skipLabel}</button>
            )}
            {primary && (
              <div className="flex shrink-0 items-center gap-2">
                {versionCount !== undefined && versionCount > 1 && <span className="whitespace-nowrap text-xs text-ink-3">{versionCount} versions</span>}
                <button
                  ref={primaryButton}
                  type="button"
                  data-primary
                  data-state={blocked ? "blocked" : "ready"}
                  aria-disabled={blocked}
                  aria-describedby={blocked ? describedBy : undefined}
                  onClick={() => { if (!blocked) onPrimary(); }}
                  className={`inline-flex items-center gap-3 whitespace-nowrap rounded-xl px-5 py-2.5 text-[15px] font-semibold focus-visible:outline-2 focus-visible:outline-branch ${blocked ? "cursor-not-allowed bg-surface-2 text-ink-3" : "bg-pass text-[var(--on-fawn)] hover:brightness-110"}`}
                >
                  {primaryLabel}
                  <kbd aria-hidden className={`whitespace-nowrap rounded-md px-1.5 py-0.5 font-sans text-xs font-medium ${blocked ? "" : "bg-black/15"}`}>{shortcut("⌘ ↵")}</kbd>
                </button>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

/* Change: which accounts, and when for each. */
/* A date shown plainly, over the browser's own picker. */
function PickPill({ icon, shown, children }: { icon: ReactNode; shown: string; children: ReactNode }) {
  return (
    <span className="relative flex h-10 items-center gap-2.5 whitespace-nowrap rounded-xl bg-surface-2 px-3.5 text-[15px] text-ink focus-within:outline-2 focus-within:outline-branch has-[:disabled]:opacity-50">
      <span aria-hidden className="shrink-0 text-ink-3">{icon}</span>
      <span aria-hidden className="truncate">{shown}</span>
      {children}
    </span>
  );
}

const PICKER = "absolute inset-0 size-full cursor-pointer opacity-0 [&::-webkit-calendar-picker-indicator]:absolute [&::-webkit-calendar-picker-indicator]:inset-0 [&::-webkit-calendar-picker-indicator]:size-full [&::-webkit-calendar-picker-indicator]:cursor-pointer disabled:cursor-default";

const dayShown = (date?: string) => {
  const d = new Date(`${date}T00:00`);
  return Number.isNaN(d.getTime()) ? "Pick a day" : d.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" });
};

/* Change: which accounts, and when for each. Opens upward from the bar. */
export function ChangePanel({ doc, accounts, table, onTarget, onSame, onNow, showSocial = true, email }: {
  doc: PostDoc; accounts: AccountOption[]; table: RulesTable;
  onTarget(platform: Platform, change: Partial<Target>): void; onSame(): void; onNow(): void;
  showSocial?: boolean;
  email?: { account: string; date: string; time: string; disabled: boolean;
    onChange(date: string, time: string): void; onBlur(): void };
}) {
  const platforms = showSocial ? [...new Set([...accounts.map((a) => a.platform), ...doc.targets.map((t) => t.platform)])] : [];
  const toggle = "relative h-[22px] w-10 shrink-0 cursor-pointer appearance-none rounded-full bg-[var(--line-strong)] transition-colors checked:bg-pass focus-visible:outline-2 focus-visible:outline-branch before:absolute before:left-0.5 before:top-0.5 before:size-[18px] before:rounded-full before:bg-white before:transition-transform checked:before:translate-x-[18px]";
  const row = "grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)] items-center gap-2 @min-[590px]:grid-cols-[9.5rem_minmax(0,1fr)_9.75rem_8.75rem] @min-[590px]:gap-3";
  return (
    <section aria-label="Where and when" data-change-panel className="rounded-[var(--m-r-lg)] bg-[var(--card)] p-3 shadow-[var(--m-shadow-float)] @min-[590px]:p-5">
      <ul className="max-h-[55vh] space-y-2.5 overflow-y-auto p-1">
        {platforms.map((platform) => {
          const target = doc.targets.find((t) => t.platform === platform);
          const options = accounts.filter((a) => a.platform === platform);
          const name = rulesOf(table, platform).name || PLATFORM_NAMES[platform];
          const handle = options.find((o) => o.id === target?.accountId)?.handle ?? target?.handle ?? options[0]?.handle ?? "";
          return (
            <li key={platform} className={row}>
              <label className="flex items-center gap-3 text-[15px] text-ink">
                <input type="checkbox" aria-label={`Post to ${name}`} checked={!!target?.on} onChange={(e) => onTarget(platform, { on: e.target.checked })} className={toggle} />
                <PlatformMark platform={platform} size={16} />
                {name}
              </label>
              <span className="relative flex h-10 items-center rounded-xl bg-surface-2 px-3.5 text-[15px] text-ink has-[:disabled]:opacity-60">
                <span aria-hidden className="truncate">{handle || "No account"}</span>
                <ChevronDownIcon size={14} className="ml-auto text-ink-3" />
                <select
                  aria-label={`${name} account`}
                  disabled={!target?.on || options.length < 2}
                  value={target?.accountId ?? ""}
                  onChange={(e) => { const a = options.find((o) => o.id === e.target.value); onTarget(platform, { accountId: a?.id, handle: a?.handle, name: a?.name, followers: a?.followers }); }}
                  className="absolute inset-0 size-full cursor-pointer opacity-0 disabled:cursor-default"
                >
                  {options.map((a) => <option key={a.id} value={a.id}>{a.handle}</option>)}
                  {options.length === 0 && <option value="">{target?.handle ?? "No account"}</option>}
                </select>
              </span>
              <PickPill icon={<CalendarIcon size={16} />} shown={dayShown(target?.date)}>
                <input type="date" aria-label={`${name} date`} disabled={!target?.on} value={target?.date ?? ""} onChange={(e) => e.target.value && onTarget(platform, { date: e.target.value })} className={PICKER} />
              </PickPill>
              <TimePicker pill label={`${name} time`} disabled={!target?.on} value={target?.time ?? ""} onChange={(time) => onTarget(platform, { time })} />
            </li>
          );
        })}
        {email && (
          <li className={row}
            onBlur={(e) => { if (!e.currentTarget.contains(e.relatedTarget as Node | null)) email.onBlur(); }}>
            <span className="flex items-center gap-3 text-[15px] text-ink"><PlatformMark platform="email" />Email</span>
            <span className="truncate px-3.5 text-[15px] text-ink-2">{email.account}</span>
            <PickPill icon={<CalendarIcon size={16} />} shown={dayShown(email.date)}>
              <input type="date" aria-label="Email date" disabled={email.disabled} value={email.date}
                onChange={(e) => email.onChange(e.target.value, email.time)} className={PICKER} />
            </PickPill>
            <TimePicker pill label="Email time" disabled={email.disabled} value={email.time} onChange={(time) => email.onChange(email.date, time)} />
          </li>
        )}
      </ul>
      {platforms.length > 0 && <div className="mt-4 flex items-center gap-6 border-t border-line pt-4 text-[15px]">
        <button type="button" onClick={onSame} className="text-ink-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-branch">Same time on every network</button>
        <span className="flex-1" />
        <button type="button" onClick={onNow} className="font-medium text-ink hover:underline focus-visible:outline-2 focus-visible:outline-branch">Post now</button>
      </div>}
    </section>
  );
}

export interface MenuActions {
  onThread?(): void;
  onAltText?(): void;
  onDuplicate?(): void;
  onPostNow?(): void;
  onDelete?(): void;
}

/* The three dots: what else can be done with this post. */
export function MoreMenu({ actions, hasPicture }: { actions: MenuActions; hasPicture: boolean }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const root = useRef<HTMLDivElement>(null);
  const item = "flex w-full items-center gap-3 rounded-lg px-3 py-2 text-left text-[15px] text-ink hover:bg-surface-2 disabled:cursor-not-allowed disabled:text-ink-3 disabled:hover:bg-transparent";
  const run = (fn?: () => void) => () => { setOpen(false); fn?.(); };
  useDismiss(open, () => setOpen(false), root);
  return (
    <div
      ref={root}
      className="relative"
      onBlur={(e) => { if (!root.current?.contains(e.relatedTarget as Node | null)) setOpen(false); }}
    >
      <button type="button" aria-label="More" aria-haspopup="menu" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)} className="grid size-9 place-items-center rounded-lg text-ink-2 hover:bg-surface-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-branch">
        <MoreIcon size={20} />
      </button>
      {open && (
        <div id={id} role="menu" className="absolute right-0 top-full z-20 mt-2 w-72 rounded-[var(--m-r-md)] bg-[var(--card)] p-1.5 shadow-[var(--m-shadow-float)]">
          <button role="menuitem" type="button" disabled={!actions.onThread} title={actions.onThread ? undefined : "A thread can be started on a text network the post goes to"} onClick={run(actions.onThread)} className={item}><ListIcon size={16} />Add another post to a thread</button>
          <button role="menuitem" type="button" disabled={!hasPicture || !actions.onAltText} title={hasPicture && actions.onAltText ? undefined : "Add a picture first"} onClick={run(actions.onAltText)} className={item}><ImageIcon size={16} />Add alt text to the picture</button>
          <button role="menuitem" type="button" disabled title="Click tracking is not available yet" className={item}><LinkGlyph size={16} />Track clicks on the link</button>
          <button role="menuitem" type="button" disabled={!actions.onDuplicate} onClick={run(actions.onDuplicate)} className={item}><CopyGlyph size={16} />Duplicate</button>
          <button role="menuitem" type="button" disabled={!actions.onPostNow} title={actions.onPostNow ? undefined : "This post can't be sent from here right now"} onClick={run(actions.onPostNow)} className={item}><ArrowRightIcon size={16} />Post now</button>
          {actions.onDelete && (
            <>
              <div className="my-1 border-t border-line" />
              <button role="menuitem" type="button" onClick={run(actions.onDelete)} className={`${item} !text-fail`}><TrashIcon size={16} />Delete draft</button>
            </>
          )}
        </div>
      )}
    </div>
  );
}

/* What shows when leaving with changes that are not saved. */
export function LeavePrompt({ canSave, onSave, onLeave, onStay }: { canSave: boolean; onSave(): void; onLeave(): void; onStay(): void }) {
  const box = useRef<HTMLDivElement>(null);
  useDismiss(true, onStay, box);
  return (
    <div className="fixed inset-0 z-50 grid place-items-center bg-black/40">
      <div ref={box} role="alertdialog" aria-modal aria-label="Unsaved changes" className="w-[26rem] rounded-[var(--m-r-lg)] bg-[var(--card)] p-6 shadow-[var(--m-shadow-float)]">
        <h2 className="text-lg font-semibold text-ink">Save your changes?</h2>
        <p className="mt-1.5 text-[15px] text-ink-2">This post has changes that are not saved yet.</p>
        <div className="mt-5 flex flex-wrap justify-end gap-2">
          <button type="button" autoFocus onClick={onStay} className={GHOST}>Stay</button>
          <button type="button" onClick={onLeave} className={GHOST}>Leave without saving</button>
          {canSave && <button type="button" onClick={onSave} className="rounded-lg bg-pass px-3.5 py-1.5 text-sm font-semibold text-[var(--on-fawn)] hover:brightness-110">Save and leave</button>}
        </div>
      </div>
    </div>
  );
}
