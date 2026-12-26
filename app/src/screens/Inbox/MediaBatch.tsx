import { useRef, useState } from "react";
import type { DaemonClient } from "../../api/client";
import type { InboxItemDTO, MediaDraftDTO } from "../../api/schema";

const platforms: Record<string, string> = { x: "X", bluesky: "Bluesky", linkedin: "LinkedIn" };
type DraftAction = "media-approve" | "media-edit" | "media-skip";
type Connection = { client: DaemonClient; refresh: () => Promise<void> };

export function MediaBatch({ item, client, refresh }: Connection & { item: InboxItemDTO }) {
  const batch = item.request_id;
  if (!batch) return null;
  return (item.media_stories ?? []).map((story) => (
    <section key={story.id} className="space-y-2">
      <h3 className="font-medium">{story.title}</h3>
      {story.drafts.map((draft) => (
        <MediaDraft key={`${draft.id}:${draft.revision}`} batch={batch} draft={draft} client={client} refresh={refresh} />
      ))}
    </section>
  ));
}

function MediaDraft({ batch, draft, client, refresh }: Connection & { batch: string; draft: MediaDraftDTO }) {
  const [edit, setEdit] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const inFlight = useRef(false);
  const platform = platforms[draft.platform] ?? draft.platform;
  const act = async (action: DraftAction) => {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setError(null);
    try {
      await client.inboxAction(batch, action, {
        draft_id: draft.id, revision: draft.revision,
        ...(action === "media-edit" ? { text: edit } : {}),
      });
      setEdit(null);
      await refresh();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  };
  return (
    <div className="space-y-2 border-b border-line pb-2">
      <h4 className="text-xs font-medium text-ink-2">{platform}</h4>
      {edit === null ? <p className="whitespace-pre-wrap break-words">{draft.text}</p> : (
        <div className="iq-box">
          <textarea aria-label={`${platform} draft`} rows={4} value={edit} disabled={busy}
            onChange={(event) => setEdit(event.target.value)} />
        </div>
      )}
      {error && <p role="alert" className="text-fail">{error}</p>}
      <div className="iq-acts">
        {edit === null ? <>
          <button type="button" className="btn btn-primary text-xs" disabled={busy} onClick={() => void act("media-approve")}>Approve</button>
          <button type="button" className="btn btn-secondary text-xs" disabled={busy} onClick={() => setEdit(draft.text)}>Edit</button>
          <button type="button" className="btn btn-quiet text-xs" disabled={busy} onClick={() => void act("media-skip")}>Skip</button>
        </> : <>
          <button type="button" className="btn btn-primary text-xs" disabled={busy || !edit.trim()} onClick={() => void act("media-edit")}>Save edit</button>
          <button type="button" className="btn btn-quiet text-xs" disabled={busy} onClick={() => { setEdit(null); setError(null); }}>Cancel</button>
        </>}
      </div>
    </div>
  );
}
