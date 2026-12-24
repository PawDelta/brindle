import { useRef, useState } from "react";
import { useDismiss } from "../useDismiss";
import { PageHeader } from "../../components/PageHeader";
import { CheckIcon, ChevronDownIcon } from "../../components/icons";
import { button, CARD, mainTone, PAGE_HEAD, PersonFace, SectionHead } from "../parts";
import { PlaneIcon, UserPlusIcon } from "./controls";
import { CAPABILITIES, ROLES, type Capability, type LaunchChoice, type Person, type Role, type TeamData } from "./types";

/* Team: who is on the account, what each role may do, and who covers what while someone is away. A role's ticks are
   not stored: they are what the role allows, so changing a role changes them. */

const CAN: Record<Role, Capability[]> = {
  Owner: ["posts", "replies", "handoffs", "private", "accounts"],
  Approver: ["posts", "replies"],
  Outreach: ["replies", "handoffs"],
  Viewer: [],
};

const SELECT = "min-h-[38px] appearance-none rounded-[var(--m-r-sm)] border border-line-strong bg-transparent py-2 pl-3 pr-8 text-sm text-ink focus:border-ink-3 focus:outline-none disabled:text-ink-2";
const firstName = (name: string) => name.split(" ")[0];

/* A person's face, or two overlapping for a group. */
function Face({ person, size }: { person: Person; size: number }) {
  if (!person.group) return <PersonFace name={person.name} size={size} tone={person.tone} />;
  return (
    <span aria-hidden className="flex shrink-0 items-center">
      <PersonFace name={person.name} size={size - 8} tone={2} />
      <span className="-ml-5"><PersonFace name={`${person.name} 2`} size={size - 8} tone={4} /></span>
    </span>
  );
}

function PersonRow({ person, onRole }: { person: Person; onRole(role: Role): void }) {
  const can = CAN[person.role];
  return (
    <tr className="border-t border-line">
      <td className="py-s1 pl-s2 pr-s1">
        <span className="flex items-center gap-s2">
          <Face person={person} size={36} />
          <span className="min-w-0">
            <span className="block truncate text-sm font-medium leading-5">{person.name}</span>
            <span className="flex items-center gap-1.5 truncate text-[13px] leading-[19px] text-ink-2">
              {person.away && <PlaneIcon size={14} className="text-ink-3" />}
              {person.pending ? "Invite pending" : person.away ? `Away ${person.away}` : person.note}
            </span>
          </span>
        </span>
      </td>
      <td className="px-s1">
        <label className="relative block w-[130px]">
          <span className="sr-only">Role for {person.name}</span>
          <select value={person.role} disabled={person.role === "Owner"} onChange={(e) => onRole(e.target.value as Role)} className={`${SELECT} w-full`}>
            {(person.role === "Owner" ? ROLES : ROLES.filter((r) => r !== "Owner")).map((r) => <option key={r}>{r}</option>)}
          </select>
          <ChevronDownIcon size={14} className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 text-ink-2" />
        </label>
      </td>
      {CAPABILITIES.map((c) => (
        <td key={c.id} className="text-center">
          {can.includes(c.id)
            ? <span data-can={c.id} aria-label={`${c.label}: yes`} role="img" className="inline-flex"><CheckIcon size={16} /></span>
            : <span aria-label={`${c.label}: no`} role="img" className="text-ink-3">–</span>}
        </td>
      ))}
    </tr>
  );
}

function ChoiceRow({ choice, picked, onPick }: { choice: LaunchChoice; picked: boolean; onPick(): void }) {
  return (
    <li>
      <label className={`flex cursor-pointer gap-s2 rounded-2xl border px-4 py-4 ${picked ? "border-pass/50 bg-pass-soft" : "border-line bg-[var(--card)] hover:bg-surface-2/60"}`}>
        <input type="radio" name="launch" className="peer sr-only" checked={picked} onChange={onPick} />
        <span aria-hidden className={`mt-0.5 grid size-[18px] shrink-0 place-items-center rounded-full border ${picked ? "border-pass" : "border-ink-3"}`}>
          {picked && <span className="size-2 rounded-full bg-pass" />}
        </span>
        <span className="min-w-0 flex-1">
          <span className="flex items-baseline justify-between gap-s1">
            <span className="text-sm font-medium">{choice.label}</span>
            {choice.suggested && <span className="text-xs text-ink-3">Suggested</span>}
          </span>
          <span className="mt-0.5 block text-[13px] leading-5 text-ink-2">{choice.detail}</span>
        </span>
      </label>
    </li>
  );
}

