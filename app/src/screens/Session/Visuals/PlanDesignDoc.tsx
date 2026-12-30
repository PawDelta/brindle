/* The planning doc as the owner approved it (design: plan-doc-redesign.html), for a plan on the
   design-doc spine (brindle/plan_docs.py SPINE), in every view of it: the author's own plan,
   the same plan shared for team review (live, or frozen for sign-off), and a teammate reading
   it. PlanReader.tsx keeps the state and the writes; this file is its parts:
   - the outline on the left ("On this page") links to each numbered spine section;
   - each decision as a card inline at the end of its section: "Decision N of M", its options as
     rows with their pros and cons and a Recommended tag, and the case against at the bottom;
   - comments and suggestions in the margin beside the text they are on;
   - the toolbar's mode, history and More menus.
   No worker split or file lists: brindle handles the split once the plan is approved. */

import { createContext, memo, useContext, useEffect, useLayoutEffect, useRef, useState, type FormEvent, type ReactNode, type RefObject } from "react";
import { useTopEffect } from "../../../lib/inFront";
import { createPortal } from "react-dom";
import { usePlanDraft, useReplyDraft } from "./planDrafts";
import type { Plan } from "../../../api/client";
import type { PlanAnswerDTO, PlanDecisionDTO, PlanSectionDTO, PlanThreadDTO } from "../../../api/schema";
import { DeliveryStatus, NoteStatus, NoteText, PendingReplies, RefusalDetails, useQueuedPick } from "./PlanDelivery";
import { BrindleAvatar } from "../../../components/BrindleAvatar";
import { ago } from "../../../components/ProviderConnect";
import { StateMark } from "../../../components/StateMark";
import { button, field, quiet } from "../../../components/ui";
import { SupervisorReplying, ThreadReplyText, type ThreadActions } from "./DocReview";
import { BrindleSeesReplies, MentionBox, MentionText, Mentions, brindleSeesReplies, isBrindleAuthor } from "./Mentions";
import { DocText, sameMarks, type DocLayout, type Mark } from "./DocText";
import { Avatar, personName, picksLine } from "./PlanCards";
import type { Mode, MODES } from "./PlanReader";

/* The spine's ids in reading order; the extras sit inside the section before them. */
const SPINE = new Set(["context", "audience", "goals", "proposed-design", "architecture", "tech-stack", "alternatives", "risks", "rollout", "open-questions"]);
const NESTED: Record<string, string> = { audience: "context", architecture: "proposed-design", "tech-stack": "proposed-design" };
const OPEN_QUESTIONS = "open-questions";

/* How a section's text is laid out on the page (DocText.tsx). */
const LAYOUTS: Record<string, DocLayout> = { goals: "goals", alternatives: "alternatives", "tech-stack": "tech-stack", risks: "risks", rollout: "rollout" };
export const docLayout = (section: string): DocLayout => LAYOUTS[section] ?? "doc";

/* Whether a plan follows the design-doc spine: every new plan does; an older free-form one doesn't. */
export const onSpine = (plan: Plan) => plan.sections.some((s) => SPINE.has(s.id));

/* A numbered section of the doc, with the extras that sit inside it (Audience, Architecture, Tech stack). */
export interface SpinePart {
  section: PlanSectionDTO;
  n: number;
  subs: PlanSectionDTO[];
}

export function spineParts(sections: PlanSectionDTO[]): SpinePart[] {
  const parts: SpinePart[] = [];
  for (const s of sections) {
    const host = NESTED[s.id] ? parts.find((p) => p.section.id === NESTED[s.id]) : undefined;
    if (host) host.subs.push(s);
    else parts.push({ section: s, n: parts.length + 1, subs: [] });
  }
  return parts;
}

/* Each decision under the section whose end shows its card (its `section`); one naming no section
   on the page goes to Open questions, else to the last section. Key "" is a doc with no sections. */
export function placeDecisions(parts: SpinePart[], decisions: PlanDecisionDTO[]): Map<string, PlanDecisionDTO[]> {
  const ids = new Set(parts.flatMap((p) => [p.section.id, ...p.subs.map((s) => s.id)]));
  const fallback = ids.has(OPEN_QUESTIONS) ? OPEN_QUESTIONS : parts.at(-1)?.section.id ?? "";
  const out = new Map<string, PlanDecisionDTO[]>();
  for (const d of decisions) {
    const at = d.section && ids.has(d.section) ? d.section : fallback;
    out.set(at, [...(out.get(at) ?? []), d]);
  }
  return out;
}

/* The decisions in the order they come up in the doc. */
export const decisionsInOrder = (parts: SpinePart[], placed: Map<string, PlanDecisionDTO[]>) =>
  [...parts.flatMap((p) => [p.section, ...p.subs].flatMap((s) => placed.get(s.id) ?? [])), ...(placed.get("") ?? [])];

const show = (el: Element | null | undefined) => el?.scrollIntoView?.({ block: "start", behavior: "smooth" });
export const link = "cursor-pointer border-0 bg-transparent p-0 font-sans text-xs text-ink-3 hover:text-ink hover:underline disabled:cursor-not-allowed disabled:opacity-45";
const tick = "inline-flex items-center gap-1.5 text-xs font-medium text-pass";

/* A pill whose mark is a tick, not a dot. */
export function Tick({ children, className = "" }: { children: ReactNode; className?: string }) {
  return (
    <span className={`${tick} ${className}`}>
      <span aria-hidden className="font-mono text-[11px] font-semibold leading-none">✓</span>
      {children}
    </span>
  );
}

