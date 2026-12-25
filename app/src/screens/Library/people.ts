/* The people the Library shows, by the account id its records hold, which is never shown itself.
   A name comes from a plan's own ownership block, else from that plan's people list
   (designPeople), read only for an id still unnamed, one plan at a time until all are named,
   and once per id until the Library changes. */

import { createContext, useContext, useEffect, useMemo, useRef, useState } from "react";
import type { AnalysisDocDetail, DaemonClient } from "../../api/client";
import { sharedPeople } from "../../api/libraryReads";
import { useLibraryChanges, useLibrarySignIn } from "../../store/libraryReader";
import { signOffRows, type DesignReview } from "./libraryStages";

export type Who = (id: string) => string;
export type PeopleClient = Partial<Pick<DaemonClient, "account" | "designPeople">>;
/* A plan and the ids shown for it. `ask: false`: it has no people list to read. */
export type PlanPeople = { id: string; ids: (string | undefined)[]; design?: DesignReview | null; canEdit?: boolean; ask?: boolean };

const UNNAMED = "A teammate";
/* This machine's person and supervisor, as a plan's own record writes them. */
const FIXED = new Map([["person", "You"], ["supervisor", "brindle"]]);
/* A teammate's comment on a plan kept here carries their account id behind a prefix. */
const accountOf = (id: string) => id.replace(/^teammate:/, "");

/* The first of `names` that names the person: a Library with none for them sends their id. */
export const givenName = (id: string, ...names: (string | null | undefined)[]) => names.find((name) => !!name && name !== id) || undefined;

export const WhoContext = createContext<Who>((id) => FIXED.get(id) ?? UNNAMED);
export const useWho = (): Who => useContext(WhoContext);

/* A filter's options: each id under its shown name, sorted by it, namesakes and the unnamed numbered. */
export function peopleOptions(ids: string[], who: Who): [string, string][] {
  const seen = new Map<string, number>();
  return ids.map((id) => [id, who(id)] as const).sort(([a, one], [b, two]) => one.localeCompare(two) || a.localeCompare(b))
    .map(([id, name]) => {
      const n = (seen.get(name) ?? 0) + 1;
      seen.set(name, n);
      return [id, n > 1 ? `${name} (${n})` : name];
    });
}

/* The ids the plain reader shows for a plan: its record's authors and its approvals. */
export const detailPeople = (id: string, d: AnalysisDocDetail): PlanPeople => ({ id, design: d.design, canEdit: d.can_edit,
  ids: [...(d.revisions ?? []).map((r) => r.author), ...(d.threads ?? []).map((t) => t.author), ...signOffRows(d.design).map((r) => r.sub)] });

/* The lookup for a view over `plans`. `listing` is what the view listed them from (null while it is
   still being read, when nothing is asked): an answer to an earlier one is dropped. `planChanges` is
   what the view saw of plan events, if it lists again on them. */
export function usePeople(client: PeopleClient, repo: string | undefined, listing: object | null, plans: PlanPeople[], planChanges = ""): Who {
  const signIn = useLibrarySignIn();
  const changes = useLibraryChanges();
  const generation = `${signIn}|${changes}|${planChanges}`;
  const reading = JSON.stringify([repo ?? null, generation]);
  // Ids whose answer is in, kept however often the plans are listed again.
  const asked = useMemo(() => new Set<string>(), [client, reading]);
  // One read at a time for a listing. A dropped answer marks nothing, and the next listing asks
  // again, which joins the read if it is still out (sharedPeople).
  const era = useMemo(() => ({ busy: false }), [asked, listing]);
  const eraNow = useRef(era);
  eraNow.current = era;

  const [viewer, setViewer] = useState<{ reading: string; id: string | null } | null>(null);
  // Who is looking is only read once there is someone to name.
  const shows = plans.some((p) => p.ids.some(Boolean));
  useEffect(() => {
    if (!shows || viewer?.reading === reading) return;
    let live = true;
    const learn = (id: string | null) => { if (live) setViewer({ reading, id }); };
    if (!client.account) learn(null);
    else client.account(repo).then((a) => learn(a?.subject ?? null), () => learn(null));
    return () => { live = false; };
  }, [client, repo, reading, shows]);

  // Names read from people lists stay across listings, for the account and repo they were read for.
  const account = JSON.stringify([signIn, repo ?? null, viewer?.id ?? null]);
  const [read, setRead] = useState(() => ({ account: "", names: new Map<string, string>() }));
  const recorded = new Map<string, string>();
  for (const { design } of plans) {
    const o = design?.ownership;
    for (const p of [o?.author, o?.owner, o?.assigned?.by, o?.build?.by, o?.last_release?.by]) {
      const name = p && givenName(p.id, p.name);
      if (p && name) recorded.set(p.id, name);
    }
  }
  const named = (id: string) => {
    const sub = accountOf(id);
    return FIXED.get(id) ?? (viewer?.id === sub ? "You" : recorded.get(sub) ?? (read.account === account ? read.names.get(sub) : undefined));
  };

  useEffect(() => {
    if (!client.designPeople || listing === null || era.busy || viewer?.reading !== reading) return;
    const wanted = (id: string | undefined): id is string => !!id && !named(id) && !asked.has(accountOf(id));
    const open = plans.filter((p) => p.ask !== false && p.ids.some(wanted));
    // The people list is for a plan's editors: one the viewer can edit is asked first.
    const plan = open.find((p) => p.canEdit) ?? open[0];
    if (!plan) return;
    const ids = plan.ids.filter(wanted).map(accountOf);
    era.busy = true;
    sharedPeople(client as Pick<DaemonClient, "designPeople">, plan.id, repo, generation)
      .then((got) => got?.people ?? [], () => [])
      .then((people) => {
        if (eraNow.current !== era) return;
        era.busy = false;
        for (const id of ids) asked.add(id);
        setRead((had) => {
          const names = new Map(had.account === account ? had.names : []);
          for (const p of people) {
            const name = givenName(p.id, p.display_name, p.email);
            if (name) names.set(p.id, name);
          }
          return { account, names };
        });
      });
  });

  return (id) => named(id) ?? UNNAMED;
}
