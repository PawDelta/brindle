/* Passing a teammate's note on to your own supervisors, from its Inbox card (UC-23; mock.html's inbox
   screen): to one session or all of them, as information (the default) or as your instruction, or you
   answer it yourself. The daemon tells the session and records for the channel where it went. */

import { useEffect, useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import type { InboxItemDTO } from "../../api/schema";
import { button, field, mono, quiet } from "../../components/ui";
import { passedOn, savePassedOn, type PassedOn } from "../../store/storage";
import { useAppState } from "../../store/useStore";
import { sessionHandle } from "../Chat/ActiveWork";

type How = "information" | "instruction";
interface Own { root: string; tag: string; handle: string; goal: string }

const asHow = (how: How) => (how === "instruction" ? "as an instruction" : "as information");

/* Cards whose pass-on is on its way, each with how it ends (the error, if it failed): a card hidden and
   shown again waits for it, and sends nothing itself. */
const sending = new Map<string, Promise<string | null>>();

export function PassOn({ item, client, onSee }: { item: InboxItemDTO; client: DaemonClient; onSee?(): void }): ReactElement {
  const chat = item.chat!;
  const person = useAppState((s) => s.chat.me?.sub ?? null);
  const key = `${chat.org}:${item.item_key ?? chat.key}`;
  const [kept, setKept] = useState<PassedOn>(() => passedOn(key, person));
  const [own, setOwn] = useState<Own[]>([]);
  const [how, setHow] = useState<How>("information");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // The person's sessions in the channel's Active work, on this machine.
  useEffect(() => {
    let live = true;
    client.chatWork(chat.conv).then((got) => {
      if (!live) return;
      setOwn((got.people ?? []).flatMap((p) => p.sessions.filter((r) => r.mine && r.root_id).map((r) =>
        ({ root: r.root_id!, tag: r.tag || r.session || "", handle: sessionHandle(p.handle ?? "", r.tag, r.session), goal: r.goal ?? "" }))));
    }, (e) => { if (live) setError(e instanceof Error ? e.message : String(e)); });
    return () => { live = false; };
  }, [client, chat.conv]);

  // A send another showing of this card started: its buttons wait, then show what became of it.
  useEffect(() => {
    const going = sending.get(key);
    if (!going) return;
    let live = true;
    setBusy(true);
    void going.then((failed) => {
      if (!live) return;
      setKept(passedOn(key, person));
      setError(failed);
      setBusy(false);
    });
    return () => { live = false; };
  }, [key, person]);

  const keep = (next: PassedOn) => {
    savePassedOn(key, next, person);
    setKept(next);
  };

  const pass = async (to: Own[]) => {
    if (sending.has(key)) return;
    let end!: (failed: string | null) => void;
    sending.set(key, new Promise((resolve) => { end = resolve; }));
    let failed: string | null = null;
    setBusy(true);
    setError(null);
    const done = [...kept.done];
    let left = to.map((s) => s.root);
    try {
      for (const s of to) {
        await client.chatSessionTell(s.root, { conv: chat.conv, seq: chat.seq!, ...(chat.root ? { root: chat.root } : {}), as: how });
        done.push({ root: s.root, handle: s.handle, how });
        left = left.filter((r) => r !== s.root);
        keep({ done: [...done], left });
      }
    } catch (e) {
      failed = e instanceof Error ? e.message : String(e);
      setError(failed);
    } finally {
      sending.delete(key);
      end(failed);
      setBusy(false);
    }
  };

  const rest = own.filter((s) => !kept.done.some((d) => d.root === s.root));
  const offer = !kept.mine && (kept.done.length === 0 || !!kept.left?.length);
  const state = kept.mine ? "mine" : offer ? "offer" : "passed";
  const size = "px-s1 py-0.5 text-xs";
  return (
    <div className="flex flex-wrap items-center gap-1 px-[46px] pb-2 text-[13px]" data-testid="pass-on" data-state={state}>
      {kept.mine && <span className="text-ink-3">You will answer this yourself · no supervisor was told</span>}
      {(["information", "instruction"] as const).map((h) => {
        const to = kept.done.filter((d) => d.how === h).map((d) => `@${d.handle}`);
        return to.length ? <span key={h} className="text-pass" role="status">Passed to <span className={mono}>{to.join(" and ")}</span> {asHow(h)}</span> : null;
      })}
      {!offer && onSee && <button type="button" className={`${quiet} ${size}`} onClick={onSee}>see it in {chat.conv_name ? `# ${chat.conv_name}` : "the conversation"}</button>}
      {kept.mine && <button type="button" className={`${quiet} ${size}`} onClick={() => keep({ done: kept.done })}>Undo</button>}
      {offer && (
        <>
          <span className="text-ink-3">Pass to:</span>
          {rest.map((s) => (
            <button key={s.root} type="button" className={`${button} ${size} ${mono}`} disabled={busy}
              title={`Pass to @${s.handle}${s.goal ? ` · ${s.goal}` : ""}`} onClick={() => void pass([s])}>{s.tag}</button>
          ))}
          {rest.length > 1 && <button type="button" className={`${button} ${size}`} disabled={busy} onClick={() => void pass(rest)}>{rest.length === 2 ? "Both" : "All"}</button>}
          <select className={`${field} py-0.5 text-xs`} aria-label="Pass it as" value={how} disabled={busy} onChange={(e) => setHow(e.target.value as How)}>
            <option value="information">as information</option>
            <option value="instruction">as an instruction</option>
          </select>
          {kept.done.length === 0 && <button type="button" className={`${quiet} ${size} ml-s2`} disabled={busy} onClick={() => keep({ done: [], mine: true })}>I'll answer it myself</button>}
          <span className="basis-full text-xs text-ink-3">The channel sees where it went and how. Only you, the owner, can pass something to your supervisors as an instruction.</span>
        </>
      )}
      {error && <span className="basis-full text-xs text-sap" role="alert">{error}</span>}
    </div>
  );
}