/* A button with its panel under it (`down`) or over it (`up`). Escape or a click outside closes it. */
export function Menu({ label, buttonClass, place, panelClass = "", open, onOpenChange, children, testid, title, keepMounted = false, again, portal, heading, avoid }: {
  label: ReactNode; buttonClass: string; place: "down" | "up"; panelClass?: string; open: boolean; onOpenChange(open: boolean): void; children: ReactNode; testid?: string; title?: string;
  heading?: "h2";
  avoid?: RefObject<HTMLElement | null>;
  /* Names the action the menu confirms, so a Try again elsewhere can open this menu for it. */
  again?: string;
  portal?: HTMLElement | null;
  /* The panel stays mounted while closed, only hidden: what it holds (the history's comparison) outlives closing it. */
  keepMounted?: boolean;
}) {
  const box = useRef<HTMLDivElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const anchor = box.current;
    const popup = panel.current;
    if (!open || !anchor || !popup || !avoid) return;

    const position = () => {
      const trigger = anchor.getBoundingClientRect();
      const heading = avoid.current?.getBoundingClientRect();
      const right = Math.min(trigger.right, window.innerWidth - 16);
      const clearRight = heading ? Math.min(right, heading.left - 8) : right;
      // Use the space to the left of the heading when it can hold a readable panel.
      const fitsBeside = clearRight - 16 >= 240;
      const edge = fitsBeside ? clearRight : Math.max(right, Math.min(256, window.innerWidth - 16));
      const top = fitsBeside ? trigger.bottom : Math.max(trigger.bottom, heading?.bottom ?? trigger.bottom);
      popup.style.right = `${trigger.right - edge}px`;
      popup.style.maxWidth = `${Math.max(0, edge - 16)}px`;
      popup.style.top = `${top - trigger.top + 6}px`;
    };
    position();
    window.addEventListener("resize", position);
    window.addEventListener("scroll", position, true);
    return () => {
      window.removeEventListener("resize", position);
      window.removeEventListener("scroll", position, true);
    };
  }, [open, avoid]);
  useTopEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => {
      if (box.current && !box.current.contains(e.target as Node) && !panel.current?.contains(e.target as Node)) onOpenChange(false);
    };
    const esc = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.stopPropagation();
      onOpenChange(false);
    };
    document.addEventListener("mousedown", away);
    window.addEventListener("keydown", esc, true);
    return () => {
      document.removeEventListener("mousedown", away);
      window.removeEventListener("keydown", esc, true);
    };
  }, [open, onOpenChange]);
  const content = (open || keepMounted) && (
    <div ref={panel} data-testid={testid} data-popover hidden={!open} className={`absolute right-0 z-30 grid gap-2.5 rounded-md border border-line-strong bg-canvas p-3.5 text-left font-sans text-[12.5px] font-normal leading-normal whitespace-normal text-ink-2 shadow-[0_18px_44px_-18px_rgba(0,0,0,0.75)] ${place === "down" ? "top-[calc(100%+6px)]" : "bottom-[calc(100%+12px)]"} ${panelClass || "w-[340px] max-w-[86vw]"} ${open ? "" : "!hidden"}`}>
      {children}
    </div>
  );
  const trigger = <button type="button" className={buttonClass} aria-expanded={open} title={title} data-again-menu={again} onClick={() => onOpenChange(!open)}>{label}</button>;
  return (
    <div ref={box} className="relative">
      {heading === "h2" ? <h2 className="m-0">{trigger}</h2> : trigger}
      {portal ? createPortal(content, portal) : content}
    </div>
  );
}
export const menuTitle = "m-0 text-[13px] font-semibold leading-[1.3] text-ink";
export const menuRow = "flex items-center justify-between gap-2";

/* The toolbar's mode: one word ("Viewing ▾") until the person wants another. */
/* `openInApp`: a host without the app's own actions (readerClient.ts) offers the doc in brindle here too. */
/* `draft`: a version's draft control (PlanVersions.tsx DraftButton), under the modes; `again`
   names its step for Try again. */
export function ModeMenu({ modes, current, allowed, onPick, markdown, openInApp, draft }: { modes: typeof MODES; current: Mode; allowed(mode: Mode): boolean; onPick(mode: Mode): void; markdown?: { pressed: boolean; toggle(): void }; openInApp?(): void;
  draft?: { node: ReactNode; again: string } }) {
  const [open, setOpen] = useState(false);
  return (
    <Menu label={<>{modes.find((m) => m.id === current)?.name} ▾</>} buttonClass={`${quiet} ${open ? "bg-surface-2" : ""}`} place="down" panelClass="w-[290px] !gap-px !p-1.5" open={open} onOpenChange={setOpen} testid="plan-mode-menu"
      again={draft?.again}>
      <div role="radiogroup" aria-label="Mode" className="grid gap-px">
        {modes.map((m) => (
          <button key={m.id} type="button" role="radio" aria-checked={current === m.id} disabled={!allowed(m.id)}
            onClick={() => { onPick(m.id); setOpen(false); }}
            className="grid cursor-pointer gap-px rounded-md border-0 bg-transparent px-2 py-1.5 text-left hover:bg-surface-2 disabled:cursor-not-allowed disabled:opacity-45">
            <b className={`text-[12.5px] ${current === m.id ? "font-semibold" : "font-medium"} text-ink`}>{m.name}</b>
            <span className="text-[11.5px] text-ink-3">{m.hint}</span>
          </button>
        ))}
      </div>
      {draft && <div className="contents" onClick={() => setOpen(false)}>{draft.node}</div>}
      {markdown && <button type="button" aria-pressed={markdown.pressed} data-testid="doc-markdown-switch" className={quiet} onClick={() => { markdown.toggle(); setOpen(false); }}>Show as Markdown</button>}
      {openInApp && <button type="button" data-testid="doc-open-in-app" className={quiet} onClick={() => { setOpen(false); openInApp(); }}>Open in brindle</button>}
    </Menu>
  );
}

