/* One read of each of the Library's lists per open (F-library-rules-6). The Library's rail (the
   sidebar's counts) and its own list or board ask the daemon for the same things as they mount: the
   designs, the folders, each design's record and their work items. Each such read costs the person
   server calls (the daemon asks the server once per scope they read), against a limit of 120 Library
   reads a minute across all their devices, so the views share them: a read asked for while the same
   read is still in flight, at the same generation, is that read. One that has settled is never
   reused, so the next open, or a scope picked, reads afresh.

   `generation` includes the sign-in key and the caller's count of the changes that make the Library read again
   (libraryReader's libraryChanged, a plan's events): a read asked for after one never joins one
   asked for before it, so a change is always read.

   The key leaves out `repo`: the daemon lists the signed-in person's Library, the same whichever repo
   asks (the rail asks with none). */

import type { ChatOrderDTO } from "../store/chat";
import type { ChatAccount } from "../store/chatAccount";
import type { AnalysisDoc, AnalysisDocDetail, DaemonClient, DocScope, DocsQuery, FolderGroup } from "./client";

const inFlight = new WeakMap<object, Map<string, Promise<unknown>>>();

/* `read()`'s answer, or that of the same key's read still in flight. */
export function shared<T>(client: object, key: string, read: () => Promise<T>): Promise<T> {
  let reads = inFlight.get(client);
  if (!reads) inFlight.set(client, (reads = new Map()));
  const had = reads.get(key);
  if (had) return had as Promise<T>;
  const all = reads;
  const got = read();
  all.set(key, got);
  const done = () => { if (all.get(key) === got) all.delete(key); };
  got.then(done, done);
  return got;
}

const queryKey = ({ repo: _repo, ...query }: DocsQuery) =>
  JSON.stringify(Object.entries(query).filter(([, v]) => v !== undefined && v !== false).sort(([a], [b]) => a.localeCompare(b)));

export const sharedDocs = (client: Pick<DaemonClient, "docs">, query: DocsQuery, generation: string): Promise<{ docs: AnalysisDoc[] }> =>
  shared(client, `docs|${generation}|${queryKey(query)}`, () => client.docs(query));

export const sharedFolders = (client: Pick<DaemonClient, "libraryFolders">, generation: string): Promise<{ scopes: FolderGroup[] }> =>
  shared(client, `folders|${generation}`, () => client.libraryFolders());

/* One design's record (libraryStages.loadRecords), shared. */
export const sharedDoc = (client: Pick<DaemonClient, "doc">, id: string, repo: string | undefined, generation: string): Promise<AnalysisDocDetail> =>
  shared(client, `doc|${generation}|${id}`, () => client.doc(id, repo));

/* One request of designs' work items (libraryStages.loadWorkItems), shared. */
export const sharedWorkItems = (client: Pick<DaemonClient, "libraryWorkItems">, ids: string[], repo: string | undefined, generation: string) =>
  shared(client, `work|${generation}|${ids.join(",")}`, () => client.libraryWorkItems(ids, repo));

/* The scopes the person reads, and a channel's board order and Active work: a view that mounts again at
   once (the Library opened on a stage, then its card) asks again while the first ask is out. */
export const sharedScopes = (client: Pick<DaemonClient, "docScopes">, repo: string | undefined, signIn: string): Promise<{ scopes: DocScope[] }> =>
  shared(client, `scopes|${signIn}|${repo ?? ""}`, () => client.docScopes(repo));

export const sharedOrder = (client: Pick<DaemonClient, "chatOrder">, conv: string, account: ChatAccount, membership = 0): Promise<ChatOrderDTO> =>
  shared(client, JSON.stringify(["order", account, conv, membership]), () => client.chatOrder(conv, account));

export const sharedChatWork = (client: Pick<DaemonClient, "chatWork">, conv: string, account: ChatAccount, membership = 0): ReturnType<DaemonClient["chatWork"]> =>
  shared(client, JSON.stringify(["chat-work", account, conv, membership]), () => client.chatWork(conv, account));

export const sharedChatLibraryLinks = (client: Pick<DaemonClient, "chatLibraryLinks">, doc: string, generation: number, account: ChatAccount): ReturnType<DaemonClient["chatLibraryLinks"]> =>
  shared(client, JSON.stringify(["chat-library-links", account, generation, doc]), () => client.chatLibraryLinks(doc, account));
