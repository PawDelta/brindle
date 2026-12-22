/* The picker for people, teams and supervisor sessions (Team chat card c1; docs/design/team-chat/spec.md,
   sections 2 and 5.8), and the grouped options it shares with Settings › review policies' approver choice
   (`PrincipalOptions`). Members and the create-channel form use the picker. */

import { useEffect, useRef, useState, type ReactElement } from "react";
import type { ChatPrincipalDTO, Who } from "../store/chat";
import { PersonAvatar } from "./PersonAvatar";
import { button, field, quiet } from "./ui";

export interface PrincipalPickerProps {
  value: Who[];
  onChange(value: Who[]): void;
  load(q: string): Promise<ChatPrincipalDTO[]>;
  kinds: ("person" | "team" | "session")[];
  label: string;
}

export interface PrincipalGroup {
  label: string;
  rows: { value: string; label: string }[];
}

/* A select's options by kind, one optgroup each (an empty group is left out). */
export function PrincipalOptions({ groups }: { groups: PrincipalGroup[] }) {
  return (
    <>
      {groups.filter((g) => g.rows.length > 0).map((g) => (
        <optgroup key={g.label} label={g.label}>
          {g.rows.map((r) => <option key={r.value} value={r.value}>{r.label}</option>)}
        </optgroup>
      ))}
    </>
  );
}

const GROUP_LABEL: Record<string, string> = { person: "People", team: "Teams", session: "Sessions" };

/* What a row is called: a person's name, a team's name, a session's tag with its owner. */
export function principalName(p: ChatPrincipalDTO): string {
  if (p.kind === "session") return [p.owner && `@${p.owner}`, p.tag].filter(Boolean).join(".") || p.sub || "";
  return p.name || (p.handle ? `@${p.handle}` : p.sub ?? "");
}

const whoKey = (w: Who) => `${w.kind}:${w.id}`;

/* Search, choose from the grouped list, Add; the chosen show as chips that can be taken off. A list that
   answers for a search the person has since changed is dropped. Sessions are listed when asked for but are
   never added here (a session is mentioned, not made a member). */
export function PrincipalPicker({ value, onChange, load, kinds, label }: PrincipalPickerProps): ReactElement {
  const [q, setQ] = useState("");
  const [rows, setRows] = useState<ChatPrincipalDTO[] | null>(null);
  const [picked, setPicked] = useState("");
  const [failed, setFailed] = useState(false);
  const names = useRef(new Map<string, string>());
  useEffect(() => {
    // Each load has its own lifetime, even when a search is repeated.
    let current = true;
    setRows(null);
    setFailed(false);
    load(q).then(
      (got) => {
        if (!current) return;
        setRows(got);
        for (const p of got) if (p.sub) names.current.set(`${p.kind ?? "person"}:${p.sub}`, principalName(p));
      },
      () => { if (current) setFailed(true); },
    );
    return () => { current = false; };
  }, [q, load]);

  const chosen = new Set(value.map(whoKey));
  const offered = (rows ?? []).filter((p) => p.sub && kinds.includes(p.kind ?? "person") && p.member !== true
    && !chosen.has(`${p.kind ?? "person"}:${p.sub}`));
  const groups = kinds.map((k) => ({ label: GROUP_LABEL[k], rows: offered.filter((p) => (p.kind ?? "person") === k)
    .map((p) => ({ value: `${k}:${p.sub}`, label: principalName(p) + (p.kind === "session" && p.goal ? ` · ${p.goal}`
      : p.kind === "team" && typeof p.size === "number" ? ` · ${p.size} ${p.size === 1 ? "person" : "people"}` : "") })) }));
  const selected = offered.find((p) => `${p.kind ?? "person"}:${p.sub}` === picked);
  const candidate: Who | null = selected?.sub && selected.kind !== "session"
    ? { kind: selected.kind ?? "person", id: selected.sub } : null;
  const add = () => {
    if (!candidate) return;
    onChange([...value, candidate]);
    setPicked("");
  };

  return (
    <div className="grid gap-2" data-testid="principal-picker">
      <div className="flex flex-wrap items-center gap-2">
        <input className={`${field} min-w-40 flex-1`} type="search" value={q} aria-label={`${label}: search`} placeholder="Search people and teams"
          onChange={(e) => { setPicked(""); setQ(e.target.value); }} />
        <select className={`${field} min-w-44 flex-1`} aria-label={label} disabled={!rows} value={selected ? picked : ""} onChange={(e) => setPicked(e.target.value)}>
          <option value="">{offered.length ? "Choose…" : "Nobody to add"}</option>
          <PrincipalOptions groups={groups} />
        </select>
        <button type="button" className={button} disabled={!candidate} onClick={add}>Add</button>
      </div>
      {failed && <p role="status" data-state="failed" className="text-xs text-sap">Couldn't list people just now.</p>}
      {value.length > 0 && (
        <ul className="flex flex-wrap gap-1.5" aria-label={`${label}: chosen`}>
          {value.map((w) => {
            const name = names.current.get(whoKey(w)) ?? w.id;
            return (
              <li key={whoKey(w)} data-kind={w.kind} className="inline-flex items-center gap-1.5 rounded-full border border-line bg-surface-2 py-0.5 pl-1 pr-1.5 text-[12.5px]">
                <PersonAvatar name={name} sub={w.id} size="sm" kind="person" />
                {w.kind === "team" ? `team ${name}` : name}
                <button type="button" className={`${quiet} px-1`} aria-label={`Remove ${name}`} onClick={() => onChange(value.filter((x) => whoKey(x) !== whoKey(w)))}>✕</button>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