/* The numbered section links follow the current scroll position. */
export function Outline({ parts, scrollPane }: {
  parts: SpinePart[]; scrollPane: RefObject<HTMLDivElement | null>;
}) {
  const [current, setCurrent] = useState<string | null>(null);
  useEffect(() => {
    const root = scrollPane.current;
    if (!root) return;
    const read = () => {
      const top = root.getBoundingClientRect().top;
      let at: string | null = null;
      for (const el of root.querySelectorAll<HTMLElement>("[data-spine]")) {
        if (el.getBoundingClientRect().top - top < 140) at = el.dataset.spine ?? null;
      }
      setCurrent(at);
    };
    root.addEventListener("scroll", read);
    return () => root.removeEventListener("scroll", read);
  }, [scrollPane]);
  const row = "flex items-baseline gap-2 rounded-md px-2 py-[3px] text-[12.5px] leading-[1.4] no-underline hover:bg-surface-2 hover:text-ink";
  const go = (id: string) => (e: { preventDefault(): void }) => {
    e.preventDefault();
    show(document.getElementById(id));
  };
  return (
    <nav aria-label="On this page" data-testid="plan-outline" className="w-[224px] shrink-0 overflow-auto pb-6 pl-3.5 pr-2.5 pt-[30px] font-sans max-[900px]:hidden">
      <div className="flex justify-between gap-2 px-2 pb-1.5 text-[10.5px] font-semibold uppercase leading-[1.4] tracking-[0.08em] text-ink-3">
        <span>On this page</span>
      </div>
      <div className="grid">
        {parts.map((p) => (
          <div key={p.section.id} className="contents">
            <a href={`#plan-${p.section.id}`} onClick={go(`plan-${p.section.id}`)} data-testid="outline-section" data-section={p.section.id} aria-current={current === p.section.id}
              className={`${row} text-ink-2 aria-[current=true]:font-medium aria-[current=true]:text-ink`}>
              <span className="w-2.5 flex-none font-mono text-[10.5px] text-ink-3">{p.n}</span>
              {p.section.title}
            </a>
          </div>
        ))}
      </div>
    </nav>
  );
}

/* What a card does with own answers; each resolves to whether the write was saved. */
export interface OwnAnswers {
  add(text: string): Promise<boolean>;
  edit(answer: string, text: string): Promise<boolean>;
  remove(answer: string): Promise<boolean>;
}

const OWN_MAX = 500;      // brindle/plan_answers.py MAX_TEXT
const ownHint = "flex flex-wrap items-center gap-x-1.5 text-[12px] leading-normal text-ink-3";
const ownTag = "rounded-sm px-1.5 text-[11px] font-normal leading-[17px] text-ink-2 shadow-[inset_0_0_0_1px_var(--line-strong)]";
const optionRow = "relative grid grid-cols-[16px_minmax(0,1fr)] gap-x-3 border-t border-line px-4 pb-3 pt-[11px]";

function Mark({ chosen }: { chosen: boolean }) {
  return (
    <span aria-hidden className={`relative mt-[3px] size-[15px] rounded-full ${chosen ? "bg-here" : "shadow-[inset_0_0_0_1.5px_var(--line-strong)]"}`}>
      {chosen && <span className="absolute left-[5px] top-[2.5px] h-2 w-1 rotate-45 border-b-[1.75px] border-r-[1.75px] border-solid border-ink-2" />}
    </span>
  );
}

/* Enter saves an own answer. Escape can close an untouched field or let go of focus. */
function OwnAnswerField({ text, initial, busy, onText, onSave, onCancel, onRemove }: {
  text: string; initial: string; busy: boolean; onText(text: string): void; onSave(text: string): void; onCancel(): void; onRemove?: () => void;
}) {
  const save = (e: FormEvent) => {
    e.preventDefault();
    if (text.trim() && !busy) onSave(text.trim());
  };
  return (
    <form onSubmit={save} data-testid="plan-answer-field"
      className={`${optionRow} bg-here-block`}>
      <Mark chosen />
      <span className="grid min-w-0 gap-1.5">
        <span className="text-sm font-semibold leading-[1.45] text-ink">Your own answer</span>
        <input autoFocus value={text} onChange={(e) => onText(e.target.value)} disabled={busy} maxLength={OWN_MAX} aria-label="Your own answer"
          placeholder="Say what you'd do instead" onKeyDown={(e) => {
            if (e.key === "Escape" && text === initial) {
              e.preventDefault();
              onCancel();
            }
          }}
          className="w-full min-w-0 rounded-none border-0 border-b border-line-strong bg-transparent px-0 py-1 font-sans text-[13.5px] leading-[1.45] text-ink placeholder:text-ink-3 focus:border-ink-2 focus:outline-none" />
        <span className={`${ownHint} gap-3`}>
          <span className="flex-1">Teammates can pick it too.</span>
          {onRemove && <button type="button" className={link} disabled={busy} onClick={onRemove}>Remove</button>}
          <button type="button" className={link} disabled={busy} onClick={onCancel}>Cancel</button>
        </span>
      </span>
    </form>
  );
}

/* A decision's own answers as option rows of their own, each with its author, and the quiet
   "+ Your own answer" under them. Anyone picks one like an option; its author can reword or
   take it back until someone else has picked it. */
