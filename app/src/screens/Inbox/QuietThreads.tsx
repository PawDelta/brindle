/* The followed threads with no reply waiting in the Inbox, so a quiet one can still be opened and
   unfollowed. A server without the list (404) adds nothing. */

import { useEffect, useRef, useState, type ReactElement } from "react";
import { DaemonError, type DaemonClient } from "../../api/client";
import { CommentIcon } from "../../components/icons";
import { alert, quiet } from "../../components/ui";
import type { ChatFollowedThread } from "../../store/chat";
import { chatAccountFresh, type ChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";

const key = (conv: string, root: number) => `${conv}:${root}`;

export function QuietThreads({ client, account, shown, heading, stacked, open }: {
  client: DaemonClient; account: ChatAccount;
  /* The threads the reply rows above already show, as `conv:root`. */
  shown: string; heading: boolean; stacked: boolean; open(conv: string, root: number): void;
}): ReactElement | null {
  const store = useStore();
  const [threads, setThreads] = useState<ChatFollowedThread[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [unread, setUnread] = useState<string | null>(null);
  const [unfollowed, setUnfollowed] = useState(0);
  const read = useRef(0);       // the newest list asked for; an unfollow makes every earlier one too old
  const link = useAppState((s) => s.chat.link);
  const fresh = () => chatAccountFresh(store.getState().chat, account);
  // Read again when the rows above change (a thread gained or lost a reply, or was unfollowed there),
  // when one is unfollowed here (a list asked for before that would bring it back), and when the chat
  // link comes back.
  useEffect(() => {
    if (typeof client.chatThreads !== "function") return;
    const mine = ++read.current;
    const live = () => mine === read.current && fresh();
    client.chatThreads(account).then((got) => { if (live()) { setThreads(got.threads ?? []); setUnread(null); } },
      (e: unknown) => {
        if (live()) setUnread(e instanceof DaemonError && e.status === 404 ? null : e instanceof Error ? e.message : String(e));
      });
    return () => { read.current += 1; };
  }, [client, shown, link, unfollowed]);

  const above = new Set(shown.split(" "));
  const rows = threads.filter((t) => !above.has(key(t.conv, t.root)));
  if (rows.length === 0 && !unread) return null;
  const unfollow = (t: ChatFollowedThread) => {
    if (!fresh()) return;
    setError(null);
    client.chatPrefs(t.conv, { follow: { root: t.root, on: false } }, account).then(
      () => {
        if (!fresh()) return;
        read.current += 1;
        setThreads((now) => now.filter((o) => key(o.conv, o.root) !== key(t.conv, t.root)));
        setUnfollowed((n) => n + 1);
      },
      (e: unknown) => { if (fresh()) setError(e instanceof Error ? e.message : String(e)); },
    );
  };
  return (
    <div role="group" aria-label="Threads you follow" data-testid="inbox-quiet-threads">
      {heading && <h3 className="iq-sec-h text-[12.5px]">Threads you follow</h3>}
      {(error ?? unread) && <p className={alert} role="alert">{error ?? unread}</p>}
      {rows.map((t) => (
        <div key={key(t.conv, t.root)} className="iq-item read" data-layout={stacked ? "stacked" : "inline"} data-key={key(t.conv, t.root)}>
          <div className="iq-r">
            <span className="iq-u" />
            <span className="iq-av"><CommentIcon /></span>
            <div className="iq-tx">
              <div className="iq-t">{t.excerpt}</div>
              <div className="iq-m">{t.conv_name ? `# ${t.conv_name}` : "Direct message"} · {t.replies} {t.replies === 1 ? "reply" : "replies"}
                {t.last_reply_at ? ` · last reply ${new Date(t.last_reply_at * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}` : ""}
              </div>
            </div>
            <div className="iq-end">
              <button type="button" className="btn btn-secondary iq-go text-xs" onClick={() => open(t.conv, t.root)}>Open</button>
              <button type="button" className={`${quiet} text-xs`} onClick={() => unfollow(t)}>Unfollow</button>
            </div>
          </div>
        </div>
      ))}
    </div>
  );
}
