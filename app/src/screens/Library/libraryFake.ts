/* The Library as the daemon keeps it, for tests: its designs and a client over them. */
import type { AnalysisDoc, DaemonClient, DocScope, LibraryFolder } from "../../api/client";
import type { DocsClient } from "../Knowledge/DocsView";

export const TEAM: DocScope = { kind: "group", id: "t1", name: "Founding Team" };
export const docs: AnalysisDoc[] = [
  { id: "cloud", title: "Cloud workers", summary: "Workers on the customer's machine.", scope: TEAM, updated_at: 900 },
  { id: "coedit", title: "Live co-editing", scope: TEAM, updated_at: 800, can_edit: true, can_comment: true },
  { id: "outbox", title: "Outbox for reports", scope: TEAM, updated_at: 700, can_edit: true, can_comment: true },
  { id: "release", title: "Release flow", scope: { kind: "user", id: "u1" }, updated_at: 600 },
];

/* The daemon's Library, changing as folders are made and designs moved. */
export function library() {
  const folders: LibraryFolder[] = [{ id: "eng", name: "Engine", visibility: "shared", repo: "/src/pawdelta" }, { id: "app", name: "Desktop app", visibility: "shared", repo: "/src/pawdelta" }];
  const placed: Record<string, string | undefined> = { cloud: "eng", coedit: "app", outbox: "eng" };
  const details: Record<string, object> = {
    // A shared design's decisions are its review state's (GET /analysis-docs/{id} `design.decisions`), confirmed per reader.
    cloud: { design: { rev: 3, ready: false, reviewers: [{ sub: "dana@x.com" }, { sub: "sam@x.com" }], sign_offs: [{ sub: "dana@x.com", rev: 3 }], decisions: [{ id: "where", confirmed: null }, { id: "relay", confirmed: "daemon" }] } },
    coedit: { design: { ready: true }, tasks: [{ id: "w1", title: "w1", state: "merged" }, { id: "w2", title: "w2", state: "in review" }] },
    // A plan of this machine's: its decisions come from the local plan, top-level.
    outbox: { can_edit: false, can_comment: false, design: { ready: false, reviewers: [{ sub: "sam@x.com" }] }, decisions: [{ id: "a", title: "A", options: [] }], work_item: { key: "AB#4610", state: "Closed", tone: "done" } },
    release: { work_item: { key: "BRN-88", state: "To Do" } },
  };
  const detail = (id: string) => {
    const d = details[id] as { design?: object };
    return { ...d, design: { ...(d.design ?? {}), ...(placed[id] ? { folder: { scope: TEAM, id: placed[id] } } : {}) } };
  };
  return {
    docs: async () => ({ docs }),
    doc: async (id: string) => ({ ...docs.find((d) => d.id === id), files: [{ name: "", md: "Body." }], mentions: [], shared_with: [], ...detail(id) }),
    docScopes: async () => ({ scopes: [TEAM] }),
    docResults: async () => ({ days: 30, minimum: 5, enough: true, briefed: 18, large: 31, compared: 18, similar: 11, with_brief: 1.4, without_brief: 2.3 }),
    libraryFolders: async () => ({ scopes: [{ scope: TEAM, folders: [...folders] }] }),
    createLibraryFolder: async (_scope: string, name: string, visibility: "private" | "shared", _canAdd: string, repo?: string) => {
      const made = { id: name.toLowerCase(), name, visibility, repo };
      folders.push(made);
      return made;
    },
    moveDocToFolder: async (id: string, _scope: string, folder: string) => {
      placed[id] = folder;
      return {};
    },
  } as unknown as DocsClient & DaemonClient;
}