function OwnAnswerRows({ decision: d, open, disabled, picked, onPick, nameOf, answers }: {
  decision: PlanDecisionDTO; open: boolean; disabled: boolean; picked: string | null;
  onPick(option: string): void; nameOf?: (who: string) => string; answers?: OwnAnswers;
}) {
  const [draft, setDraft, clearDraft] = usePlanDraft<{ id: string; text: string }>(`answer:${d.id}`);
  const typing = draft?.id; // "new", or the id of the answer being reworded
  const field = { text: draft?.text ?? "", onText: (text: string) => { if (draft) setDraft({ ...draft, text }); }, onCancel: clearDraft };
  const [saving, setSaving] = useState(false);
  const own = d.answers ?? [];
  const editActions = (answer: PlanAnswerDTO) => open && answer.author === "person" && !answer.locked ? answers : undefined;
  const editTarget = own.find((answer) => answer.id === typing);
  const blockedDraft = draft && typing !== "new" && (!editTarget || !editActions(editTarget)) ? draft : null;
  const canStartDraft = !disabled && !blockedDraft;
  const named = (who: string) => (who === "person" ? "You" : nameOf?.(who) ?? personName(who));
  const done = !!picked;
  const run = async (work: () => Promise<boolean>) => {
    setSaving(true);
    const saved = await work();
    setSaving(false);
    if (saved) clearDraft();
  };
  const mine = own.filter((a) => a.author === "person").length;
  return (
    <>
      {own.map((a) => {
        const edit = editActions(a);
        if (typing === a.id && edit) {
          return <OwnAnswerField key={a.id} {...field} initial={a.text} busy={saving || disabled} onSave={(text) => void run(() => edit.edit(a.id, text))}
            onRemove={() => void run(() => edit.remove(a.id))} />;
        }
        const chosen = picked === a.id;
        const voters = d.votes?.[a.id] ?? [];
        const yours = a.author === "person";
        return (
          <label key={a.id} data-testid="plan-answer" data-answer={a.id} data-author={a.author} data-chosen={chosen || undefined}
            className={`${optionRow} transition-colors has-[:focus-visible]:outline-2 has-[:focus-visible]:-outline-offset-2 has-[:focus-visible]:outline-ink-2 ${open ? "cursor-pointer hover:bg-[color-mix(in_srgb,var(--ink)_4%,transparent)]" : ""}`}>
            <input type="radio" name={`decision-${d.id}`} value={a.id} checked={chosen} disabled={!open || disabled} onChange={() => onPick(a.id)} className="absolute m-0 size-px opacity-0" />
            <Mark chosen={chosen} />
            <span className="grid min-w-0 gap-[3px]">
              <span className={`flex flex-wrap items-center gap-[9px] text-sm leading-[1.45] ${done && !chosen ? "font-medium text-ink-3" : done ? "font-semibold text-ink" : "font-medium text-ink"}`}>
                ‘{a.text}’
                {yours && <span className={ownTag}>Your answer</span>}
                {voters.length > 0 && (
                  <span className="ml-auto inline-flex flex-wrap items-center gap-1" data-votes={voters.length} title={`Picked by ${voters.map(named).join(", ")}`}>
                    {voters.map((v) => <Avatar key={v} author={v} who={v === "person" ? "person" : nameOf?.(v) ?? "A teammate"} small />)}
                  </span>
                )}
              </span>
              <span className={ownHint}>
                <Avatar author={a.author} who={yours ? "person" : nameOf?.(a.author) ?? "A teammate"} small />
                <span>{`Written by ${yours ? "you" : named(a.author)}`}</span>
                {edit && (
                  <>
                    <span aria-hidden>·</span>
                    <button type="button" className={link} disabled={!canStartDraft || saving} onClick={(e) => { e.preventDefault(); setDraft({ id: a.id, text: a.text }); }}>Edit</button>
                  </>
                )}
              </span>
            </span>
          </label>
        );
      })}
      {blockedDraft && (
        <div className="grid gap-2 border-t border-line px-4 py-3" data-testid="plan-answer-unsent">
          <p className="m-0 text-xs text-ink-3">This answer can no longer be edited. You can copy your unsent text before discarding the draft to start another answer.</p>
          <textarea aria-label="Unsent answer edit" readOnly value={blockedDraft.text} className="min-h-16 w-full rounded-md border border-line bg-field p-2 text-[13px]" />
          <button type="button" className={`${link} justify-self-start`} onClick={clearDraft}>Discard draft</button>
        </div>
      )}
      {typing === "new" && answers && (
        <OwnAnswerField {...field} initial="" busy={saving || disabled} onSave={(text) => void run(() => answers.add(text))} />
      )}
      {open && answers && typing !== "new" && mine < 5 && own.length < 20 && (
        <div className="border-t border-dashed border-line px-4 py-2.5">
          <button type="button" data-testid="plan-add-answer" disabled={!canStartDraft} onClick={() => setDraft({ id: "new", text: "" })}
            className="inline-flex cursor-pointer items-center gap-2 border-0 bg-transparent p-0 font-sans text-[13px] text-ink-3 hover:text-ink disabled:cursor-not-allowed disabled:opacity-45">
            <span aria-hidden className="grid size-[15px] place-items-center rounded-full font-mono text-[12px] leading-none shadow-[inset_0_0_0_1.5px_var(--line)]">+</span>
            Your own answer
          </button>
        </div>
      )}
    </>
  );
}

/* A decision, where its question comes up: picking an option is the person's answer. A tint marks
   one that still needs them; once picked, the card goes quiet and a tick stays. */
