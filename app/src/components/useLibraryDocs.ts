/* The Library rail's documents, read while the Library is open: the designs and what each one's
   detail says (its review, its plan's tasks, its folder), which the stage and folder counts are
   taken over. Only the newest read may set them; closing the Library or changing the client drops
   one in flight. */

import { useEffect, useState } from "react";
import type { AnalysisDoc, DaemonClient } from "../api/client";
import { sharedDocs } from "../api/libraryReads";
import { loadRecords, type DesignRecord } from "../screens/Library/libraryStages";
import { useLibraryPlanChanges, useLibrarySignIn } from "../store/libraryReader";

export interface LibraryDocs {
  docs: AnalysisDoc[];
  records: Map<string, DesignRecord>;
}
const NONE: LibraryDocs = { docs: [], records: new Map() };

/* `again`: bumped to read them again (libraryReader.libraryChanged: a folder made, a design moved). */
export function useLibraryDocs(client: DaemonClient | null | undefined, active: boolean, again = 0): LibraryDocs {
  // Each answer says whose Library it is: one from before a sign-in or organization change never shows.
  const [got, setGot] = useState<{ owner: string; docs: LibraryDocs } | null>(null);
  const planChanges = useLibraryPlanChanges(active);
  const signIn = useLibrarySignIn();
  useEffect(() => {
    if (!active || !client) return;
    let live = true;
    // The Library's own list and board read the same at the same generation: one read for both.
    const generation = `${signIn}|${again}|${planChanges}`;
    sharedDocs(client, { drafts: true }, generation)
      .then(async ({ docs }) => ({ docs, records: await loadRecords(client, docs, undefined, generation) }))
      .then(
        (next) => live && setGot({ owner: signIn, docs: next }),
        () => live && setGot({ owner: signIn, docs: NONE }),
      );
    return () => {
      live = false;
    };
  }, [client, active, again, planChanges, signIn]);
  return got?.owner === signIn ? got.docs : NONE;
}
