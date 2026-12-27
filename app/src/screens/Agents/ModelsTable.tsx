/* The Models table: per job size and for reviews, what runs a new task, why,
   and the rule the person set for it (Always use, if busy, Avoid). */

import { Fragment, useEffect, useRef, useState, type ReactNode } from "react";
import { useTopEffect } from "../../lib/inFront";
import type { RoutingPickDTO, RoutingRule } from "../../api/schema";
import { button, card, field, h2, main, notice as alert, panel, quiet } from "../../components/ui";
import { KIND_INFO, SIZES, type Choice } from "./agents";
import { ChoiceName, CostTag, modelLabel, withLinks } from "./shared";

export const TASKS = ([...SIZES, "reviewer"] as const).map((key) => ({ key, ...KIND_INFO[key] }));

/* The engine ends a skip's reason with the profile it skipped. */
export const skipReason = (reason: string): string => reason.replace(/, skipped \S+$/, "");
export const avoided = (reason: string): boolean => reason.startsWith("Avoid rule");

/* One size's row, worked out by the page from GET /v1/routing. */
export interface ModelRow {
  size: string;
  pick: RoutingPickDTO;
  /* The models a rule for this size may name: those that can run here now. */
  choices: Choice[];
  /* The models an agent is pinned to for this size, with the agent. */
  pins: Map<string, string>;
}

const list = (v: string[] | null | undefined): string[] => v ?? [];
const ruleKind = (rule: RoutingRule): "none" | "always" | "avoid" => (rule.always ? "always" : list(rule.avoid).length > 0 ? "avoid" : "none");

const backups = (rule: RoutingRule): string[] => (rule.if_busy ? [rule.if_busy, ...list(rule.then)] : []);

/* What the toast says was saved. */
export function ruleSummary(rule: RoutingRule, info: (id: string) => Choice): string {
  const kind = ruleKind(rule);
  if (kind === "always") return `always ${info(rule.always!).label}`;
  const n = list(rule.avoid).length;
  return kind === "avoid" ? `avoid ${n} model${n > 1 ? "s" : ""}` : "no rule";
}

function RuleText({ rule, info }: { rule: RoutingRule; info(id: string): Choice }) {
  const kind = ruleKind(rule);
  if (kind === "always")
    return (
      <>
        <b className="font-semibold">Always</b> {modelLabel(info(rule.always!))}
        {backups(rule).map((id) => `, then ${modelLabel(info(id))}`).join("")}
      </>
    );
  if (kind === "avoid")
    return (
      <>
        <b className="font-semibold">Avoid</b> {list(rule.avoid).map((id) => modelLabel(info(id))).join(", ")}
      </>
    );
  return <span className="text-ink-3">None</span>;
}

const SOURCE: Record<string, { text: string; tone: string }> = {
  rule: { text: "Your rule", tone: "text-ink-2" },
  saving: { text: "Saving quota", tone: "text-ink" },
  learned: { text: "Automatic", tone: "text-ink-3" },
  table: { text: "Automatic", tone: "text-ink-3" },
};

/* The line under a pick: what happens to the person's preference, or when this one is busy. */
function why({ pick }: ModelRow, info: (id: string) => Choice): string {
  const { rule } = pick;
  const lost = rule.always ? pick.skipped.find((s) => s.model === rule.always) : undefined;
  const then = !pick.pick
    ? "Brindle will resume automatically when a model is available"
    : rule.always && pick.pick !== rule.always && !backups(rule).includes(pick.pick)
      ? "Automatic fallback"
      : pick.fallback
        ? `If busy, ${modelLabel(info(pick.fallback))}`
        : "Brindle will wait if busy";
  return [lost && skipReason(lost.reason), then].filter(Boolean).join(" · ");
}

/* The models routing passed over. One of a provider this machine doesn't have
   is left out unless the rule asks for it, and with one provider so is a
   rule's backup. */
function Skipped({ pick, info, singleProvider }: { pick: RoutingPickDTO; info(id: string): Choice; singleProvider: boolean }) {
  const shown = pick.skipped.filter(
    (s) => !(singleProvider && backups(pick.rule).includes(s.model)) && (info(s.model).blocker !== "not_installed" || s.model === pick.rule.always),
  );
  if (shown.length === 0) return null;
  return (
    <details className="text-xs text-ink-3">
      <summary className="cursor-pointer">{shown.length} skipped</summary>
      {shown.map((s) => (
        <div key={s.model} data-skipped={s.model}>
          {modelLabel(info(s.model))} · {avoided(s.reason) ? "Avoid rule" : skipReason(s.reason)}
        </div>
      ))}
    </details>
  );
}

type Mode = "none" | "always" | "avoid";