export function DecisionCard({ decision: d, n, of, open, canPick, disabled = false, picked, authorPicked, onPick, onComment, nameOf, answers, approver }: {
  decision: PlanDecisionDTO;
  /* Own answers (brindle/plan_answers.py): add one (it becomes the pick), reword or take back one's own.
     Without it the card offers none; answers already on the card still show and can be picked. */
  answers?: OwnAnswers;
  /* A voter as the card names them ("You", "David"). */
  nameOf?: (who: string) => string;
  n: number;
  of: number;
  /* The plan still takes picks. */
  open: boolean;
  canPick: boolean;
  approver?: string;
  /* No pick for now (a teammate's vote is still being saved). */
  disabled?: boolean;
  /* The option chosen: the person's pick while open, the verdict's after. */
  picked: string | null;
  authorPicked?: boolean;
  onPick(option: string): void;
  onComment?: () => void;
}) {
  const delivery = useQueuedPick(d.id);
  if (delivery && delivery.state !== "unconfirmed") picked = delivery.state === "refused" ? null : delivery.body.option ?? picked;
  const waiting = open && !picked && !authorPicked;
  const needsPick = waiting && canPick;
  const done = !!picked;
  const whoPicked = picksLine(d, nameOf);
  return (
    <section id={`plan-decision-${d.id}`} role="radiogroup" aria-labelledby={`plan-q-${d.id}`} data-testid="plan-decision" data-decision={d.id} data-state={waiting ? "open" : "decided"}
      className={`relative min-w-0 [overflow-wrap:anywhere] mb-1.5 mt-[26px] scroll-mt-16 rounded-md border border-line font-sans transition-colors duration-200 ${needsPick ? "bg-here-block" : ""}`}>
      <div className="flex flex-wrap items-center justify-between gap-3 px-4 pt-3">
        <p className="m-0 text-[11px] font-medium uppercase leading-[1.3] tracking-[0.08em] text-ink-3">{`Decision ${n} of ${of}`}</p>
        {delivery?.state === "refused" ? <span data-state="refused" className="text-xs font-semibold text-ink-2">Not sent</span>
          : delivery ? <DeliveryStatus item={delivery} /> : needsPick ? <span className="inline-flex items-center gap-1.5 text-xs font-medium text-ink"><StateMark mark="waiting" label="Waiting" />Needs your pick</span>
          : waiting ? <span className="text-xs text-ink-3" data-testid="plan-decision-status" data-state="waiting-on-author">Not decided yet · {approver ?? "the author"} picks</span>
          : done || authorPicked ? <Tick>Decided{authorPicked && approver
            ? <span className="font-normal text-ink-3" data-testid="plan-decision-status" data-state="author-chose">· {approver} chose</span>
            : canPick && <span className="font-normal text-ink-3" data-testid="plan-decision-approval" data-approver={approver ?? "you"}>· change it any time before {approver ? `${approver} approves` : "you approve"}</span>}</Tick> : null}
      </div>
      <h3 id={`plan-q-${d.id}`} className="m-0 mt-1 px-4 text-base font-semibold leading-[1.35] tracking-[-0.01em] text-ink">{d.title}</h3>
      {delivery?.state === "refused" && <div data-testid="plan-refusal-details" className="mt-2 grid gap-1 px-4 text-xs text-ink-2">
        <RefusalDetails code={delivery.code} />
      </div>}
      {/* Who picked what, saved as each pick is made: everyone on a shared plan sees the same. */}
      {whoPicked && <p data-testid="plan-picks" className="m-0 mt-1 px-4 text-[12.5px] leading-normal text-ink-3">{whoPicked}</p>}
      <div className="mt-3">
        {d.options.map((o) => {
          const chosen = picked === o.id;
          const pros = o.pros ?? [];
          const cons = o.cons ?? [];
          return (
            <label key={o.id} data-testid="plan-option" data-option={o.id} data-chosen={chosen || undefined}
              className={`relative grid grid-cols-[16px_minmax(0,1fr)] gap-x-3 border-t border-line px-4 pb-3 pt-[11px] transition-colors has-[:focus-visible]:outline-2 has-[:focus-visible]:-outline-offset-2 has-[:focus-visible]:outline-ink-2 ${canPick ? "cursor-pointer hover:bg-[color-mix(in_srgb,var(--ink)_4%,transparent)]" : ""}`}>
              <input type="radio" name={`decision-${d.id}`} value={o.id} checked={chosen} disabled={!canPick || disabled} onChange={() => onPick(o.id)} className="absolute m-0 size-px opacity-0" />
              <span aria-hidden className={`relative mt-[3px] size-[15px] rounded-full ${delivery?.state === "refused" && delivery.body.option === o.id ? "border border-dashed border-line-strong" : chosen ? "bg-here" : "shadow-[inset_0_0_0_1.5px_var(--line-strong)]"}`}>
                {chosen && <span className="absolute left-[5px] top-[2.5px] h-2 w-1 rotate-45 border-b-[1.75px] border-r-[1.75px] border-solid border-ink-2" />}
              </span>
              <span className="min-w-0">
                <span className={`flex flex-wrap items-center gap-[9px] text-sm leading-[1.45] ${done && !chosen ? "font-medium text-ink-3" : done ? "font-semibold text-ink" : "font-medium text-ink"}`}>
                  {o.label}
                  {d.mine === o.id && <span className="rounded-sm px-1.5 text-[11px] font-normal leading-[17px] text-ink-2 shadow-[inset_0_0_0_1px_var(--line-strong)]" data-testid="plan-recommended">Recommended</span>}
                  {/* A shared doc's votes: who picked this option. */}
                  {(d.votes?.[o.id]?.length ?? 0) > 0 && (
                    <span className="ml-auto inline-flex flex-wrap items-center gap-1" data-votes={d.votes![o.id].length} title={`Voted for by ${d.votes![o.id].map((who) => who === "person" ? "You" : nameOf?.(who) ?? "A teammate").join(", ")}`}>
                      {d.votes![o.id].map((v) => <Avatar key={v} author={v} who={v === "person" ? "person" : nameOf?.(v) ?? "A teammate"} small />)}
                    </span>
                  )}
                </span>
                {(pros.length > 0 || cons.length > 0 || o.detail) && (
                  <span className={`mt-[3px] grid gap-px text-[13px] leading-normal ${done && !chosen ? "text-ink-3" : "text-ink-2"}`}>
                    {pros.map((p, i) => <span key={`p${i}`} className="grid grid-cols-[12px_minmax(0,1fr)] gap-1"><span aria-hidden className="font-mono text-ink-3">+</span>{p}</span>)}
                    {cons.map((c, i) => <span key={`c${i}`} className="grid grid-cols-[12px_minmax(0,1fr)] gap-1"><span aria-hidden className="font-mono text-ink-3">−</span>{c}</span>)}
                    {!pros.length && !cons.length && o.detail && <span>{o.detail}</span>}
                  </span>
                )}
              </span>
            </label>
          );
        })}
        <OwnAnswerRows decision={d} open={canPick} disabled={disabled} picked={picked} onPick={onPick} nameOf={nameOf} answers={answers} />
      </div>
      {(d.challenge || onComment) && (
        <div className="flex items-baseline justify-between gap-4 border-t border-line px-4 pb-[11px] pt-2.5">
          <p className="m-0 text-[12.5px] leading-normal text-ink-3">
            {d.challenge && (d.mine ? <><b className="font-medium text-ink-2">The case against the recommendation:</b> {d.challenge}</> : d.challenge)}
          </p>
          {onComment && <button type="button" className={`${link} flex-none whitespace-nowrap`} onClick={onComment}>Comment</button>}
        </div>
      )}
    </section>
  );
}

/* The author of a note or reply. */
function Who({ who, author, supervisor = false, children }: { who: string; author: string; supervisor?: boolean; children?: ReactNode }) {
  const name = supervisor ? "brindle" : personName(who);
  return (
    <div className="flex min-w-0 items-center gap-[7px] text-xs text-ink-3" data-author={supervisor ? "brindle" : undefined}>
      {supervisor ? <BrindleAvatar /> : <Avatar who={who} author={author} />}
      <b title={name} className="min-w-0 truncate font-medium text-ink">{name}</b>
      {children}
    </div>
  );
}

