import { useEffect, useRef, useState } from "react";
import { DaemonError, type DaemonClient, type RevisionRequest } from "../../../api/client";
import { useAppState } from "../../../store/useStore";

type Client = Pick<DaemonClient, "planRevisionRequests" | "resolvePlanRevisionRequest">;
/* `note` is null until the person types here: the box then shows the note the request keeps. */
type Form = { note: string | null; error: string; busy: boolean };
const BLANK: Form = { note: null, error: "", busy: false };
/* Refusals whose own message says what to do about them. */
const EXPLAINED = new Set(["library_refused", "draft_unsupported", "unsent", "not_sharer"]);

/* A builder's requests to revise the plans it is building, each answered in the session without opening the plan
   (brindle.plan_revision_requests). Mounted as its own row under the session header in SessionScreen:
   - It reads again on each "visual." event of `root` and each snapshot applied. Reads are counted apart from answers, so an unrelated
     event never discards an answer in flight.
   - It shows every request of the session, so the one an Inbox row names is always there to answer.
   - Each shows the plan's title, the version and the reason, an optional note, and one button each for
     [data-answer=accept] and [data-answer=decline]. Both are disabled while an answer is on its way.
   - Accepting pauses the build and opens a draft; running work keeps running and queued work waits for the
     draft. Declining sends the builder the note as its next message, and queued work keeps its place.
     Both are said before the press.
   - Each request keeps its own note, error and busy state, keyed by session and request id, so they never
     show on, or carry over to, a later request. An answer settles under its own key even if the person has
     since switched session, and the screen only re-reads when the session is still the one shown.
   - An answer that fails shows role="alert" and keeps the note. A "stale" one (409) also reads the request again
     and says so at session level, because the request it refers to may have been replaced.
   - state "accepting": the person accepted already, so it offers only to finish, with no note box. Its draft may
     not be open yet, so it doesn't say that it is. If the Library turns out not to be able to open one, the
     request comes back as "open" with the note it kept, which the box shows. */
export function PlanRevisionRequest({ client, root }: { client: Client; root: string }) {
  const [state, setState] = useState<{ root: string; asked: RevisionRequest[] } | null>(null);
  const [forms, setForms] = useState<Record<string, Form>>({});
  const [notice, setNotice] = useState<{ root: string; id: string; text: string } | null>(null);
  const reads = useRef(0);
  const latest = useRef(root);
  latest.current = root;
  const changed = useAppState(s => s.recent.filter(e => e.root_id === root && e.kind.startsWith("visual.")).at(-1)?.id ?? 0);

  // A recovery after missed events brings no event of its own.
  const recovered = useAppState(s => s.snapshotVersion);

  // A client that throws synchronously becomes a failed read, not a crash. Resolves with the requests read,
  // or undefined when this read was superseded or the session is no longer shown.
  const read = (r: string): Promise<RevisionRequest[] | undefined> => {
    const mine = ++reads.current;
    return Promise.resolve().then(() => client.planRevisionRequests(r)).then(asked => {
      if (mine !== reads.current || latest.current !== r) return undefined;
      setState({ root: r, asked });
      return asked;
    }, () => {
      if (mine === reads.current && latest.current === r) setState(null);
      return undefined;
    });
  };

  useEffect(() => {
    void read(root);
    return () => { ++reads.current; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [client, root, changed, recovered]);

  const formOf = (asked: RevisionRequest) => {
    const key = `${root}\n${asked.id}`;
    const form = forms[key] ?? BLANK;
    return { key, form, note: form.note ?? asked.note ?? "", accepting: asked.state === "accepting" };
  };
  const update = (key: string, next: Partial<Form>) => setForms(f => ({ ...f, [key]: { ...(f[key] ?? BLANK), ...next } }));

  const answer = async (asked: RevisionRequest, accept: boolean) => {
    const { key, form, note, accepting } = formOf(asked);
    if (form.busy) return;
    const sent = accepting ? "" : note;
    update(key, { busy: true, error: "" });
    try {
      await Promise.resolve().then(() => client.resolvePlanRevisionRequest(root, asked, accept, sent));
      setNotice(n => (n?.root === root ? null : n));
      update(key, { busy: false, note: null });
      if (latest.current === root) await read(root);
    } catch (e) {
      const stale = e instanceof DaemonError && e.code === "stale";
      const error = e instanceof DaemonError && (e.status === 400 || EXPLAINED.has(e.code))
        ? e.message
        : "Couldn't send your answer. Your note is kept, so try again.";
      update(key, { busy: false, error: stale ? "" : error });
      if (stale && latest.current === root) {
        const next = (await read(root))?.find(r => r.plan_id === asked.plan_id);
        // Keyed to the request the re-read shows, so it never appears on a later, different request.
        setNotice(next && latest.current === root ? { root, id: next.id, text: "The plan has moved on since this request. Showing the latest request." } : null);
      }
    }
  };

  return <>{(state?.root === root ? state.asked : []).map(asked => {
    const { key, form, note, accepting } = formOf(asked);
    return <section key={asked.id} aria-label="Plan revision request" data-request={asked.id} className="flex w-full min-w-0 max-w-full flex-col gap-s1 border-b border-line px-s2 py-s1 text-sm">
    <p className="min-w-0 break-words"><strong>{asked.title}</strong> <span className="text-ink-3">· version {asked.version}</span></p>
    <p className="min-w-0 break-words text-ink-2">{asked.reason}</p>
    {accepting ? <p className="min-w-0 break-words text-ink-3">You accepted this request, and queued work waits. brindle keeps trying to open the draft and send the builder your feedback; Finish tries now.</p> : <>
      <label className="flex min-w-0 flex-col gap-s1">
        <span className="text-ink-3">Note for the builder (optional)</span>
        <textarea rows={2} className="min-w-0 w-full" value={note} disabled={form.busy} onChange={e => update(key, { note: e.target.value })} />
      </label>
      <p className="min-w-0 break-words text-ink-3">Accepting pauses the build. Work already running keeps running, and queued work waits for the draft. Declining sends the builder your note as its next message, and its queued work keeps its place.</p>
    </>}
    <div className="flex flex-wrap gap-s1">
      <button type="button" data-answer="accept" disabled={form.busy} onClick={() => void answer(asked, true)}>{accepting ? "Finish" : "Accept"}</button>
      {!accepting && <button type="button" data-answer="decline" disabled={form.busy} onClick={() => void answer(asked, false)}>Decline</button>}
    </div>
    {form.error && <p role="alert" className="min-w-0 break-words text-ink-2">{form.error}</p>}
    {notice?.root === root && notice.id === asked.id && <p role="status" className="min-w-0 break-words text-ink-2">{notice.text}</p>}
  </section>;
  })}</>;
}
