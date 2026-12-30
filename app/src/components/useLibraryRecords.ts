import { useContext, useMemo } from "react";
import type { AnalysisDoc } from "../api/client";
import { loadRecords, type DesignRecord } from "../screens/Library/libraryStages";
import { libraryChangeCount, useLibrarySignIn } from "../store/libraryReader";
import { StoreContext } from "../store/useStore";
import type { AppState } from "../store/store";

interface Row {
  key: string;
  record: DesignRecord;
  readAt: number;
}

/* Only reuse a mounted row across a plan event that names another document. A new open,
   an unknown change, or a stream gap reads everything. Each view owns its last listing. */
export function useLibraryRecords(client: Parameters<typeof loadRecords>[0] | null | undefined, active: boolean, repo?: string) {
  const store = useContext(StoreContext);
  const signIn = useLibrarySignIn();
  return useMemo(() => {
    let previous: { scope: string | undefined; event: number; workspaces: AppState["workspaces"]; rows: Map<string, Row> } | undefined;
    let request = 0;
    return async (docs: AnalysisDoc[], generation: string) => {
      const ticket = ++request;
      const state = store?.getState();
      if (!client || !signIn.current()) return new Map<string, DesignRecord>();
      if (!active || !state) return loadRecords(client, docs, repo, generation);
      const changes = libraryChangeCount();
      const current = generation === signIn.generation(changes, `${state.eventLossGeneration}:${state.libraryPlanEvent}`);
      const scope = JSON.stringify([changes, state.account, state.connectionGeneration, state.libraryUnscopedEvent, state.eventLossGeneration]);
      const prior = current && previous?.scope === scope && previous.workspaces === state.workspaces
        && previous.event < state.libraryPlanEvent ? previous.rows : undefined;
      const rows = new Map<string, Row>();
      const readAt = Date.now();
      const keys = new Map(docs.map(d => [d.id, JSON.stringify([d, state.libraryDocChanges.get(d.id)])]));
      const changed = docs.filter(d => {
        const old = prior?.get(d.id);
        if (!old || old.key !== keys.get(d.id) || readAt - old.readAt >= 30_000) return true;
        rows.set(d.id, old);
        return false;
      });
      // Keep a temporarily unavailable row on screen, but never reuse it as a successful read.
      const last = previous?.rows;
      const unavailable = (id: string) => {
        const old = last?.get(id);
        if (old) rows.set(id, { ...old, key: "", record: { ...old.record, stale: true } });
      };
      for (const [id, record] of changed.length ? await loadRecords(client, changed, repo, generation, unavailable) : []) {
        rows.set(id, { key: keys.get(id)!, record, readAt });
      }
      // A listing overtaken by an unsettled notice still supplies the displayed rows for recovery.
      // Only a matching generation can authorize skipping detail reads on the next change.
      if (ticket === request) previous = { scope: current ? scope : undefined, event: state.libraryPlanEvent, workspaces: state.workspaces, rows };
      return new Map([...rows].map(([id, row]) => [id, row.record]));
    };
  }, [client, active, repo, store, signIn]);
}
