/* Settings, Notifications: what notifies, the pause, and how @brindle's messages to the person
   notify (Team chat card c2; docs/design/team-chat/spec.md, section 5.8; UC-33, UC-62). The level and the
   pause belong to the person (PUT /v1/chat/me, which waits on the server so every machine agrees); a mute
   and a followed thread belong to one conversation (PUT .../prefs, which shows at once). The Inbox and
   notify.ts apply them: what a level or a mute hides makes no Inbox row and no notification, and a pause
   holds notifications and sounds (the Inbox number and the sidebar's marks still update) and raises what
   arrived when it ends. */

import { formatTime, useTimeFormat } from "../../lib/timeFormat";
import { useEffect, useLayoutEffect, useRef, useState, type ReactElement, type ReactNode } from "react";
import { DaemonError, type DaemonClient } from "../../api/client";
import { h2, quiet } from "../../components/ui";
import { chatConvs, type ChatFollowedThread, type ChatMeDTO, type ChatState } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";
import { useConvTitle } from "../Chat/sidebarPeople";
import { chatPlainText } from "../Knowledge/Markdown";

export interface NotificationsProps {
  client: DaemonClient;
}

type Level = NonNullable<ChatMeDTO["notify"]>;
const LEVELS: { id: Level; label: string; help: string }[] = [
  { id: "all", label: "Everything for you", help: "Mentions, direct messages, @here, and replies in threads you follow." },
  { id: "mentions", label: "Direct messages, mentions and @here", help: "Replies in threads you follow wait in the conversation." },
  { id: "nothing", label: "Nothing", help: "No notifications. The Inbox still lists what is for you." },
];
const TOLD: { id: NonNullable<ChatMeDTO["told_notify"]>; label: string }[] = [
  { id: "always", label: "Every message @brindle sends you" },
  { id: "asked", label: "Only when it needs an answer from you" },
];

/* Ends of a pause the person can pick, in epoch seconds from `now` (ms): an hour, or tomorrow at 9:00. */
export function pauseChoices(now = Date.now()): { id: string; label: string; until: number }[] {
  const tomorrow = new Date(now);
  tomorrow.setDate(tomorrow.getDate() + 1);
  tomorrow.setHours(9, 0, 0, 0);
  return [
    { id: "hour", label: "For an hour", until: Math.round(now / 1000) + 3600 },
    { id: "tomorrow", label: "Until tomorrow at 9:00", until: Math.round(tomorrow.getTime() / 1000) },
  ];
}

const clock = (at: number) => formatTime(new Date(at * 1000), { weekday: "short", hour: "2-digit", minute: "2-digit" });

function Part({ id, title, blurb, children }: { id: string; title: string; blurb?: string; children: ReactNode }) {
  return (
    <section aria-labelledby={`${id}-title`} className="flex flex-col gap-s1" data-testid={id}>
      <header className="flex flex-wrap items-baseline gap-x-s2">
        <h2 id={`${id}-title`} className={h2}>{title}</h2>
        {blurb && <span className="text-xs text-ink-3">{blurb}</span>}
      </header>
      <div className="rounded-md border border-line bg-surface px-s2 py-s1">{children}</div>
    </section>
  );
}

export function Notifications({ client }: NotificationsProps): ReactElement {
  const chat = useAppState((s) => s.chat);
  const account = verifiedChatAccount(chat);
  if (!account) {
    return <p className="text-sm text-ink-3" data-testid="notifications" data-state="off">Notifications are for Team chat, which needs your organization's brindle Pro account signed in.</p>;
  }
  // Busy, errors and hidden threads belong to this account only.
  return <AccountNotifications key={JSON.stringify(account)} account={account} chat={chat} client={client} />;
}

