/* Team chat (s3, UC-30): the person's private switch for one of their sessions, in the session's ⋯ menu,
   and what the sidebar's lock reads. */

import { useEffect, useRef, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { chatChanged } from "../../api/events";
import { Toggle } from "../../components/Toggle";
import type { ChatSessionDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";

/* What the daemon holds of the person's privacy for a session: the stored switch, apart from whether the
   session is offered to the team now, and the delete of its uploaded log that a private session owes. */
interface Held { private: boolean; offered: boolean; logDelete: "waiting" | "unconfirmed" | null }

/* The last switch, for the session and account it was made for: under way until it says why it wasn't kept. */
interface Turn { key: string; error?: string }

function heldShare(got: ChatSessionDTO): Held | null {
  return typeof got.private === "boolean" ? { private: got.private, offered: !!got.offered, logDelete: got.log_delete ?? null } : null;
}

export interface SessionPrivacy extends Held {
  busy: boolean;
  /* Why the last switch wasn't kept. */
  error: string | null;
  set(want: boolean): void;
}

/* Session `root`'s privacy, null until the daemon has answered for the account signed in now. What is held
   carries the session and account it was read for, so another's is never shown. */
export function useSessionPrivacy(client: DaemonClient | null, root: string | null): SessionPrivacy | null {
  const store = useStore();
  // The session route needs the bootstrapped account, even for a session that is never offered.
  const who = useAppState((s) => {
    const account = verifiedChatAccount(s.chat);
    return account ? JSON.stringify(account) : "";
  });
  const key = client && root && who ? JSON.stringify([root, who]) : "";
  const [share, setShare] = useState<{ key: string; held: Held } | null>(null);
  const [turn, setTurn] = useState<Turn | null>(null);
  const shown = useRef(key);
  shown.current = key;
  const fresh = () => shown.current === key && chatAccountFresh(store.getState().chat, JSON.parse(who) as ChatAccount);
  // Read again when the daemon says the session changed. A switch makes any read still out stale.
  const reads = useRef(0);
  useEffect(() => {
    if (!client || !root || !who) return;
    const account = JSON.parse(who) as ChatAccount;
    let current = true;
    const read = () => {
      if (!current || !fresh()) return;
      const mine = ++reads.current;
      client.chatSession(root, account).then((got) => {
        if (!current || mine !== reads.current || !fresh()) return;
        const held = heldShare(got);
        if (held) setShare({ key, held });
      }, () => {});
    };
    read();
    const stop = client.onBus((e) => {
      const changed = chatChanged(e);
      if (e.kind === "resnapshot" || (changed?.what === "session" && changed.session === root)) read();
    });
    return () => { current = false; stop(); };
  }, [client, key]);
  const mine = share?.key === key ? share.held : null;
  if (!client || !root || !mine) return null;
  const busy = turn?.key === key && turn.error === undefined;
  // Private stops the session's status and log at once and has the daemon delete what was uploaded. The
  // daemon keeps the switch before it asks the server to delete, so a refusal is read again: what it holds
  // is what shows, and a delete that waits on the server (offline) is told apart from a switch that failed.
  const set = (want: boolean) => {
    if (busy || !fresh()) return;
    const account = JSON.parse(who) as ChatAccount;
    // The daemon publishes no event with a refusal, nor for a session no organization holds: the session's row
    // reads its lock again here.
    const tell = () => client.emitBus({ kind: "chat.changed", payload: { org: account.org, what: "session", session: root } });
    const keep = (held: Held | null) => {
      reads.current++;
      if (!held) return;
      setShare({ key, held });
      tell();
    };
    // The switch stops being busy however it ends, also while the person is on another agent: only what it
    // says of itself waits on being the one shown. A later switch's own turn is left alone.
    const begun: Turn = { key };
    const settle = (next: Turn | null) => setTurn((now) => (now === begun ? next : now));
    setTurn(begun);
    reads.current++;
    client.chatSessionPrivate(root, want, account).then((got) => {
      if (fresh()) keep(heldShare(got));
      else tell();
      settle(null);
    }, async (e: unknown) => {
      // A partial delete can leave the switch applied. Never read another account's switch after a mismatch.
      const held = !fresh() || (e instanceof DaemonError && e.code === "account_changed") ? null
        : await client.chatSession(root, account).then(heldShare, () => null);
      if (!fresh()) {
        settle(null);
        tell();
        return;
      }
      keep(held);
      // Not an error when the daemon did keep the switch asked for: the delete's state says the rest.
      settle(held && held.private === want ? null
        : { key, error: `Couldn't switch ${want ? "private" : "back"}: ${e instanceof Error ? e.message : String(e)}` });
    });
  };
  return { ...mine, busy, error: (turn?.key === key && turn.error) || null, set };
}

/* What the session's ⋯ menu shows of it. A repository no channel links has no one to keep a session from, so
   there it shows only for one that is private already or still owes its log's delete. */
export function useMenuPrivacy(client: DaemonClient, root: string | null, inChannel: boolean): SessionPrivacy | null {
  const privacy = useSessionPrivacy(client, root);
  return privacy && (inChannel || privacy.private || privacy.logDelete) ? privacy : null;
}

/* The switch in the session's ⋯ menu: the name, on or off, what it does, and a log delete still owed. */
export function PrivateItem({ privacy }: { privacy: SessionPrivacy }) {
  const { logDelete, busy, error } = privacy;
  return (
    <div className="my-1 w-0 min-w-full border-y border-line px-s2 py-2" data-testid="chat-private"
      data-state={busy ? "busy" : error ? "error" : logDelete ? `delete-${logDelete}` : "idle"} data-offered={privacy.offered}>
      <div className="flex items-center justify-between gap-s2">
        <span className="text-sm">Private</span>
        <Toggle label="Private" describedBy="private-item-help" checked={privacy.private} disabled={busy} onChange={privacy.set} />
      </div>
      <p id="private-item-help" className="mt-1 text-xs text-ink-3">Teammates can't see this session's status or log, and anything already shared is deleted.</p>
      {logDelete === "waiting" && (
        <p role="status" className="mt-1 text-xs text-ink-3">The uploaded log is deleted as soon as the server answers.</p>
      )}
      {logDelete === "unconfirmed" && (
        <p role="alert" className="mt-1 text-xs text-fail">
          The uploaded log may not be deleted yet.
          <button type="button" className="ml-1 underline" disabled={busy} onClick={() => privacy.set(true)}>Delete again</button>
        </p>
      )}
      {error && <p role="alert" className="mt-1 text-xs text-fail">{error}</p>}
    </div>
  );
}
