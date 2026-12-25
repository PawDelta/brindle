/* The Library rail's documents, read while the Library is open: the designs and what each one's
   detail says (its review, its plan's tasks, its folder), which the stage and folder counts are
   taken over. Only the newest read may set them; closing the Library or changing the client drops
   one in flight. */

import { useEffect, useState } from "react";
import type { AnalysisDoc, DaemonClient } from "../api/client";
import { sharedDocs } from "../api/libraryReads";
import type { DesignRecord } from "../screens/Library/libraryStages";
import { useLibraryRecords } from "./useLibraryRecords";
import { useLibraryPlanChanges, useLibrarySignIn } from "../store/libraryReader";

export interface LibraryDocs {
  docs: AnalysisDoc[];
  records: Map<string, DesignRecord>;
  /** The list couldn't be read, and there's none from before. */
  failed?: boolean;
}
const NONE: LibraryDocs = { docs: [], records: new Map() };

/* `again`: bumped to read them again (libraryReader.libraryChanged: a folder made, a design moved). */
export function useLibraryDocs(client: (Pick<DaemonClient, "docs" | "doc"> & Partial<Pick<DaemonClient, "meta" | "libraryWorkItems">>) | null | undefined,
  active: boolean, again = 0): LibraryDocs {
  const signIn = useLibrarySignIn();
  const [got, setGot] = useState<LibraryDocs & { owner: string }>();
  const planChanges = useLibraryPlanChanges(active);
  const readRecords = useLibraryRecords(client, active);
  useEffect(() => {
    if (!active || !client) return;
    let live = true;
    // The Library's own list and board read the same at the same generation: one read for both.
    const generation = signIn.generation(again, planChanges);
    sharedDocs(client, { drafts: true }, generation)
      .then(async ({ docs }) => {
        if (!live || !signIn.current()) return;
        const records = await readRecords(docs, generation);
        if (live && signIn.current()) setGot({ owner: signIn.key, docs, records });
      })
      // A failed re-read keeps what this sign-in last read: clearing it would blank an open plan.
      .catch(() => {
        if (live && signIn.current()) setGot((last) => last?.owner === signIn.key && !last.failed ? last : { owner: signIn.key, ...NONE, failed: true });
      });
    return () => {
      live = false;
    };
  }, [client, active, again, planChanges, readRecords, signIn]);
  return got?.owner === signIn.key ? got : NONE;
}
