import { useState } from "react";
import type { DaemonClient } from "../../api/client";
import type { OpenUrl } from "../../api/open";
import { title } from "../../components/ui";
import { CARD, EMPTY, PAGE_HEAD, SectionHead } from "../parts";
import { ScreenState } from "../ScreenState";
import type { Platform } from "../types";
import { ItemDraft, type Act } from "./act";
import { HandoffSheet, type Handoff } from "./Handoff";
import { ListeningTab } from "./ListeningTab";
import { OutreachTab } from "./OutreachTab";
import { CountsLine, DetailHead, NameLine, Row, Split, Tabs } from "./parts";
import type { Draft, OutreachData, OutreachDecision, Targeted, WaitingReply } from "./types";
import { useMediaOutreach } from "./useMediaData";

/* Replies: what is waiting on the person, in three tabs. Replies are the ones people wrote to the brand's account, each
   with its drafted answer to approve or edit. Listening is what the searches found, and Outreach the people the brand is
   getting to know. Where the platform won't take a reply or message from software the person sends it themselves
   ("You send"), and a hand-off sheet puts the text in their hand. */

export type RepliesTab = "replies" | "listening" | "outreach";
type Tab = RepliesTab;

const targetOf = (item: Targeted) => item.target ?? item.id;

function ReplyList({ replies, act }: { replies: WaitingReply[]; act: Act }) {
  const [picked, setPicked] = useState<string>();
  const selected = replies.find((r) => r.id === picked) ?? replies[0];
  return (
    <Split
      list={
        <section aria-label="Waiting">
          <div className="pb-3"><SectionHead count={replies.length}>Waiting for you</SectionHead></div>
          {replies.length === 0 && <p data-empty className={EMPTY}>Nobody is waiting for an answer. New replies show up here.</p>}
          <ul className={replies.length ? `${CARD} space-y-0.5 p-2` : ""}>
            {replies.map((r) => (
              <Row
                key={r.id}
                who={r.who}
                name={<NameLine who={r.who} />}
                line={r.post}
                selected={r.id === selected?.id}
                onSelect={() => setPicked(r.id)}
                tail={<><span>{r.why}</span><span className="w-12 text-right font-mono text-xs text-ink-3">{r.when}</span></>}
              />
            ))}
          </ul>
        </section>
      }
      detail={
        selected ? (
          <section key={selected.id} aria-label={`${selected.who.name}'s post`}>
            <DetailHead who={selected.who} when={selected.when} />
            <p className="mt-s2 text-[17px] leading-7">{selected.post}</p>
            <CountsLine counts={selected.counts} />
            <ItemDraft act={act} item={selected} to={selected.who} draft={selected.draft} cold={false} />
          </section>
        ) : (
          null
        )
      }
    />
  );
}

export function MediaReplies({ client, ...props }: { client: DaemonClient; initial?: RepliesTab; openUrl?: OpenUrl }) {
  const { data, busy, error, failure, update, reload } = useMediaOutreach(client);
  if (!data) return <ScreenState title="Replies" failure={failure} loading={!failure} client={client} onSignedIn={reload} />;
  return <RepliesView {...props} data={data} busy={busy} error={error}
    onDecision={(id, decision) => update((api) => api.decideMediaOutreachTarget(id, decision))} />;
}

export function RepliesView({ data, initial = "replies", onDecision, busy, error, openUrl }: {
  data: OutreachData;
  initial?: RepliesTab;
  onDecision?(id: string, decision: OutreachDecision): Promise<boolean>;
  busy?: boolean;
  error?: string;
  openUrl?: OpenUrl;
}) {
  const [tab, setTab] = useState<Tab>(initial);
  const [handoff, setHandoff] = useState<Handoff | null>(null);
  const [edits, setEdits] = useState<Record<string, string>>({});
  const { replies, leads, prospects } = data;
  const editKey = (item: Targeted, draft: Draft) => JSON.stringify([targetOf(item), draft.revision]);
  const textOf = (item: Targeted, draft: Draft) => edits[editKey(item, draft)] ?? draft.text;
  const act: Act = {
    busy,
    text: textOf,
    setText: (item, draft, text) => setEdits((current) => ({ ...current, [editKey(item, draft)]: text })),
    brand: (platform: Platform, draft) => {
      const pace = data.pacing.find((p) => p.platform === platform);
      return draft.accountHandle
        ? { name: draft.accountHandle, handle: "" }
        : { name: pace?.handle ?? "Your account", handle: "" };
    },
    approve: (item, draft) => {
      if (draft.revision === undefined) return;
      const text = textOf(item, draft);
      void onDecision?.(targetOf(item), text === draft.text
        ? { action: "approve", revision: draft.revision }
        : { action: "edit", revision: draft.revision, text });
    },
    skip: (item, draft) => void onDecision?.(targetOf(item), { action: "skip", revision: draft.revision }),
    send: setHandoff,
  };
  const sent = async (h: Handoff) => {
    if (!onDecision) {
      setHandoff(null);
    } else if (h.revision !== undefined && await onDecision(targetOf(h.item), { action: "sent", revision: h.revision, text: h.text })) {
      setHandoff((current) => current === h ? null : current);
    }
  };

  return (
    <div className="relative flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <div className="flex flex-wrap items-center gap-x-s3 gap-y-s1">
          <h1 className={title}>Replies</h1>
          <Tabs<Tab>
            label="Replies views"
            value={tab}
            onChange={setTab}
            tabs={[
              { id: "replies", label: "Replies", count: replies.length },
              { id: "listening", label: "Listening", count: leads.length },
              { id: "outreach", label: "Outreach", count: prospects.length },
            ]}
          />
        </div>
      </div>
      {error && !handoff && <p role="alert" className="px-3 text-sap">{error}</p>}
      {tab === "replies" && <ReplyList replies={replies} act={act} />}
      {tab === "listening" && <ListeningTab leads={leads} searches={data.searches} setAside={data.setAside} act={act} />}
      {tab === "outreach" && <OutreachTab prospects={prospects} pacing={data.pacing} closed={data.closed} act={act} />}
      {handoff && <HandoffSheet handoff={handoff} onSent={sent} onClose={() => setHandoff(null)} openUrl={openUrl} busy={busy} error={error} />}
    </div>
  );
}
