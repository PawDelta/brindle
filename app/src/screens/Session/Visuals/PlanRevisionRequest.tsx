import { useEffect, useRef, useState } from "react";
import { DaemonError, type DaemonClient, type RevisionRequest } from "../../../api/client";
import { useAppState } from "../../../store/useStore";

type Client = Pick<DaemonClient, "planRevisionRequest" | "resolvePlanRevisionRequest">;

/* A builder's request to revise the plan it is building, answered in the session without opening the plan
   (brindle.plan_revision_requests). Mounted beside OfferChip in SessionScreen:
   - It reads again on each "visual." event of `root`. Reads and answers are counted separately: an unrelated
     event starts a read but never resets busy or drops an answer on its way.
   - It shows the plan's title, the version and the reason, an optional note, and one button each for
     [data-answer=accept] and [data-answer=decline]. Both are disabled while an answer is on its way.
   - Accepting pauses the build and opens a draft; running work keeps running and queued work waits for the
     draft. Declining sends the builder the note as its next message, and queued work keeps its place.
     Both are said before the press.
   - The note and any error belong to one request in one session: they are keyed by both, so they never show
     on, or carry over to, a later request.
   - An answer that fails shows role="alert" and keeps the note. A "stale" one (409) also reads the request again.
   - state "accepting": the person accepted already, so it offers only to finish, with no note box. */
export function PlanRevisionRequest({ client, root }: { client: Client; root: string }) {
  const [state, setState] = useState<{ root: string; asked: RevisionRequest | null } | null>(null);
  const [form, setForm] = useState<{ key: string; note: string; error: string; busy: boolean }>({ key: "", note: "", error: "", busy: false });
  const reads = useRef(0);
  const answers = useRef(0);
  const latest = useRef(root);
  latest.current = root;
  const changed = useAppState(s => s.recent.filter(e => e.root_id === root && e.kind.startsWith("visual.")).at(-1)?.id ?? 0);

  // A client that throws synchronously becomes a failed read, not a crash.
  const read = (r: string) => {
    const mine = ++reads.current;
    Promise.resolve().then(() => client.planRevisionRequest(r)).then(asked => {
      if (mine === reads.current && latest.current === r) setState({ root: r, asked });
    }, () => { if (mine === reads.current && latest.current === r) setState(null); });
  };

  useEffect(() => {
    read(root);
    return () => { ++reads.current; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [client, root, changed]);

  const asked = state?.root === root ? state.asked : null;
  if (!asked) return null;
  const accepting = asked.state === "accepting";
  const key = `${root}\n${asked.id}`;
  const current = form.key === key ? form : { key, note: "", error: "", busy: false };
  const patch = (next: Partial<typeof form>) => setForm(f => ({ ...(f.key === key ? f : { key, note: "", error: "", busy: false }), ...next }));

  const answer = async (accept: boolean) => {
    if (current.busy) return;
    const mine = ++answers.current;
    const sent = accepting ? "" : current.note;
    patch({ busy: true, error: "" });
    try {
      await Promise.resolve().then(() => client.resolvePlanRevisionRequest(root, asked, accept, sent));
      if (latest.current === root && mine === answers.current) {
        patch({ busy: false });
        read(root);
      }
    } catch (e) {
      if (latest.current === root && mine === answers.current) {
        const stale = e instanceof DaemonError && e.status === 409;
        patch({ busy: false, error: stale ? "The plan has moved on since this request. Showing the latest request." : "Couldn't send your answer. Your note is kept, so try again." });
        if (stale) read(root);
      }
    }
  };

  return <section aria-label="Plan revision request" className="flex w-full min-w-0 max-w-full flex-col gap-s1 rounded-lg border border-line p-s2 text-sm">
    <p className="min-w-0 break-words"><strong>{asked.title}</strong> <span className="text-ink-3">· version {asked.version}</span></p>
    <p className="min-w-0 break-words text-ink-2">{asked.reason}</p>
    {accepting ? <p className="min-w-0 break-words text-ink-3">You accepted this request. The draft is open; finish to send the builder your feedback.</p> : <>
      <label className="flex min-w-0 flex-col gap-s1">
        <span className="text-ink-3">Note for the builder (optional)</span>
        <textarea rows={2} className="min-w-0 w-full" value={current.note} disabled={current.busy} onChange={e => patch({ note: e.target.value })} />
      </label>
      <p className="min-w-0 break-words text-ink-3">Accepting pauses the build. Work already running keeps running, and queued work waits for the draft. Declining sends the builder your note as its next message, and its queued work keeps its place.</p>
    </>}
    <div className="flex flex-wrap gap-s1">
      <button type="button" data-answer="accept" disabled={current.busy} onClick={() => void answer(true)}>{accepting ? "Finish" : "Accept"}</button>
      {!accepting && <button type="button" data-answer="decline" disabled={current.busy} onClick={() => void answer(false)}>Decline</button>}
    </div>
    {current.error && <p role="alert" className="min-w-0 break-words text-ink-2">{current.error}</p>}
  </section>;
}