/* A comment or suggestion in the margin beside its text. Neutral until it is followed. */
/* `canAccept`: false on a frozen version, whose text a suggestion can't change until a new draft. */
export function MarginNote({ thread: t, busy, canJudge, canAccept = true, canReply, canResolve, actions, lit, request, supervisorReplying }: {
  thread: PlanThreadDTO; busy: boolean; canJudge: boolean; canAccept?: boolean; canReply: boolean; canResolve: boolean; actions: ThreadActions; lit: boolean;
  request?: boolean; supervisorReplying?: boolean;
}) {
  const { draft, text, picked, setText, clearDraft } = useReplyDraft(t.id);
  const [replying, setReplying] = useState(!!text);
  const setHovered = useContext(SetHoveredThread);
  const suggestion = t.kind === "suggestion";
  const seesReplies = useContext(Mentions).repliesReach && brindleSeesReplies(t);
  const send = async (e: FormEvent) => {
    e.preventDefault();
    if (!draft?.text.trim() || !(await actions.reply(t.id, draft))) return;
    clearDraft();
    setReplying(false);
  };
  return (
    <div className={`grid min-w-0 [overflow-wrap:anywhere] gap-[5px] border-l pb-0.5 pl-[13px] pt-px font-sans text-[12.5px] leading-normal text-ink-2 border-line-strong ${lit ? "bg-here-block" : ""}`}
      data-testid={`thread-${t.id}`} data-status={t.status} data-kind={t.kind} data-question={t.question || undefined} data-request={request || undefined} aria-label={suggestion ? "Suggestion" : "Comment thread"} role="note"
      onMouseEnter={() => setHovered?.(t.id)} onMouseLeave={() => setHovered?.(null)}>
      <Who who={t.author_name ?? (t.author.startsWith("teammate:") ? "A teammate" : t.author)} author={t.author} supervisor={isBrindleAuthor(t)}><span>{suggestion ? `suggests · ${ago(t.at)}` : ago(t.at)}</span></Who>
      {request && <p className="mx-0 my-px pl-[25px] text-xs text-ink">Requested changes</p>}
      {suggestion && (
        <div className="ml-[25px] whitespace-pre-wrap break-words rounded-sm bg-surface-2 px-2 py-[5px] font-serif text-[13.5px] leading-normal" data-testid="suggestion-change">
          <NoteText id={t.id}>{t.before && <del className="text-fail decoration-1">{t.before}</del>}
          {t.before && t.after && " → "}
          {t.after && <ins className="border-b border-pass text-pass no-underline">{t.after}</ins>}</NoteText>
        </div>
      )}
      {t.text && <p className="m-0 whitespace-pre-wrap break-words pl-[25px]"><NoteText id={t.id}><MentionText text={t.text} /></NoteText></p>}
      <NoteStatus id={t.id} />
      {t.anchor.state === "detached" && <p className="m-0 pl-[25px] text-ink-3">That text has since changed.</p>}
      {t.replies?.map((r) => (
        <div key={r.id} className="contents" data-from-supervisor={r.from_supervisor || undefined}>
          <Who who={r.author_name ?? (r.author.startsWith("teammate:") ? "A teammate" : r.author)} author={r.author} supervisor={isBrindleAuthor(r)}><span>{ago(r.at)}</span></Who>
          <p className="m-0 whitespace-pre-wrap break-words pl-[25px]"><NoteText id={r.id} parent={t.id}><ThreadReplyText text={r.text} /></NoteText></p>
          <NoteStatus id={r.id} parent={t.id} />
        </div>
      ))}
      {supervisorReplying && <SupervisorReplying />}
      <PendingReplies thread={t.id} />
      {canReply && replying && (
        <form className="flex items-center gap-2 pl-[25px]" onSubmit={(e) => void send(e)}>
          <MentionBox reply wrapClass="min-w-0 flex-1" className={`${field} w-full text-[12.5px]`} label="Reply" placeholder="Reply…" autoFocus value={text} picked={picked} onText={setText} />
          <button type="submit" className={`${button} text-xs`} disabled={busy || !text.trim()}>Send</button>
        </form>
      )}
      {suggestion && canJudge ? (
        <div className="flex gap-1.5 pl-4 pt-0.5">
          {canAccept && <button type="button" className={`${button} px-[9px] text-xs`} disabled={busy || t.anchor.state === "detached"} onClick={() => void actions.accept(t.id)}>Accept</button>}
          <button type="button" className={`${quiet} px-[9px] text-xs`} disabled={busy} onClick={() => void actions.reject(t.id)}>Reject</button>
        </div>
      ) : (
        <div className="flex items-center gap-3 pl-[25px] pt-0.5">
          {canReply && <button type="button" className={link} onClick={() => setReplying((r) => !r)}>Reply</button>}
          {!suggestion && canResolve && <button type="button" className={link} disabled={busy} onClick={() => void actions.resolve(t.id, true)}>Resolve</button>}
          {canReply && seesReplies && <BrindleSeesReplies />}
        </div>
      )}
    </div>
  );
}

