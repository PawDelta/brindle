import { useRef, useState, type ReactNode } from "react";
import { DateTimeFields } from "../composer/TimePicker";
import { LinkGlyph } from "../icons";
import { main, PlatformMark, quiet, segment, SEGMENTS, type MarkKind } from "../parts";
import { PLATFORM_NAMES } from "../types";
import { ALL_NETWORKS, fromInput, localInput, type EndChoice, type HoldMode, type LaunchFields, type MadeLaunch, type MovePreview } from "./made";

/* The launch's own dialogs: New launch, Edit launch (which says what a new day moves before it moves), End launch. */

export const FLOAT = "rounded-[var(--m-r-lg)] bg-[var(--card)] shadow-[var(--m-shadow-float)]";
export const FIELD = "w-full rounded-[var(--m-r-sm)] bg-surface-2 px-3 py-2 text-sm text-ink outline-none focus:ring-1 focus:ring-ink-3";

export function Dialog({ title, width = 520, onClose, children }: { title: string; width?: number; onClose(): void; children: ReactNode }) {
  return (
    <div className="fixed inset-0 z-30 grid place-items-center bg-black/25" onKeyDown={(event) => { if (event.key === "Escape") onClose(); }}>
      <div role="dialog" aria-modal aria-label={title} className={`${FLOAT} max-h-[calc(100vh-48px)] overflow-y-auto p-6`} style={{ width }}>
        <h2 className="text-[17px] font-semibold">{title}</h2>
        {children}
      </div>
    </div>
  );
}

export function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <label className="mt-s2 block">
      <span className="mb-1 block text-[13px] text-ink-2">{label}</span>
      {children}
    </label>
  );
}

export function Actions({ children }: { children: ReactNode }) {
  return <div className="mt-s3 flex items-center justify-end gap-2">{children}</div>;
}

const HOLDS: { id: HoldMode; label: string }[] = [
  { id: "page", label: "Until a page is live" },
  { id: "time", label: "Until a time" },
  { id: "none", label: "No hold" },
];

const markName = (m: MarkKind) => (m === "email" ? "Email" : PLATFORM_NAMES[m]);

function Networks({ value, onChange }: { value: MarkKind[]; onChange(next: MarkKind[]): void }) {
  return (
    <div role="group" aria-label="Post to" className="flex flex-wrap items-center gap-2">
      {ALL_NETWORKS.map((m) => {
        const on = value.includes(m);
        return (
          <button key={m} type="button" aria-pressed={on} aria-label={markName(m)}
            onClick={() => onChange(on ? value.filter((n) => n !== m) : [...value, m])}
            className={`flex h-8 items-center gap-2 rounded-full px-3 text-[13px] ${on ? "bg-[var(--pass-soft)] text-ink" : "bg-surface-2 text-ink-3"}`}>
            <PlatformMark platform={m} size={14} />{markName(m)}
          </button>
        );
      })}
    </div>
  );
}

function MoveSummary({ preview }: { preview: MovePreview }) {
  const days = Math.abs(preview.days);
  const what = [`${preview.posts} unsent post${preview.posts === 1 ? "" : "s"}`, preview.emails ? `${preview.emails} email${preview.emails === 1 ? "" : "s"}` : ""]
    .filter(Boolean).join(" and ");
  const lines = [...new Set(preview.flagged.map((f) => f.line))];
  return (
    <div data-move-preview className="mt-s2 rounded-[var(--m-r-md)] bg-surface-2 p-3 text-sm">
      <p className="font-medium">{what} move {preview.days < 0 ? "back" : "on"} by {days === 1 ? "1 day" : `${days} days`}.</p>
      {lines.length > 0 && <>
        <p className="mt-1 text-[13px] text-ink-2">These lines name a date. The posts come back to you to check.</p>
        <ul className="mt-1 space-y-1 text-[13px]">{lines.map((line) => <li key={line}>“{line}”</li>)}</ul>
      </>}
    </div>
  );
}

