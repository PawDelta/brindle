/* The followed threads with no reply waiting in the Inbox, so a quiet one can still be opened and
   unfollowed. A server without the list (404) adds nothing. */

import { formatTime, useTimeFormat } from "../../lib/timeFormat";
import { useEffect, useRef, useState, type ReactElement, type ReactNode } from "react";
import { DaemonError, type DaemonClient } from "../../api/client";
import { ChevronRightIcon, CommentIcon } from "../../components/icons";
import { StateMark } from "../../components/StateMark";
import { alert, quiet } from "../../components/ui";
import type { ChatFollowedThread } from "../../store/chat";
import { chatAccountFresh, type ChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";
import { chatPreview } from "../Chat/chatPreview";

const key = (conv: string, root: number) => `${conv}:${root}`;

export function QuietThreads({ client, account, shown, stacked, open, replyCount = 0, unreadReplies, expanded, showQuiet = true, actions, children, onExpanded }: {
  client: DaemonClient; account: ChatAccount;
  /* The threads the reply rows above already show, as `conv:root`. */
  shown: string; stacked: boolean; open(conv: string, root: number): void;
  replyCount?: number; unreadReplies?: boolean; expanded?: boolean; showQuiet?: boolean;
  actions?: ReactNode; children?: ReactNode; onExpanded?(expanded: boolean): void;
}): ReactElement | null {
  useTimeFormat();
  const store = useStore();
  const [threads, setThreads] = useState<ChatFollowedThread[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [listError, setListError] = useState<string | null>(null);
  const [unfollowed, setUnfollowed] = useState(0);
  const [selected, setSelected] = useState<string>();
  const read = useRef(0);       // the newest list asked for; an unfollow makes every earlier one too old
  const link = useAppState((s) => s.chat.link);
  const fresh = () => chatAccountFresh(store.getState().chat, account);
  // Read again when the rows above change (a thread gained or lost a reply, or was unfollowed there),
  // when one is unfollowed here (a list asked for before that would bring it back), and when the chat
  // link comes back.
  useEffect(() => {
    if (!showQuiet || typeof client.chatThreads !== "function") return;
    const mine = ++read.current;
    const live = () => mine === read.current && fresh();
    client.chatThreads(account).then((got) => { if (live()) { setThreads(got.threads ?? []); setListError(null); } },
      (e: unknown) => {
        if (live()) setListError(e instanceof DaemonError && e.status === 404 ? null : e instanceof Error ? e.message : String(e));
      });
    return () => { read.current += 1; };
  }, [client, shown, link, unfollowed, showQuiet]);

  const above = new Set(shown.split(" "));
  const rows = showQuiet ? threads.filter((t) => !above.has(key(t.conv, t.root))) : [];
  const problem = showQuiet ? error ?? listError : null;
  if (rows.length === 0 && replyCount === 0 && !problem) return null;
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
    <div className="iq-thread-fold">
    <details className="iq-fold" data-testid="inbox-quiet-threads" open={expanded} onToggle={(event) => onExpanded?.(event.currentTarget.open)}>
      <summary data-testid="threads-summary"><ChevronRightIcon /><b>Threads you follow</b> {rows.length + replyCount}
        {unreadReplies && <StateMark mark="waiting" shape="dot" label="Unread threads" className="size-1.5!" />}
      </summary>
      {children}
      {rows.map((t) => {
        const id = key(t.conv, t.root);
        const expanded = selected === id;
        const toggle = () => setSelected(expanded ? undefined : id);
        return (
        <div key={id} className={`iq-item read${expanded ? " open" : ""}`} data-layout={stacked ? "stacked" : "inline"} data-key={id}>
          <div className="iq-r" data-testid="row-summary" role="button" tabIndex={0} aria-expanded={expanded} onClick={toggle}
            onKeyDown={(event) => {
              if (event.key !== "Enter" && event.key !== " ") return;
              event.preventDefault();
              if (expanded && event.key === "Enter") open(t.conv, t.root);
              else toggle();
            }}>
            <span className="iq-u" />
            <span className="iq-av"><CommentIcon /></span>
            <div className="iq-tx">
              <div className="iq-t">{chatPreview(t.excerpt).render()}</div>
              <div className="iq-m">{t.conv_name ? `# ${t.conv_name}` : "Direct message"} · {t.replies} {t.replies === 1 ? "reply" : "replies"}
                {t.last_reply_at ? ` · last reply ${formatTime(new Date(t.last_reply_at * 1000), { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}` : ""}
              </div>
            </div>
          </div>
          {expanded && <div className="iq-body">
            <div className="iq-acts">
              <button type="button" className="btn btn-secondary iq-go text-xs" onClick={() => open(t.conv, t.root)}>Open</button>
              <button type="button" className={`${quiet} text-xs`} onClick={() => unfollow(t)}>Unfollow</button>
            </div>
          </div>}
        </div>
        );
      })}
    </details>
    {actions && <div className="iq-sec-h iq-thread-actions">{actions}</div>}
    {problem && <p className={alert} role="alert">{problem}</p>}
    </div>
  );
}
