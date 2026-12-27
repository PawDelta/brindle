import { useContext, useEffect, useState, useSyncExternalStore } from "react";
import { DaemonError } from "../../api/errors";
import type { MediaTopicDecisionDTO, MediaTopicsDTO } from "../../api/schema";
import { StoreContext } from "../../store/useStore";
import { machine } from "../../lib/platform";
import { SparkleIcon, TagIcon } from "../icons";
import { MediaCard, SectionHead } from "../parts";
import { PLATFORM_NAMES, type Platform } from "../types";

type Decide = (id: string, decision: MediaTopicDecisionDTO["decision"]) => Promise<void>;
type Draft = (id: string) => Promise<"queued" | void>;
type Notice = { text: string; failed: boolean; queuedAfter?: number };
const noSubscription = () => () => {};

/* Today's shortlist of story ideas. Accepting or dismissing records interest and drafts nothing. An accepted idea
   offers "Draft this", which Media then writes on this Mac and opens in the composer. */
export function SuggestedTopics({ suggestions, onDecide, onDraft }: MediaTopicsDTO & { onDecide?: Decide; onDraft?: Draft }) {
  const [busy, setBusy] = useState<string | null>(null);
  const [notices, setNotices] = useState<Record<string, Notice | undefined>>({});
  const store = useContext(StoreContext);
  const events = useSyncExternalStore(store?.subscribe ?? noSubscription, () => store?.getState().recent ?? null);
  useEffect(() => {
    let updated = notices;
    for (const event of events ?? []) {
      const { suggestionId, error } = event.payload;
      if (event.kind !== "media.topic_draft_finished" || typeof suggestionId !== "string") continue;
      const pending = updated[suggestionId]?.queuedAfter;
      if (pending === undefined || event.id <= pending) continue;
      const failed = typeof error === "string";
      updated = { ...updated, [suggestionId]: { text: failed ? error : "Draft ready in Posts.", failed } };
    }
    if (updated !== notices) setNotices(updated);
  }, [events, notices]);
  const run = async (id: string, draft: boolean, act: () => Promise<"queued" | void>) => {
    if (busy) return;
    const queuedAfter = store?.getState().lastEventId ?? 0;
    const notify = (notice?: Notice) => setNotices((current) => ({ ...current, [id]: notice }));
    setBusy(id);
    notify();
    try {
      if (await act() === "queued") {
        notify({ text: "Encore will draft this next, after the current pass.", failed: false, queuedAfter });
      }
    } catch (error) {
      if (draft && error instanceof DaemonError && error.code === "media_target_omitted") {
        notify({ text: error.message, failed: false });
      } else {
        notify({ failed: true, text: draft ? "Encore couldn’t prepare a draft yet. Try again." : "That did not save. Try again." });
      }
    } finally {
      setBusy(null);
    }
  };
  return (
    <MediaCard as="section" aria-label="Suggested topics" className="mt-s4 px-s3 py-s2">
      <SectionHead>Suggested topics</SectionHead>
      {suggestions.length === 0 ? (
        <p className="mt-s1 text-sm text-ink-3">No suggestions yet.</p>
      ) : (
        <ol className="mt-s1 divide-y divide-line">
          {suggestions.map(({ id, title, reason, choices, decision }) => {
            const platform = PLATFORM_NAMES[choices.platform as Platform] ?? choices.platform;
            const drafting = busy === id;
            const notice = notices[id];
            return (
              <li key={id} className="flex items-start gap-3 py-3 last:pb-0">
                <span aria-hidden className="grid size-9 shrink-0 place-items-center rounded-xl bg-canvas text-ink-2">
                  <TagIcon size={16} />
                </span>
                <div className="flex min-w-0 flex-1 flex-wrap items-baseline justify-between gap-x-s2 gap-y-0.5">
                  <p className="min-w-0 break-words text-sm font-medium">{title}</p>
                  <span className="text-xs text-ink-3">{platform} · <span className="capitalize">{choices.format}</span></span>
                  <p className="basis-full break-words text-[13px] leading-5 text-ink-3">{reason}</p>
                  {notice && (
                    <p role={notice.failed ? "alert" : "status"} className={`basis-full text-xs ${notice.failed ? "text-fail" : "text-ink-2"}`}>
                      {notice.text}
                    </p>
                  )}
                </div>
                {decision === "accepted" ? (
                  onDraft && (
                    <button type="button" className="btn btn-secondary shrink-0 gap-1.5" disabled={busy !== null}
                      onClick={() => void run(id, true, () => onDraft(id))}>
                      <SparkleIcon size={14} />{drafting ? `Drafting on your ${machine()}…` : "Draft this"}
                    </button>
                  )
                ) : (
                  onDecide && (
                    <div className="flex shrink-0 items-center gap-1">
                      <button type="button" className="btn btn-quiet" disabled={busy !== null} onClick={() => void run(id, false, () => onDecide(id, "dismissed"))}>Dismiss</button>
                      <button type="button" className="btn btn-secondary" disabled={busy !== null} onClick={() => void run(id, false, () => onDecide(id, "accepted"))}>Accept</button>
                    </div>
                  )
                )}
              </li>
            );
          })}
        </ol>
      )}
    </MediaCard>
  );
}