/* What the person asked the engine to change on this page. Each edit is saved by the engine, and what the page then shows
   is the engine's reply: a change the engine refused is not shown as made. */
export interface TeamEdits {
  role(personId: string, role: Role): Promise<TeamData>;
  invite(email: string): Promise<TeamData>;
  coverage(launchId: string, choice: LaunchChoice["id"], personId: string | null): Promise<TeamData>;
}

export function TeamView({ data, edits, onSettings }: { data: TeamData; edits: TeamEdits; onSettings?: () => void }) {
  const [team, setTeam] = useState<TeamData>(data);
  const [choice, setChoice] = useState<LaunchChoice["id"]>(data.coverage?.choice ?? data.choices.find((c) => c.suggested)?.id ?? data.choices[0]?.id ?? "hold");
  const [inviting, setInviting] = useState(false);
  const inviteButton = useRef<HTMLButtonElement>(null);
  const inviteForm = useRef<HTMLFormElement>(null);
  useDismiss(inviting, (how) => {
    if (how === "escape") setEmail("");
    setInviting(false);
  }, inviteButton, inviteForm);
  const [email, setEmail] = useState("");
  const [failed, setFailed] = useState(false);

  const { people, launch, coverage } = team;
  const away = people.find((p) => p.id === team.away?.personId);
  /* Who takes a job while the person is away: someone here whose role allows it. One launch handed to one person is
     not a role's ability, so it is shown on that launch (below) and does not cover the whole job. */
  const cover = (need: Capability): Person | undefined =>
    people.find((p) => p.id !== away?.id && !p.away && !p.pending && CAN[p.role].includes(need));
  const picked = team.choices.find((c) => c.id === choice);
  /* The launch's saved cover, while that person still can (the engine says so on every read). */
  const assigned = coverage?.eligible && coverage.launchId === launch?.id ? coverage : null;
  const assignee = assigned ? people.find((p) => p.id === assigned.personId) : undefined;
  /* Saved only if the picked option is the saved one: same launch, same choice, same person. */
  const isSaved = !!assigned && !!picked && assigned.choice === picked.id && assigned.personId === (picked.personId ?? null);
  const edit = async (change: () => Promise<TeamData>): Promise<boolean> => {
    setFailed(false);
    try {
      setTeam(await change());
      return true;
    } catch {
      setFailed(true);
      return false;
    }
  };
  const invite = async () => {
    const e = email.trim();
    if (!e || !(await edit(() => edits.invite(e)))) return;
    setEmail("");
    setInviting(false);
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <PageHeader
          title={
            <>
              <button type="button" className="text-ink-2 hover:text-ink" onClick={onSettings}>Settings</button>
              <span className="mx-2 font-normal text-ink-3">/</span>Team
            </>
          }
        >
          <button ref={inviteButton} type="button" className={button} aria-expanded={inviting} onClick={() => setInviting((i) => !i)}>
            <UserPlusIcon size={16} />Invite
          </button>
          <button type="button" className={`${mainTone} px-4 py-2`} disabled={!launch || !picked} title={!launch ? "There is no launch to cover" : !picked ? "Choose who covers it first" : undefined} onClick={() => launch && picked && void edit(() => edits.coverage(launch.id, choice, picked.personId ?? null))}>Save coverage</button>
          {isSaved && <span data-state="saved" className="text-[13px] text-pass">Saved</span>}
        </PageHeader>
      </div>
      {failed && <p role="alert" data-state="error" className="px-10 pt-s2 text-sm text-[var(--fail)]">Couldn't save that. Nothing was changed.</p>}
      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto min-[1280px]:grid min-[1280px]:grid-cols-[minmax(0,1fr)_minmax(0,0.5fr)] min-[1280px]:grid-rows-[minmax(0,1fr)] min-[1280px]:overflow-hidden">
        <div className="space-y-s4 px-10 pb-s4 pt-7 min-[1280px]:overflow-y-auto">
          <section aria-label="People">
            <SectionHead count={people.length}>People</SectionHead>
            {inviting && (
              <form ref={inviteForm} className="mt-s1 flex gap-s1" onSubmit={(e) => { e.preventDefault(); invite(); }}>
                <input autoFocus aria-label="Email to invite" placeholder="name@company.com" type="email" value={email} onChange={(e) => setEmail(e.target.value)} className="min-h-[38px] w-full rounded-[var(--m-r-sm)] border border-line-strong bg-transparent px-3 py-2 text-sm placeholder:text-ink-3 focus:border-ink-3 focus:outline-none" />
                <button type="submit" className={button} disabled={!email.trim()}>Add</button>
              </form>
            )}
            <div className={`${CARD} mt-s2 overflow-x-auto`}>
              <table className="w-full min-w-[640px] text-left">
                <thead>
                  <tr className="text-[13px] font-normal text-ink-2">
                    <th className="py-s1 pl-s2 pr-s1 font-normal">Person</th>
                    <th className="px-s1 font-normal">Role</th>
                    {CAPABILITIES.map((c) => <th key={c.id} className="px-1 text-center font-normal">{c.label}</th>)}
                  </tr>
                </thead>
                <tbody>
                  {people.map((p) => <PersonRow key={p.id} person={p} onRole={(role) => void edit(() => edits.role(p.id, role))} />)}
                </tbody>
              </table>
            </div>
          </section>

          {away && (
            <section aria-label="Coverage">
              <div className="flex items-baseline justify-between gap-s2">
                <SectionHead>While {firstName(away.name)} is away</SectionHead>
                <span className="text-[13px] text-ink-2">{team.away?.range}</span>
              </div>
              <ul className={`${CARD} mt-s2 overflow-hidden`}>
                {team.jobs.map((j) => {
                  const by = cover(j.needs);
                  return (
                    <li key={j.id} data-covered={by ? "yes" : "no"} className="grid grid-cols-[minmax(0,1fr)_minmax(0,0.8fr)_110px] items-center gap-s1 border-t border-line px-s2 py-[18px] first:border-t-0">
                      <span className="truncate text-sm">{j.label}</span>
                      <span className="flex items-center gap-2 truncate text-sm">
                        {by ? <><Face person={by} size={24} />{by.name}</> : <span className="text-ink-2">Nobody</span>}
                      </span>
                      <span className={`flex items-center gap-2 text-sm ${by ? "" : "text-ink-2"}`}>
                        <span aria-hidden className={`size-1.5 rounded-full ${by ? "bg-pass" : "bg-[var(--fail)]"}`} />
                        {by ? "Covered" : "Not covered"}
                      </span>
                    </li>
                  );
                })}
              </ul>
            </section>
          )}
        </div>

        <aside aria-label="Waiting for an approver" className="px-s4 pb-s4 pt-7 min-[1280px]:overflow-y-auto">
          <SectionHead>Waiting for an approver</SectionHead>
          {launch ? (
            <>
              <div className="mt-s2 flex items-start justify-between gap-s2">
                <div>
                  <h2 className="text-[17px] font-medium leading-6">{launch.title}</h2>
                  <p className="text-[13px] text-ink-2">{launch.detail}</p>
                </div>
                {launch.when && <p className="shrink-0 text-right"><span className="block font-mono text-[15px]">{launch.when}</span><span className="text-[13px] text-ink-2">when it's out</span></p>}
              </div>
              {assigned && (
                <p data-state="assigned" className="mt-s2 flex items-center gap-2 text-sm">
                  {assignee && <Face person={assignee} size={22} />}
                  {assigned.choice === "hold" ? "Held until the owner is back" : <>{assignee?.name ?? "Nobody"} approves this launch</>}
                </p>
              )}
              <ul aria-label="Who approves" className="mt-s3 space-y-s1">
                {team.choices.map((c) => <ChoiceRow key={c.id} choice={c} picked={choice === c.id} onPick={() => setChoice(c.id)} />)}
              </ul>
            </>
          ) : (
            <p className="mt-s2 text-sm text-ink-2">Nothing is waiting.</p>
          )}
        </aside>
      </div>
    </div>
  );
}