function AccountNotifications({ client, chat, account }: NotificationsProps & { chat: ChatState; account: ChatAccount }): ReactElement {
  useTimeFormat();
  const store = useStore();
  const titleOf = useConvTitle();
  const { me } = chat;
  const inbox = useAppState((s) => s.inbox);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  // A followed thread unfollowed here: its row goes from the list until the Inbox reads again.
  const [unfollowed, setUnfollowed] = useState<string[]>([]);

  const mounted = useRef(false);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const currentAccount = () => {
    const current = store.getState().chat;
    return mounted.current && chatAccountFresh(current, account) ? current : null;
  };
  const act = async <T,>(what: string, work: () => Promise<T>, apply: (next: T, current: ChatState) => void) => {
    if (!currentAccount()) return;
    setBusy(what);
    setError(null);
    try {
      const next = await work();
      const current = currentAccount();
      if (current) apply(next, current);
    } catch (e) {
      if (currentAccount()) setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (currentAccount()) setBusy(null);
    }
  };
  const setMe = (what: string, change: Parameters<DaemonClient["chatMe"]>[0]) => act(what, () => client.chatMe(change, account), (next, current) => {
    if (next.sub != null && next.sub !== me?.sub) return;
    // Each control edits one preference, but the server returns the whole profile.
    for (const key of ["notify", "pause_until", "told_notify"] as const) {
      if (key in change && key in next && current.me?.[key] === me?.[key]) {
        store.dispatch({ type: "chat_me", me: { ...current.me, [key]: next[key] } });
        return;
      }
    }
  });
  const mute = (conv: string, muted: boolean) => act(`mute:${conv}`, () => client.chatPrefs(conv, { muted }, account), (next, current) => {
    const row = current.convs[conv];
    if (!row || next.conv !== conv || next.muted == null || row.muted !== chat.convs[conv]?.muted) return;
    store.dispatch({ type: "chat_conv", conv, row: { ...row, muted: next.muted } });
  });
  /* Every followed thread, quiet ones too. Null until read, and on a server without the list (404): the
     threads with a reply in the Inbox are shown instead. */
  const [followed, setFollowed] = useState<ChatFollowedThread[] | null>(null);
  const [unread, setUnread] = useState<string | null>(null);
  useEffect(() => {
    client.chatThreads(account).then((got) => { if (currentAccount()) { setFollowed(got.threads); setUnread(null); } },
      (e: unknown) => {
        if (currentAccount()) setUnread(e instanceof DaemonError && e.status === 404 ? null : e instanceof Error ? e.message : String(e));
      });
  }, [client, chat.link]);
  const unfollow = (key: string, conv: string, root: number) =>
    act(`follow:${key}`, () => client.chatPrefs(conv, { follow: { root, on: false } }, account), () => {
      setUnfollowed((now) => [...now, key]);
    });

  const level: Level = me?.notify ?? "all";
  const pausedUntil = me?.pause_until && me.pause_until * 1000 > Date.now() ? me.pause_until : null;
  const convs = chatConvs(chat).filter((c) => c.type !== "session");
  const where = (conv: string, name?: string) => {
    if (name) return `#${name}`;
    return chat.convs[conv] ? titleOf(chat.convs[conv]) : "A conversation";
  };
  const threads = (followed
    ? followed.map((t) => ({ key: `${t.conv}:${t.root}`, conv: t.conv, root: t.root, where: where(t.conv, t.conv_name), excerpt: t.excerpt }))
    : inbox.flatMap((i) => (i.kind === "chat_thread_reply" && i.chat?.org === account.org && i.chat.root
      ? [{ key: i.item_key ?? "", conv: i.chat.conv, root: i.chat.root, where: where(i.chat.conv, i.chat.conv_name ?? undefined), excerpt: i.excerpt }]
      : []))
  ).filter((t) => !unfollowed.includes(t.key));

  return (
    <div className="flex flex-col gap-s3" data-testid="notifications" data-state="on">
      <p className="text-sm text-ink-3">Changes apply as you make them.</p>
      {error && <p role="alert" className="text-sm text-fail">{error}</p>}
      <Part id="notify-pause" title="Pause" blurb="Holds notifications and sounds. The Inbox number and the sidebar's marks still update.">
        <div className="flex flex-wrap items-center gap-2 py-1" data-state={pausedUntil ? "paused" : "on"} data-testid="pause-state">
          {pausedUntil ? (
            <>
              <span className="text-sm text-ink">Paused until {clock(pausedUntil)}. What arrives meanwhile is shown when it ends.</span>
              <button type="button" className={quiet} disabled={busy !== null} onClick={() => setMe("pause", { pause_until: null })}>Resume now</button>
            </>
          ) : pauseChoices().map((c) => (
            <button key={c.id} type="button" className={quiet} data-pause={c.id} disabled={busy !== null}
              onClick={() => setMe("pause", { pause_until: c.until })}>{c.label}</button>
          ))}
        </div>
      </Part>
      <Part id="notify-level" title="Notify me about">
        <div role="radiogroup" aria-label="Notify me about" className="grid gap-1 py-1">
          {LEVELS.map((l) => (
            <label key={l.id} className="flex items-start gap-2 text-sm">
              <input type="radio" name="notify-level" value={l.id} checked={level === l.id} disabled={busy !== null}
                onChange={() => setMe("level", { notify: l.id })} className="mt-1" />
              <span><span className="text-ink">{l.label}</span><span className="block text-xs text-ink-3">{l.help}</span></span>
            </label>
          ))}
        </div>
      </Part>
      {chat.features.includes("brindle") && (
        <Part id="notify-told" title="@brindle's messages to you" blurb="When @brindle brings you a teammate's question or work request.">
          <div role="radiogroup" aria-label="@brindle's messages to you" className="grid gap-1 py-1">
            {TOLD.map((t) => (
              <label key={t.id} className="flex items-center gap-2 text-sm text-ink">
                <input type="radio" name="notify-told" value={t.id} checked={(me?.told_notify ?? "asked") === t.id} disabled={busy !== null}
                  onChange={() => setMe("told", { told_notify: t.id })} />
                {t.label}
              </label>
            ))}
          </div>
        </Part>
      )}
      <Part id="notify-mute" title="Muted conversations" blurb="A muted conversation shows only a mention of you.">
        {convs.length === 0 ? <p className="py-1 text-sm text-ink-3">You're in no conversations yet.</p> : (
          <ul className="grid gap-0.5 py-1">
            {convs.map((c) => (
              <li key={c.conv} className="flex items-center gap-2 text-sm">
                <label className="flex flex-1 items-center gap-2 text-ink">
                  <input type="checkbox" checked={!!c.muted} data-conv={c.conv} disabled={busy !== null} onChange={(e) => mute(c.conv, e.target.checked)} />
                  {c.type === "channel" ? "#" : ""}{titleOf(c)}
                </label>
              </li>
            ))}
          </ul>
        )}
      </Part>
      <Part id="notify-threads" title="Threads you follow" blurb="You follow a thread you posted in or were mentioned in.">
        {unread && <p role="alert" className="py-1 text-sm text-sap">{unread}</p>}
        {threads.length === 0 ? !unread && <p className="py-1 text-sm text-ink-3">{followed ? "You follow no threads." : "No followed thread has new replies."}</p> : (
          <ul className="grid gap-0.5 py-1">
            {threads.map((t) => (
              <li key={t.key} className="flex items-center gap-2 text-sm" data-key={t.key}>
                <span className="min-w-0 flex-1 truncate text-ink">{t.where}: {chatPlainText(t.excerpt ?? "")}</span>
                <button type="button" className={quiet} disabled={busy !== null} onClick={() => unfollow(t.key, t.conv, t.root)}>Unfollow</button>
              </li>
            ))}
          </ul>
        )}
      </Part>
    </div>
  );
}