function ResolvedNote({ thread: t, resolver, reopen, busy }: {
  thread: PlanThreadDTO; resolver?: string; reopen?: () => void; busy: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const at = ago(t.resolved_at);
  return (
    <div className="grid min-w-0 gap-1 border-l border-line pl-[13px] [overflow-wrap:anywhere]"
      role="note" aria-label="Resolved comment thread" data-testid={`thread-${t.id}`} data-status={t.status}>
      <button type="button" aria-expanded={expanded} className={`${link} text-left`} onClick={() => setExpanded(!expanded)}>
        <span aria-hidden>✓ </span>{resolver ? <>Resolved by <span>{resolver}</span></> : "Resolved"}{at && ` · ${at}`}
      </button>
      {expanded ? (
        <>
          {t.anchor.quote && <blockquote className="m-0 border-l-2 border-line-strong pl-2 font-serif italic">“{t.anchor.quote}”</blockquote>}
          {[t, ...(t.replies ?? [])].map((r) => (
            <div key={r.id} className="contents">
              <Who who={r.author_name ?? (r.author.startsWith("teammate:") ? "A teammate" : r.author)} author={r.author} supervisor={isBrindleAuthor(r)}><span>{ago(r.at)}</span></Who>
              <p className="m-0 whitespace-pre-wrap pl-[25px]"><ThreadReplyText text={r.text} /></p>
            </div>
          ))}
          {reopen && <button type="button" className={`${link} ml-[25px] justify-self-start`} disabled={busy} onClick={reopen}>Reopen</button>}
        </>
      ) : <p className="m-0 truncate pl-4"><MentionText text={t.text} /></p>}
    </div>
  );
}

export function ResolvedMarginNotes({ threads, resolverOf, canReopen, onReopen, busy }: {
  threads: PlanThreadDTO[]; resolverOf(thread: PlanThreadDTO): string | undefined;
  canReopen(thread: PlanThreadDTO): boolean; onReopen(thread: number): void; busy: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  return (
    <div className="grid gap-2.5 font-sans text-[12.5px] leading-normal text-ink-3">
      <button type="button" aria-expanded={expanded} className={`${link} border-l border-line pl-[13px] text-left`} onClick={() => setExpanded(!expanded)}>
        <span aria-hidden className={`mr-2 inline-block ${expanded ? "" : "-rotate-90"}`}>⌄</span>{threads.length} resolved
      </button>
      {expanded && threads.map((thread) => (
        <ResolvedNote key={thread.id} thread={thread} resolver={resolverOf(thread)}
          reopen={canReopen(thread) ? () => onReopen(thread.id) : undefined} busy={busy} />
      ))}
    </div>
  );
}

const HoveredThread = createContext<number | null>(null);
const SetHoveredThread = createContext<((id: number | null) => void) | null>(null);

export const SectionText = memo(function SectionText({ section, body, marks, layout, approver, onOpen }: {
  section: string; body: string; marks: Mark[]; layout?: DocLayout; approver?: string; onOpen?(section: string): void;
}) {
  const hovered = useContext(HoveredThread);
  const shown = hovered === null ? marks : marks.map((mark) => {
    if (mark.thread !== hovered) return mark;
    return mark.quiet ? { ...mark, hovered: true } : { ...mark, lit: true };
  });
  return (
    // A click a link in the text took (DocText.tsx) isn't also one on the section.
    <div data-section={section} className="grid gap-2.5" onClick={onOpen && ((e) => { if (!e.defaultPrevented) onOpen(section); })}>
      <DocText body={body} marks={shown} layout={layout} approver={approver} />
    </div>
  );
}, (a, b) => a.section === b.section && a.body === b.body && a.layout === b.layout && a.approver === b.approver && a.onOpen === b.onOpen && sameMarks(a.marks, b.marks));

/* The thread pointed at, shared by its note, its words and the connector between them. */
export function ThreadHover({ children }: { children: ReactNode }) {
  const [hovered, setHovered] = useState<number | null>(null);
  return <SetHoveredThread.Provider value={setHovered}><HoveredThread.Provider value={hovered}>{children}</HoveredThread.Provider></SetHoveredThread.Provider>;
}

/* A note in the planning doc's margin: what it sits beside in the page (a CSS selector), and,
   for a thread, its id. `words` says the anchor is commented words, which the connector runs
   along; `lit` keeps the connector drawn (the thread followed, or the comment being written). */
export interface MarginItem {
  key: string;
  anchor: string;
  node: ReactNode;
  thread?: number;
  words?: boolean;
  lit?: boolean;
}

const sameTops = (a: Record<string, number>, b: Record<string, number>) => {
  const keys = Object.keys(a);
  return keys.length === Object.keys(b).length && keys.every((k) => Math.abs(a[k] - (b[k] ?? NaN)) < 0.5);
};
const rectsOf = (el: Element) => {
  const rects = [...el.getClientRects()];
  return rects.length ? rects : [el.getBoundingClientRect()];
};

/* The page's right margin (design: plan-owner-polish): each note level with what it is on, one that
   would overlap the note above moved down under it. A faint dotted line ties the followed, written
   or pointed-at thread to its words, stepping down (or up) the gap where the note has moved away
   from them. A code block or table in the page with no note beside it runs on into this margin
   (data-wide, with the run in --margin-run on the page). */
export function MarginNotes({ page, items, reveal, onRevealed, className = "" }: {
  page: RefObject<HTMLElement | null>; items: MarginItem[]; className?: string;
  /* A note to bring into view once it is placed (a comment started while the margin was hidden). */
  reveal?: string; onRevealed?(): void;
}) {
  const box = useRef<HTMLDivElement>(null);
  const hovered = useContext(HoveredThread);
  const setHovered = useContext(SetHoveredThread);
  const [tops, setTops] = useState<Record<string, number>>({});
  const [end, setEnd] = useState(0);
  const [lines, setLines] = useState<{ key: string; d: string }[]>([]);
  useLayoutEffect(() => {
    const host = page.current;
    const column = box.current;
    if (!host || !column) return;
    const place = () => {
      const { top: origin, left } = column.getBoundingClientRect();
      const notes = new Map([...column.children].flatMap((el) => (el instanceof HTMLElement && el.dataset.note ? [[el.dataset.note, el] as const] : [])));
      const found = items.map((item, i) => {
        const at = host.querySelector(item.anchor);
        return { item, i, at, top: at ? at.getBoundingClientRect().top - origin : null };
      });
      // In reading order, as the page has them; one whose anchor isn't drawn keeps its place in the list.
      const order = [...found].sort((a, b) => (a.top ?? Number.MAX_VALUE) - (b.top ?? Number.MAX_VALUE) || a.i - b.i);
      const next: Record<string, number> = {};
      const tall: Record<string, number> = {};
      let floor = 0;
      for (const { item, top } of order) {
        next[item.key] = Math.max(top ?? floor, floor);
        tall[item.key] = notes.get(item.key)?.offsetHeight ?? 0;
        floor = next[item.key] + tall[item.key] + 16;
      }
      setTops((now) => (sameTops(now, next) ? now : next));
      setEnd(floor);
      // A block that may run wide does so only while no note is beside it.
      const pageBox = host.getBoundingClientRect();
      const gap = left - pageBox.right;
      host.style.setProperty("--margin-run", `${Math.max(0, column.getBoundingClientRect().right - pageBox.right)}px`);
      for (const block of host.querySelectorAll<HTMLElement>("[data-widens]")) {
        const at = block.getBoundingClientRect();
        const beside = items.some(({ key }) => next[key] < at.bottom - origin + 12 && next[key] + tall[key] > at.top - origin - 12);
        block.toggleAttribute("data-wide", !beside);
      }
      // The connector: along the underline of the words' first line to the gap, then down (or up)
      // the gap to the note, where the note has moved away from its words.
      const mid = -Math.round(gap / 2) + 0.5;
      const drawn = found.filter(({ item, at }) => at && item.words && (item.lit || (item.thread !== undefined && item.thread === hovered))).flatMap(({ item }) => {
        const rects = [...host.querySelectorAll(item.anchor)].flatMap(rectsOf);
        if (!rects.length) return [];
        const first = rects.filter((r) => Math.abs(r.top - rects[0].top) < 4);
        const x = Math.max(...first.map((r) => r.right)) - left;
        const y = Math.round(rects[0].bottom - origin) - 0.5;
        const top = next[item.key];
        const to = Math.round(Math.min(Math.max(y, top + 11), top + Math.max(11, tall[item.key] - 6))) - 0.5;
        const r = Math.min(5, Math.abs(to - y) / 2);
        const s = Math.sign(to - y);
        return [{ key: item.key, d: r < 0.5 ? `M${x} ${y}H0` : `M${x} ${y}H${mid - r}Q${mid} ${y} ${mid} ${y + s * r}V${to - s * r}Q${mid} ${to} ${mid + r} ${to}H0` }];
      });
      setLines((now) => (JSON.stringify(now) === JSON.stringify(drawn) ? now : drawn));
    };
    place();
    // Placed on the render before this one: its top is where it reads now.
    if (reveal && reveal in tops) {
      column.querySelector<HTMLElement>(`[data-note=${JSON.stringify(reveal)}]`)?.scrollIntoView?.({ block: "nearest" });
      onRevealed?.();
    }
    if (typeof ResizeObserver === "undefined") return;
    const watch = new ResizeObserver(place);
    watch.observe(host);
    for (const note of column.children) watch.observe(note);
    return () => watch.disconnect();
  });
  // Pointing at commented words shows the way to their note, as pointing at the note does.
  useEffect(() => {
    const host = page.current;
    if (!host || !setHovered) return;
    const over = (e: MouseEvent) => {
      const at = (e.target as Element).closest?.<HTMLElement>("[data-thread]");
      if (at?.dataset.thread) setHovered(Number(at.dataset.thread));
    };
    const out = (e: MouseEvent) => { if ((e.target as Element).closest?.("[data-thread]")) setHovered(null); };
    host.addEventListener("mouseover", over);
    host.addEventListener("mouseout", out);
    return () => { host.removeEventListener("mouseover", over); host.removeEventListener("mouseout", out); };
  }, [page, setHovered]);
  return (
    <div ref={box} className={`relative ${className}`} style={{ minHeight: end }} data-testid="plan-margin" aria-label="Comments" role="complementary">
      <svg aria-hidden width="1" height="1" className="pointer-events-none absolute left-0 top-0 overflow-visible" data-testid="comment-connectors">
        {lines.map((l) => <path key={l.key} d={l.d} data-for={l.key} fill="none" strokeWidth="1" strokeDasharray="1 3" strokeLinecap="round" className="stroke-line-strong opacity-70" />)}
      </svg>
      {items.map((item) => (
        <aside key={item.key} data-note={item.key} data-anchor={item.anchor} data-placed={item.key in tops || undefined} className="absolute inset-x-0"
          style={{ top: tops[item.key] ?? 0, visibility: item.key in tops ? undefined : "hidden" }}>{item.node}</aside>
      ))}
    </div>
  );
}

/* Anchor review notes in the reading flow immediately after the paragraph they discuss. */
export function Annotated({ children, notes, className = "" }: {
  children: ReactNode; notes: { key: string; anchor: string | null; offset?: number | null; node: ReactNode }[]; content?: string; className?: string;
}) {
  const box = useRef<HTMLDivElement>(null);
  const [hovered, setHovered] = useState<number | null>(null);
  const [targets, setTargets] = useState<Map<string, HTMLElement>>(new Map());
  const hosts = useRef(new Map<Element, HTMLElement>());
  useLayoutEffect(() => {
    const next = new Map<string, HTMLElement>();
    const used = new Set<Element>();
    for (const { key, anchor } of notes) {
      const paragraph = anchor && box.current?.querySelector(anchor)?.closest("p, ul, ol, pre, blockquote, table");
      if (!paragraph) continue;
      used.add(paragraph);
      let host = hosts.current.get(paragraph);
      if (!host) {
        host = document.createElement("div");
        paragraph.after(host);
        hosts.current.set(paragraph, host);
      }
      next.set(key, host);
    }
    for (const [paragraph, host] of hosts.current) {
      if (!used.has(paragraph)) { host.remove(); hosts.current.delete(paragraph); }
    }
    if (next.size !== targets.size || [...next].some(([key, host]) => targets.get(key) !== host)) setTargets(next);
  });
  return <div className={className}>
    <div ref={box}><HoveredThread.Provider value={hovered}>{children}</HoveredThread.Provider></div>
    <SetHoveredThread.Provider value={setHovered}>{notes.map(note => {
      const element = <aside key={note.key} className="my-2">{note.node}</aside>;
      const target = targets.get(note.key);
      return target ? createPortal(element, target, note.key) : element;
    })}</SetHoveredThread.Provider>
  </div>;
}