function RulePopover({ name, row, info, onSave, onClose }: {
  name: string;
  row: ModelRow;
  info(id: string): Choice;
  /* Resolves to what stopped it, or null once saved. */
  onSave(rule: RoutingRule, base: RoutingRule): Promise<string | null>;
  onClose(): void;
}) {
  const { size, pick, pins } = row;
  const { rule } = pick;
  /* The rule this popover's choices started from, whatever a reload shows since. */
  const [base] = useState(rule);
  const ids = row.choices.map((c) => c.id);
  const [mode, setMode] = useState<Mode>(ruleKind(rule));
  const [primary, setPrimary] = useState(rule.always ?? ids[0] ?? "");
  const [backup, setBackup] = useState(rule.if_busy ?? "");
  const [avoid, setAvoid] = useState<string[]>(list(rule.avoid));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => box.current?.querySelector<HTMLInputElement>("input[type=radio]:checked")?.focus(), []);

  const left = ids.filter((id) => !avoid.includes(id));
  const invalid = mode === "avoid" && (avoid.some((id) => pins.has(id)) || left.length === 0);

  /* The rule's later backups stay behind the one chosen here. */
  const rest = list(rule.then).filter((id) => id !== primary && id !== backup);

  const save = async () => {
    const next: RoutingRule =
      mode === "always" && primary
        ? { always: primary, ...(backup && backup !== primary ? { if_busy: backup, ...(rest.length > 0 ? { then: rest } : {}) } : {}) }
        : mode === "avoid" && avoid.length > 0
          ? { avoid }
          : {};
    setBusy(true);
    setError(null);
    const failed = await onSave(next, base);
    setBusy(false);
    if (failed) setError(failed);
    else onClose();
  };

  const radio = (value: Mode, disabled = false) => (
    <input type="radio" name={`rule-${size}`} className="mt-1" checked={mode === value} disabled={disabled} onChange={() => setMode(value)} />
  );
  const options = (selected: string) =>
    [...ids, ...(selected && !ids.includes(selected) ? [selected] : [])].map((id) => {
      const c = info(id);
      return (
        <option key={id} value={id} disabled={!ids.includes(id)}>
          {c.label}
          {ids.includes(id) ? "" : " (unavailable)"}
          {c.effort ? ` · ${c.effort}` : ""}
        </option>
      );
    });

  return (
    <div
      ref={box}
      role="dialog"
      aria-label={`${name} task rule`}
      className={`${panel} absolute right-0 top-full z-20 mt-1.5 flex w-[min(360px,calc(100vw-16px))] flex-col gap-s1 p-s2 text-left text-sm shadow-lg`}
    >
      <h3 className="font-semibold">{name} tasks</h3>
      <label className="flex gap-2">
        {radio("none")}
        <span>
          <b className="font-medium">No rule</b>
          <span className="block text-xs text-ink-3">Brindle chooses from eligible models.</span>
        </span>
      </label>
      <label className="flex gap-2">
        {radio("always", ids.length === 0 && !rule.always)}
        <b className="font-medium">Always use</b>
      </label>
      <div className="flex flex-col gap-1 pl-[22px]">
        <select
          className={field}
          aria-label="Primary model"
          value={primary}
          onClick={() => setMode("always")}
          onChange={(e) => {
            setMode("always");
            setPrimary(e.target.value);
          }}
        >
          {options(primary)}
        </select>
        <span className="text-xs text-ink-3">if busy</span>
        <select
          className={field}
          aria-label="Backup model"
          value={backup}
          onClick={() => setMode("always")}
          onChange={(e) => {
            setMode("always");
            setBackup(e.target.value);
          }}
        >
          <option value="">Brindle chooses</option>
          {options(backup)}
        </select>
        {backup && backup !== primary && rest.length > 0 && <span className="text-xs text-ink-3" data-testid="more-backups">then {rest.map((id) => modelLabel(info(id))).join(", then ")}</span>}
      </div>
      <label className="flex gap-2">
        {radio("avoid", ids.length === 0 && list(rule.avoid).length === 0)}
        <span>
          <b className="font-medium">Avoid</b> <span className="text-xs text-ink-3">brindle chooses from the rest</span>
        </span>
      </label>
      <div className="flex max-h-48 flex-col gap-0.5 overflow-y-auto pl-[22px]">
        {[...new Set([...ids, ...list(rule.avoid)])].map((id) => {
          const checked = avoid.includes(id);
          const reason = pins.has(id) ? `Pinned by ${pins.get(id)}` : left.length === 1 && left[0] === id ? "Keep one available model" : "";
          const disabled = !checked && !!reason;
          return (
            <label key={id} className={`flex items-baseline gap-2 ${disabled ? "text-ink-3" : ""}`} data-avoid={id}>
              <input
                type="checkbox"
                checked={checked}
                disabled={disabled}
                aria-describedby={disabled ? `avoid-${size}-${id}` : undefined}
                onChange={() => {
                  setMode("avoid");
                  setAvoid(checked ? avoid.filter((x) => x !== id) : [...avoid, id]);
                }}
              />
              <span>
                {modelLabel(info(id))}
                {!ids.includes(id) && " (unavailable)"}
              </span>
              {disabled && (
                <span id={`avoid-${size}-${id}`} className="text-xs" data-reason={pins.has(id) ? "pinned" : "last"}>
                  · {reason}
                </span>
              )}
            </label>
          );
        })}
      </div>
      <div role="status" className="text-xs text-fail">
        {invalid ? "Keep an available model and leave pinned models allowed." : ""}
      </div>
      {error && (
        <p role="alert" className={alert}>
          Could not save: {withLinks(error)}
        </p>
      )}
      <div className="flex justify-end gap-s1">
        <button type="button" className={quiet} onClick={onClose}>
          Cancel
        </button>
        <button type="button" className={main} disabled={invalid || busy} onClick={() => void save()}>
          Save
        </button>
      </div>
    </div>
  );
}

