import { useEffect, useRef, useState } from "react";
import { DaemonError, type DaemonClient, type TrackerLink, type WorkItemLink } from "../../api/client";
import { openExternal } from "../../api/open";
import { parseDeepLink, parseDocLink } from "../../lib/deeplink";
import { useLibraryDocChanges } from "../../store/libraryReader";
import { isPlanDoc } from "./libraryStages";
import { useLibraryChat } from "./useLibraryChat";

export type TaskAttachmentClient = Partial<Pick<DaemonClient,
  "doc" | "chatLibraryLinks" | "shareLinkDesign" | "writeSharedDesign" | "designWorkItems" | "linkWorkItem">>;

type Link =
  | { kind: "pull"; url: string; title: string }
  | { kind: "share"; url: string; token: string }
  | { kind: "doc"; url: string; doc: string; org: string | null };

function attachment(raw: string): Link | undefined {
  const doc = parseDocLink(raw);
  if (doc) return { ...doc, url: raw };
  const url = raw.replace(/^https:\/\/plans\.pawdelta\.com\//, "brindle://plan/");
  const plan = parseDeepLink(url);
  if (plan) return { kind: "share", url, token: plan.token };
  const pull = /^https:\/\/github\.com\/([\w.-]+\/[\w.-]+)\/pull\/([1-9]\d*)(?:[/?#]|$)/i.exec(raw);
  if (pull) return { kind: "pull", title: `${pull[1]} #${pull[2]}`, url: `https://github.com/${pull[1]}/pull/${pull[2]}` };
  const azure = /^(https:\/\/dev\.azure\.com\/[\w.%~-]+\/[\w.%~-]+\/_git\/([\w.%~-]+)\/pullrequest\/([1-9]\d*))(?:[/?#]|$)/i.exec(raw);
  if (azure) return { kind: "pull", title: `${azure[2]} #${azure[3]}`, url: azure[1] };
}

const linkStyle = "text-left underline decoration-line-strong underline-offset-4 hover:decoration-current";

function AttachedPlan({ link, client, onOpen }: {
  link: Exclude<Link, { kind: "pull" }>; client: TaskAttachmentClient; onOpen(url: string): void;
}) {
  const chat = useLibraryChat();
  const id = link.kind === "doc" ? link.doc : undefined;
  const org = link.kind === "doc" ? link.org : undefined;
  const token = link.kind === "share" ? link.token : undefined;
  const generation = useLibraryDocChanges(id ?? "");
  const [resolved, setResolved] = useState<{ title: string; closed?: string; chat: typeof chat; generation: number }>();
  const [asked, setAsked] = useState<"sending" | "sent" | "failed">();
  const asking = useRef(false);
  useEffect(() => {
    let live = true;
    const show = (value: { title: string; closed?: string }) => {
      if (live && (!chat || chat.fresh())) setResolved({ ...value, chat, generation });
    };
    if (token) {
      // A share link is resolved by the Library, which checks the link's own sharing policy.
      void client.shareLinkDesign?.(token).then((design) => show({ title: design.title }), () => undefined);
    } else if (id && (!org || org === chat?.account.org)) {
      void client.doc?.(id).then((doc) => {
        const shared = [doc.scope, ...(doc.scopes ?? []), ...(doc.shared_with ?? [])]
          .some((scope) => scope?.kind === "group" || scope?.kind === "org")
          || doc.shared_with?.some((scope) => scope.kind === "user");
        if (shared && !doc.draft && !doc.local_only && (doc.kind === "plan" || isPlanDoc(doc, doc)) && doc.title) show({ title: doc.title });
      }, async (error: unknown) => {
        if (!live || !chat?.fresh() || !(error instanceof DaemonError) || ![403, 404].includes(error.status)) return;
        const got = await client.chatLibraryLinks?.(id, chat.account).catch(() => undefined);
        if (!live || !chat.fresh()) return;
        const named = got?.links.find((row) => row.doc === id && row.access === false
          && (row.kind === "plan" || row.kind === "design"));
        if (named?.title) show({ title: named.title, closed: id });
      });
    }
    return () => { live = false; };
  }, [client, id, org, token, chat, generation]);
  const plan = resolved?.chat === chat && resolved.generation === generation ? resolved : undefined;
  if (!plan) return null;
  const ask = async (id: string) => {
    if (!client.writeSharedDesign || asking.current || asked === "sent" || !chat?.fresh()) return;
    asking.current = true;
    setAsked("sending");
    try {
      await client.writeSharedDesign(id, "access-requests", { role: "comment" }, chat.account);
      setAsked("sent");
    } catch {
      setAsked("failed");
    } finally {
      asking.current = false;
    }
  };
  return <li className="min-w-0 break-words">
    {plan.closed ? <>
      <div className="text-ink-2">{plan.title}</div>
      <button type="button" disabled={!client.writeSharedDesign || asked === "sending" || asked === "sent"}
        className={`${linkStyle} text-xs text-ink-3`} onClick={() => void ask(plan.closed!)}>
        {asked === "sent" ? "Access requested" : "Ask for access"}
      </button>
      {asked === "failed" && <div role="alert" className="text-xs text-ink-2">Couldn’t request access.</div>}
    </> : <button type="button" className={linkStyle} onClick={() => onOpen(link.url)}>{plan.title}</button>}
  </li>;
}

const itemName = (item: TrackerLink) => item.tracker === "jira" ? "Jira" : "Azure DevOps";

export function TaskAttachments({ client, doc, repo, item, texts, localOnly, canLink, onOpen }: {
  client: TaskAttachmentClient; doc: string; repo?: string; item?: WorkItemLink | null;
  texts: string[]; localOnly: boolean; canLink: boolean; onOpen(url: string): void;
}) {
  const urls = [...new Set(texts.flatMap((text) => text.match(/(?:https:\/\/|brindle:\/\/)[^\s<>")\]]+/g) ?? [])
    .map((url) => url.replace(/[.,;!?]+$/, "")))];
  const links = new Map<string, Link>();
  for (const url of urls) {
    const link = attachment(url);
    if (link) links.set(link.kind === "share" ? `share:${link.token}` : link.kind === "doc" ? `doc:${link.org ?? ""}/${link.doc}` : link.url, link);
  }
  const [tracker, setTracker] = useState<TrackerLink | null>(null);
  const [linking, setLinking] = useState(false);
  const [input, setInput] = useState("");
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const writing = useRef(false);
  const read = useRef(0);
  useEffect(() => {
    if (localOnly || !client.designWorkItems) return;
    const version = ++read.current;
    void client.designWorkItems(doc, repo).then((result) => {
      if (version === read.current) setTracker(result.epic ?? result.items?.find((link) => link.target.kind === "design") ?? null);
    }, () => undefined);
    return () => { read.current++; };
  }, [client, doc, repo, localOnly]);
  const attach = async () => {
    const key = input.trim();
    if (!key || localOnly || !canLink || !client.linkWorkItem || writing.current) return;
    writing.current = true;
    setBusy(true);
    setFailed(false);
    try {
      const linked = await client.linkWorkItem(doc, key, { kind: "design" }, repo);
      read.current++;
      setTracker(linked);
      setInput("");
      setLinking(false);
    } catch {
      setFailed(true);
    } finally {
      writing.current = false;
      setBusy(false);
    }
  };
  const heading = tracker?.title || item?.title;
  const detail = tracker ? `${itemName(tracker)} ${tracker.display}` : item?.key;
  const status = tracker?.state ?? item?.state;
  return <section aria-label="Attached" className="grid gap-2.5">
    <div className="flex items-baseline justify-between gap-2 text-xs">
      <h3 className="font-medium text-ink-3">Attached</h3>
      {!localOnly && canLink && client.linkWorkItem && <button type="button" className={linkStyle} aria-expanded={linking}
        onClick={() => setLinking(!linking)}>Attach</button>}
    </div>
    {linking && !localOnly && canLink && <form className="grid gap-1.5" onSubmit={(event) => { event.preventDefault(); void attach(); }}>
      <input aria-label="Work item" value={input} disabled={busy} onChange={(event) => setInput(event.target.value)}
        className="rounded border border-line-strong bg-field px-2 py-1" placeholder="Jira or Azure item" />
      <button type="submit" className={`${linkStyle} justify-self-start`} disabled={busy || !input.trim()}>Link work item</button>
      {failed && <p role="alert" className="text-xs text-ink-2">Couldn’t link the work item.</p>}
    </form>}
    <ul className="space-y-2.5">
      {detail && <li className="break-words">
        {heading && (tracker?.url && /^https?:\/\//i.test(tracker.url)
          ? <button type="button" className={linkStyle} onClick={() => void openExternal(tracker.url!)}>{heading}</button>
          : <div>{heading}</div>)}
        <div className={heading ? "text-xs text-ink-3" : undefined}>{[detail, status].filter(Boolean).join(" · ")}</div>
      </li>}
      {[...links].reverse().map(([key, link]) => link.kind === "pull"
        ? <li key={key}><button type="button" className={linkStyle} onClick={() => void openExternal(link.url)}>{link.title}</button></li>
        : <AttachedPlan key={key} link={link} client={client} onOpen={onOpen} />)}
    </ul>
  </section>;
}