/* New launch, or Edit launch when `launch` is given. Every field can change at any time; a new day is previewed. */
export function LaunchForm({ initial, launch, onPreview, onSubmit, onCancel }: {
  initial: LaunchFields; launch?: MadeLaunch;
  onPreview?(launchAt: string): Promise<MovePreview>;
  onSubmit(fields: LaunchFields): Promise<void>;
  onCancel(): void;
}) {
  const [fields, setFields] = useState(initial);
  const [preview, setPreview] = useState<MovePreview | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const [failed, setFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const saving = useRef(false);
  const asked = useRef(0);
  const set = (patch: Partial<LaunchFields>) => setFields((f) => ({ ...f, ...patch }));
  const moved = !!launch && fields.launchAt !== launch.launchAt;

  const changeDay = (value: string) => {
    if (!value) return;
    const launchAt = fromInput(value);
    set({ launchAt });
    const request = ++asked.current;
    setPreview(null);
    if (!launch || !onPreview || launchAt === launch.launchAt) {
      setPreviewing(false);
      return;
    }
    setPreviewing(true);
    const finish = (result: MovePreview | null) => {
      if (asked.current !== request) return;
      setPreview(result);
      setPreviewing(false);
    };
    void onPreview(launchAt).then(finish, () => finish(null));
  };

  const ready = !previewing && fields.name.trim() && fields.launchAt && (fields.hold !== "page" || fields.pageUrl.trim()) && (fields.hold !== "time" || fields.holdUntil);
  const cancel = () => { if (!saving.current) onCancel(); };
  const submit = async () => {
    if (saving.current || !ready) return;
    saving.current = true;
    setBusy(true);
    setFailed(false);
    try {
      await onSubmit(fields);
    } catch {
      setFailed(true);
    } finally {
      saving.current = false;
      setBusy(false);
    }
  };

  return (
    <Dialog title={launch ? "Edit launch" : "New launch"} width={560} onClose={cancel}>
      <Field label="Name">
        <input className={FIELD} value={fields.name} onChange={(e) => set({ name: e.target.value })} placeholder="Winter Blend" />
      </Field>
      <div className="mt-s2">
        <span className="mb-1 block text-[13px] text-ink-2">Launch day</span>
        <DateTimeFields dateLabel="Launch day" timeLabel="Launch time" fieldClass={FIELD}
          value={fields.launchAt ? localInput(fields.launchAt) : ""} onChange={changeDay} />
      </div>
      {moved && preview && <MoveSummary preview={preview} />}
      <Field label="What it's about">
        <textarea className={`${FIELD} h-[76px] resize-none`} value={fields.about} onChange={(e) => set({ about: e.target.value })}
          placeholder="A few lines Encore writes from." />
      </Field>
      <div className="mt-s2">
        <span className="mb-1 block text-[13px] text-ink-2">Launch-day posts wait</span>
        <div role="group" aria-label="Hold" className={SEGMENTS}>
          {HOLDS.map((h) => (
            <button key={h.id} type="button" aria-pressed={fields.hold === h.id} className={segment(fields.hold === h.id)} onClick={() => set({ hold: h.id })}>{h.label}</button>
          ))}
        </div>
        {fields.hold === "page" && (
          <div className={`${FIELD} mt-2 flex items-center gap-2 focus-within:ring-1 focus-within:ring-ink-3`}>
            <LinkGlyph size={14} />
            <input aria-label="Page that has to be live" className="min-w-0 flex-1 bg-transparent outline-none" value={fields.pageUrl}
              onChange={(e) => set({ pageUrl: e.target.value })} placeholder="fernhill.coffee/winter-blend" />
          </div>
        )}
        {fields.hold === "time" && (
          <DateTimeFields dateLabel="Wait until date" timeLabel="Wait until time" className="mt-2" fieldClass={FIELD}
            value={fields.holdUntil ? localInput(fields.holdUntil) : ""}
            onChange={(value) => { if (value) set({ holdUntil: fromInput(value) }); }} />
        )}
      </div>
      <div className="mt-s2">
        <span className="mb-1 block text-[13px] text-ink-2">Post to</span>
        <Networks value={fields.networks} onChange={(networks) => set({ networks })} />
      </div>
      <Actions>
        <span className="flex-1 text-[13px] text-ink-3">{failed ? <span role="alert" className="text-fail">Couldn't save. Try again.</span> : "Nothing goes out until you approve it."}</span>
        <button type="button" className={quiet} disabled={busy} onClick={cancel}>Cancel</button>
        <button type="button" className={main} disabled={busy || !ready} onClick={() => void submit()}>{launch ? "Save" : "Create launch"}</button>
      </Actions>
    </Dialog>
  );
}

function Choice({ on, title, note, onPick }: { on: boolean; title: string; note: string; onPick(): void }) {
  return (
    <button type="button" role="radio" aria-checked={on} onClick={onPick}
      className={`mt-2 flex w-full gap-3 rounded-[var(--m-r-md)] px-3 py-2.5 text-left ${on ? "bg-[var(--pass-soft)]" : "bg-surface-2"}`}>
      <span className={`mt-0.5 size-4 shrink-0 rounded-full ${on ? "border-[5px] border-pass bg-[var(--card)]" : "border border-line-strong"}`} />
      <span>
        <span className="block text-sm font-medium">{title}</span>
        <span className="block text-[13px] text-ink-2">{note}</span>
      </span>
    </button>
  );
}

export function EndLaunch({ launch, onEnd, onCancel }: { launch: MadeLaunch; onEnd(choice: EndChoice): Promise<void>; onCancel(): void }) {
  const [choice, setChoice] = useState<EndChoice>("drafts");
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const unsent = launch.posts.filter((p) => !p.locked).length;
  const emails = launch.emails.filter((e) => e.status !== "sent").length;
  const end = async () => {
    if (busy) return;
    setBusy(true);
    setFailed(false);
    try {
      await onEnd(choice);
    } catch {
      setFailed(true);
    } finally {
      setBusy(false);
    }
  };
  return (
    <Dialog title={`End the ${launch.name} launch?`} onClose={onCancel}>
      <p className="mt-1 text-sm text-ink-2">
        {unsent + emails === 0 ? "Everything in it has gone out." : `${unsent} post${unsent === 1 ? "" : "s"}${emails ? ` and ${emails} email${emails === 1 ? "" : "s"}` : ""} haven't gone out.`}
      </p>
      <div role="radiogroup" aria-label="Unsent posts">
        <Choice on={choice === "drafts"} title="Move them to Drafts" note="Nothing sends. You keep the words." onPick={() => setChoice("drafts")} />
        <Choice on={choice === "discard"} title="Discard them" note="Sent posts stay where they are." onPick={() => setChoice("discard")} />
      </div>
      <Actions>
        {failed && <span role="alert" className="flex-1 text-[13px] text-fail">Couldn't end it. Try again.</span>}
        <button type="button" className={quiet} onClick={onCancel}>Keep it running</button>
        <button type="button" className={main} disabled={busy} onClick={() => void end()}>End launch</button>
      </Actions>
    </Dialog>
  );
}

export function Pill({ children, dot }: { children: ReactNode; dot?: "pass" | "sap" | "ink" }) {
  const tone = dot === "pass" ? "bg-pass" : dot === "sap" ? "bg-sap" : "bg-ink-3";
  return (
    <span className="inline-flex items-center gap-1.5 whitespace-nowrap rounded-full bg-surface-2 px-2.5 py-1 text-[13px] text-ink-2">
      {dot && <span aria-hidden className={`size-1.5 rounded-full ${tone}`} />}
      {children}
    </span>
  );
}

export function Marks({ of }: { of: MarkKind[] }) {
  return <span className="flex items-center gap-2">{of.map((m) => <PlatformMark key={m} platform={m} size={16} />)}</span>;
}
