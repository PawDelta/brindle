import { useState } from "react";
import type { DaemonClient } from "../../api/client";
import { ChevronDownIcon, ChevronRightIcon } from "../../components/icons";
import { SearchGlyph } from "../icons";
import { CARD } from "../parts";
import { MediaStoreBoundary } from "../ScreenState";
import { BrandAvatar, Tabs } from "./parts";
import type { AutomationAccount, AutomationData, AutomationRule, RuleState } from "./types";
import { useMediaAutomation } from "./useMediaData";

/* Automation: everything the person has allowed without asking, one rule to a line, each with its own switch.
   Turning one off puts it back to asking each time; nothing else changes. */

type Filter = "all" | RuleState;

const STATUS: Record<RuleState, string> = { on: "On", asking: "Asking again", off: "Off" };
const DOT: Record<RuleState, string> = { on: "bg-pass", asking: "bg-sap", off: "border border-ink-3" };
const COLUMNS = "grid grid-cols-[minmax(0,1fr)_44px] items-center gap-x-s2 min-[900px]:grid-cols-[minmax(0,1.4fr)_minmax(0,1fr)_72px_120px_44px]";

function Switch({ label, on, disabled, onChange }: { label: string; on: boolean; disabled?: boolean; onChange(on: boolean): void }) {
  return (
    <button
      type="button"
      role="switch"
      aria-label={label}
      aria-checked={on}
      disabled={disabled}
      onClick={() => onChange(!on)}
      className={`relative h-5 w-9 shrink-0 rounded-full border transition-colors ${on ? "border-pass bg-pass-soft" : "border-line-strong bg-transparent"}`}
    >
      <span aria-hidden className={`absolute top-[3px] size-3 rounded-full transition-all ${on ? "left-[19px] bg-pass" : "left-[3px] bg-ink-3"}`} />
    </button>
  );
}

function RuleRow({ rule, disabled, onToggle }: { rule: AutomationRule; disabled?: boolean; onToggle(on: boolean): void }) {
  const { state } = rule;
  return (
    <li data-state={state} className={`${COLUMNS} border-t border-line py-[11px] pl-9 pr-3`}>
      <span className={`min-w-0 text-sm ${state === "off" ? "text-ink-3" : ""}`}>{rule.name}</span>
      <span className="hidden truncate text-[13px] text-ink-2 min-[900px]:block">{rule.applies}</span>
      <span className="hidden text-right font-mono text-[13px] text-ink-2 min-[900px]:block">{rule.week ?? "–"}</span>
      <span className="hidden items-center gap-2 text-[13px] min-[900px]:flex">
        <span aria-hidden className={`size-1.5 rounded-full ${DOT[state]}`} />
        {STATUS[state]}
      </span>
      <Switch label={rule.name} on={state !== "off"} disabled={disabled} onChange={onToggle} />
    </li>
  );
}

function Tally({ rules, state }: { rules: RuleState[]; state: RuleState }) {
  const n = rules.filter((r) => r === state).length;
  if (n === 0) return null;
  return (
    <span className="flex items-center gap-1.5 whitespace-nowrap text-[13px] text-ink-2">
      <span aria-hidden className={`size-1.5 rounded-full ${DOT[state]}`} />
      {n} {state === "asking" ? "asking" : state}
    </span>
  );
}

function AccountGroup({ account, rules, busy, onToggle }: {
  account: AutomationAccount;
  rules: AutomationRule[];
  busy?: boolean;
  onToggle?(id: string, on: boolean): void;
}) {
  const [open, setOpen] = useState(true);
  const groups = [...new Set(rules.map((r) => r.group))];
  return (
    <section aria-label={account.name} className={`${CARD} mb-s3 px-3 pb-1`}>
      <button type="button" aria-expanded={open} onClick={() => setOpen((o) => !o)} className="flex w-full items-center gap-s2 py-s2 pl-1 pr-3 text-left hover:bg-[var(--m-hover)]">
        {open ? <ChevronDownIcon size={14} className="text-ink-3" /> : <ChevronRightIcon size={14} className="text-ink-3" />}
        <BrandAvatar platform={account.platform} size={28} />
        <span className="text-sm font-medium">{account.name}</span>
        <span className="font-mono text-xs text-ink-3">{rules.length}</span>
        <span className="flex-1" />
        <span className="flex items-center gap-s2">
          {(["on", "asking", "off"] as const).map((s) => <Tally key={s} rules={rules.map((r) => r.state)} state={s} />)}
        </span>
      </button>
      {open &&
        groups.map((g) => (
          <div key={g} className="pb-s1">
            <h3 className="pb-1 pl-9 pt-s1 text-[13px] font-medium text-ink-2">{g}</h3>
            <ul>
              {rules.filter((r) => r.group === g).map((r) => <RuleRow key={r.id} rule={r} disabled={busy} onToggle={(on) => onToggle?.(r.id, on)} />)}
            </ul>
          </div>
        ))}
    </section>
  );
}

export function MediaAutomation({ client }: { client: DaemonClient }) {
  const { data, busy, error, update } = useMediaAutomation(client);
  /* Drawn inside the app's Settings, so it brings Media's palette with it. */
  return <MediaStoreBoundary client={client}>
    {data ? <div data-media-root className="contents">
      {error && <p role="alert" className="text-sap">{error}</p>}
      <AutomationView data={data} busy={busy} onToggle={(id, enabled) => void update((api) => api.setMediaAutomationRule(id, enabled))} />
    </div> : <p role={error ? "alert" : "status"}>{error ?? "Loading automation…"}</p>}
  </MediaStoreBoundary>;
}

/* Settings › Automation's page: under Settings' own heading, in its column. */
export function AutomationView({ data, busy, onToggle }: { data: AutomationData; busy?: boolean; onToggle?(id: string, on: boolean): void }) {
  const { rules } = data;
  const [filter, setFilter] = useState<Filter>("all");
  const [query, setQuery] = useState("");
  const count = (s: RuleState) => rules.filter((r) => r.state === s).length;
  const q = query.trim().toLowerCase();
  const shown = rules.filter((r) => (filter === "all" || r.state === filter) && (!q || r.name.toLowerCase().includes(q)));
  return (
    <section aria-label="Automation" className="flex flex-col">
      <div className="flex flex-wrap items-center gap-s2">
          <label className="relative min-w-[220px] flex-1 max-w-[420px]">
            <span className="sr-only">Search rules</span>
            <SearchGlyph size={16} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-ink-3" />
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search rules"
              className="min-h-[38px] w-full rounded-[var(--m-r-sm)] border border-line-strong bg-transparent py-2 pl-9 pr-3 text-sm leading-5 text-ink placeholder:text-ink-3 focus:border-ink-3 focus:outline-none"
            />
          </label>
          <Tabs<Filter>
            label="Show rules"
            value={filter}
            onChange={setFilter}
            tabs={[
              { id: "all", label: "All", count: rules.length },
              { id: "on", label: "On", count: count("on") },
              { id: "asking", label: "Asking", count: count("asking") },
              { id: "off", label: "Off", count: count("off") },
            ]}
          />
      </div>
      <div className="mt-s3">
        {shown.length === 0 && <p className="px-3 text-sm text-ink-3">No rule matches.</p>}
        {data.accounts.map((a) => {
          const rules = shown.filter((r) => r.account === a.id);
          return rules.length > 0 && <AccountGroup key={a.id} account={a} rules={rules} busy={busy} onToggle={onToggle} />;
        })}
      </div>
    </section>
  );
}
