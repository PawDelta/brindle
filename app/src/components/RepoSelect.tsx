/* The repo a per-repo screen shows (Knowledge, Profiles, Settings): the
   first the daemon knows until the person picks another; a picker only when
   there is more than one. */

import { useMemo, useState } from "react";
import { useSessions } from "../store/sessions";
import { field } from "./ui";

/* How many of the most recently used projects lead a picker, ahead of the A-Z rest. */
export const RECENT_REPOS = 3;

/* A picker's order: the RECENT_REPOS last used (newest first), then the rest A-Z, practice repos
   last. Only pickers sort; the sidebar keeps GET /repos' first-opened order. With no
   `last_used` at all (an older daemon) the daemon's order stands. */
export function pickerOrder<T extends { repo_root: string; name: string; demo?: boolean; last_used?: number | null }>(repos: readonly T[]): T[] {
  if (!repos.some((r) => r.last_used != null)) return [...repos];
  const real = repos.filter((r) => !r.demo);
  const recent = real.filter((r) => r.last_used != null)
    .sort((a, b) => (b.last_used as number) - (a.last_used as number))
    .slice(0, RECENT_REPOS);
  const rest = real.filter((r) => !recent.includes(r))
    .sort((a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: "base" }) || a.repo_root.localeCompare(b.repo_root));
  return [...recent, ...rest, ...repos.filter((r) => r.demo)];
}

/* `initial`: the repo to start on (a route's own), when it is one the app knows; else the first. */
export function useRepo(initial?: string | null): { repo: string | null; setRepo(repo: string): void; repos: ReturnType<typeof useSessions>["repos"] } {
  const { repos: listed } = useSessions();
  const repos = useMemo(() => listed && pickerOrder(listed), [listed]);
  const [picked, setPicked] = useState<string | null>(initial ?? null);
  const repo = picked && repos?.some((r) => r.repo_root === picked) ? picked : (repos?.[0]?.repo_root ?? null);
  return { repo, setRepo: setPicked, repos };
}

export function RepoSelect({ repo, setRepo, repos, disabled = false }: ReturnType<typeof useRepo> & { disabled?: boolean }) {
  if (!repos || repos.length < 2) return null;
  return (
    <select className={field} aria-label="Repo" value={repo ?? ""} disabled={disabled} onChange={(e) => setRepo(e.target.value)}>
      {repos.map((r) => (
        <option key={r.repo_root} value={r.repo_root}>
          {r.name}
        </option>
      ))}
    </select>
  );
}

/* No repo yet: what every per-repo screen says instead. */
export const NO_REPO = "No repo yet: start a session in one and it shows here.";
