import { useEffect, useRef, useState } from "react";
import { DaemonError, type DaemonClient, type RevisionRequest } from "../../../api/client";
import { useAppState } from "../../../store/useStore";

type Client = Pick<DaemonClient, "planRevisionRequest" | "resolvePlanRevisionRequest">;

/* A builder's request to revise the plan it is building, answered in the session without opening the plan
   (brindle.plan_revision_requests). Mounted beside OfferChip in SessionScreen:
   - It reads again on each "visual." event of `root`, and drops a read or answer that arrives for another
     session or after a newer one started.
   - It shows the plan's title, the version and the reason, an optional note, and one button each for
     [data-answer=accept] and [data-answer=decline]. Both are disabled while an answer is on its way.
   - Accepting pauses the build and opens a draft; declining sends the builder the note as its next message.
     Both consequences are said before the press.
   - An answer that fails shows role="alert" and keeps the note. A "stale" one (409) also reads the request again.
   - state "accepting": the person accepted already, so it offers only to finish, with no note box. */
export function PlanRevisionRequest({ client, root }: { client: Client; root: string }) {
  const [state, setState] = useState<{ root: string; asked: RevisionRequest | null } | null>(null);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const seq = useRef(0);
  const latest = useRef(root);
  latest.current = root;
  const changed = useAppState(s => s.recent.filter(e => e.root_id === root && e.kind.startsWith("visual.")).at(-1)?.id ?? 0);

  const read = (r: string) => {
    const mine = ++seq.current;
    client.planRevisionRequest(r).then(asked => {
      if (mine === seq.current && latest.current === r) setState({ root: r, asked });
    }, () => { if (mine === seq.current && latest.current === r) setState(null); });
  };

  useEffect(() => {
    setBusy(false);
    setError("");
    read(root);
    return () => { ++seq.current; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [client, root, changed]);

  const asked = state?.root === root ? state.asked : null;
  if (!asked) return null;
  const accepting = asked.state === "accepting";

  const answer = async (accept: boolean) => {
    if (busy) return;
    const mine = ++seq.current;
    setBusy(true);
    setError("");
    try {
      await client.resolvePlanRevisionRequest(root, asked, accept, accepting ? "" : note);
      if (latest.current === root && mine === seq.current) {
        setBusy(false);
        read(root);
      }
    } catch (e) {
      if (latest.current === root && mine === seq.current) {
        setBusy(false);
        if (e instanceof DaemonError && e.status === 409) {
          setError("The plan has moved on since this request. Showing the latest request.");
          read(root);
        } else {
          setError("Couldn't send your answer. Your note is kept, so try again.");
        }
      }
    }
  };

  return <section aria-label="Plan revision request" className="flex min-w-0 max-w-full flex-col gap-s1 rounded-lg border border-line p-s2 text-sm">
    <p className="min-w-0 break-words"><strong>{asked.title}</strong> <span className="text-ink-3">· version {asked.version}</span></p>
    <p className="min-w-0 break-words text-ink-2">{asked.reason}</p>
    {accepting ? <p className="min-w-0 break-words text-ink-3">You accepted this request. The draft is open; finish to send the builder your feedback.</p> : <>
      <label className="flex min-w-0 flex-col gap-s1">
        <span className="text-ink-3">Note for the builder (optional)</span>
        <textarea rows={2} className="min-w-0 w-full" value={note} disabled={busy} onChange={e => setNote(e.target.value)} />
      </label>
      <p className="min-w-0 break-words text-ink-3">Accepting pauses the build, and work already running stops where it is. Work still queued waits for the draft. Declining sends the builder your note as its next message, and its queued work keeps its place.</p>
    </>}
    <div className="flex flex-wrap gap-s1">
      <button type="button" data-answer="accept" disabled={busy} onClick={() => void answer(true)}>{accepting ? "Finish" : "Accept"}</button>
      {!accepting && <button type="button" data-answer="decline" disabled={busy} onClick={() => void answer(false)}>Decline</button>}
    </div>
    {error && <p role="alert" className="min-w-0 break-words text-ink-2">{error}</p>}
  </section>;
}
