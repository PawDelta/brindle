/* The people the Library shows, by the account id its records hold, which is never shown itself.
   A name comes from a plan's own ownership block, else from the org's member list (libraryPeople),
   which every member may read: a plan's own people list is for its editors only. */

import { createContext, useContext, useEffect, useState } from "react";
import type { AnalysisDocDetail, DaemonClient } from "../../api/client";
import { useLibraryChanges, useLibrarySignIn } from "../../store/libraryReader";
import { displayName } from "../Session/Visuals/PlanCards";
import { signOffRows, type DesignReview } from "./libraryStages";

export type Who = (id: string) => string;
export type PeopleClient = Partial<Pick<DaemonClient, "account" | "libraryPeople">>;
/* A plan and the ids shown for it. */
export type PlanPeople = { id: string; ids: (string | undefined)[]; design?: DesignReview | null };

const UNNAMED = "A teammate";
/* This machine's person and supervisor, as a plan's own record writes them. */
const FIXED = new Map([["person", "You"], ["supervisor", "brindle"]]);
/* A teammate's comment on a plan kept here carries their account id behind a prefix. */
const accountOf = (id: string) => id.replace(/^teammate:/, "");

/* The first of `names` that names the person: a record with none for them sends their id or UNNAMED. */
export const givenName = (id: string, ...names: (string | null | undefined)[]) => names.find((name) => !!name && name !== id && name !== UNNAMED) || undefined;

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
export const detailPeople = (id: string, d: AnalysisDocDetail): PlanPeople => ({ id, design: d.design,
  ids: [...(d.revisions ?? []).map((r) => r.author), ...(d.threads ?? []).map((t) => t.author), ...signOffRows(d.design).map((r) => r.sub)] });

/* The lookup for a view over `plans`. `listing` is what the view listed them from (null while it is
   still being read, when nothing is asked). The member list is read once until the Library changes;
   one that failed is read again with the next listing. `planChanges` is what the view saw of plan
   events, if it lists again on them. */
export function usePeople(client: PeopleClient, repo: string | undefined, listing: object | null, plans: PlanPeople[], planChanges = ""): Who {
  const signIn = useLibrarySignIn();
  const account = JSON.stringify([signIn.key, repo ?? null]);
  const reading = JSON.stringify([account, useLibraryChanges(), planChanges]);
  const [read, setRead] = useState<{ client: PeopleClient; account: string; reading: string | null; me?: string; names: Map<string, string> } | null>(null);
  // Names stay while the list is read again, for the account and repo they were read for.
  const known = read?.client === client && read.account === account ? read : null;
  const shows = listing !== null && plans.some((p) => p.ids.some(Boolean));
  const current = known?.reading === reading;
  useEffect(() => {
    if (!shows || current) return;
    let live = true;
    void Promise.allSettled([client.account?.(repo), client.libraryPeople?.(repo)]).then(([who, members]) => {
      if (!live || !signIn.current()) return;
      const got = members.status === "fulfilled" ? members.value : undefined;
      setRead((had) => {
        const kept = had?.client === client && had.account === account ? had : null;
        return {
          client, account, reading: members.status === "fulfilled" ? reading : null,
          me: got?.me ?? (who.status === "fulfilled" ? who.value?.subject : undefined) ?? kept?.me,
          names: got?.people ? new Map(got.people.flatMap((p) => {
            const name = givenName(p.sub, displayName(p), p.email);
            return name ? [[p.sub, name] as const] : [];
          })) : kept?.names ?? new Map(),
        };
      });
    });
    return () => { live = false; };
  }, [client, repo, signIn, account, reading, shows, listing, current]);

  const recorded = new Map<string, string>();
  for (const { design } of plans) {
    const o = design?.ownership;
    for (const p of [o?.author, o?.owner, o?.assigned?.by, o?.build?.by, o?.last_release?.by, o?.moved?.by]) {
      const name = p && givenName(p.id, p.name);
      if (p && name) recorded.set(p.id, name);
    }
  }
  return (id) => {
    const sub = accountOf(id);
    return FIXED.get(id) ?? (known?.me === sub ? "You" : recorded.get(sub) ?? known?.names.get(sub) ?? UNNAMED);
  };
}