/* The row's button and the popover it opens: Escape or a click outside closes it. */
function RuleButton({ name, row, info, disabled, onSave }: {
  name: string;
  row: ModelRow;
  info(id: string): Choice;
  disabled: boolean;
  onSave(rule: RoutingRule, base: RoutingRule): Promise<string | null>;
}) {
  const [open, setOpen] = useState(false);
  const wrap = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const close = () => {
    setOpen(false);
    trigger.current?.focus();
  };
  useTopEffect(() => {
    if (!open) return;
    const outside = (e: MouseEvent) => {
      if (!wrap.current?.contains(e.target as Node)) setOpen(false);
    };
    // On the document: focus can have left the popover (a click on its own blank space).
    const escape = (e: KeyboardEvent) => {
      if (e.key === "Escape") close();
    };
    document.addEventListener("mousedown", outside);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("mousedown", outside);
      document.removeEventListener("keydown", escape);
    };
  }, [open]);
  const has = ruleKind(row.pick.rule) !== "none";
  return (
    <div ref={wrap} className="relative inline-block">
      <button
        ref={trigger}
        type="button"
        className={button}
        aria-haspopup="dialog"
        aria-expanded={open}
        aria-label={`${has ? "Edit" : "Add"} rule for ${name}`}
        disabled={disabled || (!has && row.choices.length === 0)}
        onClick={() => setOpen(!open)}
      >
        {has ? "Edit rule" : "Add rule"}
      </button>
      {open && <RulePopover name={name} row={row} info={info} onSave={onSave} onClose={close} />}
    </div>
  );
}

export function ModelsTable({ rows, info, frozen, singleProvider, onSave, feedback }: {
  rows: ModelRow[];
  info(id: string): Choice;
  /* The org's policy can't be read: nothing may change. */
  frozen: boolean;
  singleProvider: boolean;
  onSave(size: string, rule: RoutingRule, base: RoutingRule): Promise<string | null>;
  /* What goes under a size's row: its preference issue, or how that was resolved. */
  feedback(size: string): ReactNode;
}) {
  return (
    <section className={`${card} pt-3.5`} aria-labelledby="models-title">
      <h2 id="models-title" className={h2}>
        Models
      </h2>
      <p className="pb-s1 text-sm text-ink-2">Models for new tasks. More $ signs mean higher estimated cost.</p>
      <table className="w-full border-collapse text-left text-[13px]">
        <thead>
          <tr className="text-xs font-medium uppercase tracking-wider text-ink-3">
            <th className="w-[13rem] py-1 font-medium">Task size</th>
            <th className="py-1 font-medium">Model</th>
            <th className="py-1 font-medium max-sm:hidden">Rule</th>
            <th>
              <span className="sr-only">Change rule</span>
            </th>
          </tr>
        </thead>
        <tbody>
          {TASKS.map((t) => {
            const row = rows.find((r) => r.size === t.key);
            if (!row) return null;
            const { pick } = row;
            const source = SOURCE[pick.source];
            const under = feedback(t.key);
            return (
              <Fragment key={t.key}>
                <tr className="border-t border-line align-top" data-testid={`size-${t.key}`}>
                  <td className="py-2.5 pr-s2">
                    <b className="block text-sm font-semibold">{t.name}</b>
                    <span className="text-xs text-ink-2">{t.blurb}</span>
                  </td>
                  <td className="py-2.5 pr-s2">
                    <div className="flex flex-wrap items-center gap-1.5 text-sm" data-pick={pick.pick ?? ""} data-source={pick.pick ? pick.source : "waiting"}>
                      {pick.pick ? (
                        <>
                          <ChoiceName c={info(pick.pick)} />
                          <CostTag cost={info(pick.pick).cost} />
                          {source && <span className={`text-xs font-medium ${source.tone}`}>{source.text}</span>}
                        </>
                      ) : (
                        "Waiting"
                      )}
                    </div>
                    <div className="text-xs text-ink-3" data-fallback={pick.fallback ?? ""}>{why(row, info)}</div>
                    <Skipped pick={pick} info={info} singleProvider={singleProvider} />
                  </td>
                  <td className="py-2.5 pr-s2 max-sm:hidden" data-rule={ruleKind(pick.rule)}>
                    <RuleText rule={pick.rule} info={info} />
                  </td>
                  <td className="py-2.5 text-right">
                    <RuleButton name={t.name} row={row} info={info} disabled={frozen} onSave={(rule, base) => onSave(t.key, rule, base)} />
                  </td>
                </tr>
                {under && (
                  <tr>
                    <td colSpan={4} className="pb-2.5">
                      {under}
                    </td>
                  </tr>
                )}
              </Fragment>
            );
          })}
        </tbody>
      </table>
    </section>
  );
}
