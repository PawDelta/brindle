import { SmilePlus } from "lucide-react";
import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import type { DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { quiet } from "../../components/ui";
import { Emoji } from "../../emoji/Emoji";
import { EmojiPicker } from "../../emoji/EmojiPicker";
import { chatWindow, withOwnReaction, type ChatPostDTO, type ChatReaction } from "../../store/chat";
import { useAppState, useStore } from "../../store/useStore";
import { useAccountGuard } from "./Pending";
import { personName, useChatPeople } from "./people";

const quick = [["👍", "Thumbs up"], ["❤️", "Heart"], ["😂", "Laugh"], ["🎉", "Celebrate"]];
const action = `${quiet} inline-flex h-6 min-w-6 items-center justify-center px-1 text-xs`;
const messageKey = ({ root, seq }: ChatPostDTO) => `${root ?? 0}:${seq}`;

interface Intent {
  key: string;
  emoji: string;
  on: boolean;
}

const Reactions = createContext<{
  pending: Intent[];
  notice: { key: string; text: string } | null;
  toggle(message: ChatPostDTO, emoji: string): void;
} | null>(null);

export function ChatReactions({ client, conv, children }: { client: DaemonClient; conv: string; children: ReactNode }) {
  const store = useStore();
  const { fresh, requireAccount } = useAccountGuard(conv);
  const enabled = useAppState((s) => s.chat.features.includes("reactions") && s.chat.convs[conv]?.state !== "archived");
  const writes = useRef(new Map<string, Intent>());
  const [pending, setPending] = useState<Intent[]>([]);
  const [notice, setNotice] = useState<{ key: string; text: string } | null>(null);
  const publish = () => setPending([...writes.current.values()]);

  const toggle = async (message: ChatPostDTO, emoji: string) => {
    const { seq } = message;
    const root = message.root ?? undefined;
    const current = () => {
      const chat = store.getState().chat;
      return fresh() && chat.features.includes("reactions") && chat.convs[conv]?.state !== "archived";
    };
    if (!current()) return;
    const account = requireAccount();
    const window = () => chatWindow(store.getState().chat, conv, root);
    const initial = window();
    const row = initial?.messages.find((m) => m.seq === seq);
    if (!initial || !row || row.deleted) return;
    const key = messageKey(message);
    const id = `${key}:${emoji}`;
    const existing = writes.current.get(id);
    const confirmed = row.reactions?.find((item) => item.emoji === emoji)?.me ?? false;
    writes.current.set(id, { key, emoji, on: !(existing?.on ?? confirmed) });
    setNotice(null);
    publish();
    if (existing) return;

    try {
      // Each emoji has one writer. Clicks replace its desired state while the request is in flight.
      while (current()) {
        const intent = writes.current.get(id)!;
        const live = window();
        const base = live?.messages.find((m) => m.seq === seq);
        if (live?.opened !== initial.opened || !base || base.deleted) break;
        const confirmed = base.reactions?.find((item) => item.emoji === emoji)?.me ?? false;
        if (confirmed === intent.on) break;
        try {
          const { message: answer } = await client.chatReact(conv, seq, { emoji, on: intent.on, root }, account);
          if (!current()) break;
          store.dispatch({ type: "chat_reaction", conv, root, opened: live.opened, base,
            reactions: answer.reactions ?? [], emoji, sub: account.sub, on: intent.on });
        } catch (error) {
          if (current() && window()?.opened === live.opened && writes.current.get(id)?.on === intent.on) {
            setNotice({ key, text: error instanceof DaemonError && error.code === "reaction_limit"
              ? "This message has reached its reaction limit." : "Couldn’t update the reaction." });
            break;
          }
        }
        if (writes.current.get(id)?.on === intent.on) break;
      }
    } finally {
      writes.current.delete(id);
      if (fresh()) publish();
    }
  };

  return <Reactions.Provider value={enabled ? { pending, notice, toggle } : null}>{children}</Reactions.Provider>;
}

function ReactionChip({ reaction, toggle }: { reaction: ChatReaction; toggle(): void }) {
  const people = useChatPeople();
  const { emoji, count, me, subs } = reaction;
  useEffect(() => {
    if (!people?.reads) return;
    for (const sub of subs) if (!people.rows.has(sub)) people.missing(sub);
  }, [people, subs]);
  const names = subs.map((sub) => personName(people?.rows.get(sub)) || "Someone").join(", ");
  const label = `${emoji}, ${count} ${count === 1 ? "reaction" : "reactions"}${names ? `: ${names}` : ""}`;
  return <button type="button" aria-pressed={me} aria-label={label} title={label} onClick={toggle}
    className={`inline-flex min-h-6 items-center gap-1 rounded-full border px-1.5 text-xs tabular-nums hover:border-line-strong focus-visible:outline-2 focus-visible:outline-ink ${me ? "border-ink-3 bg-surface-2 text-ink" : "border-line bg-surface text-ink-2"}`}>
    <Emoji emoji={emoji} size={16} />{count}
  </button>;
}

export function useMessageReactions(message: ChatPostDTO, me: string) {
  const reactions = useContext(Reactions);
  const [anchor, setAnchor] = useState<HTMLButtonElement | null>(null);
  if (!reactions || message.deleted) return {};
  const key = messageKey(message);
  const chips = reactions.pending.reduce((items, intent) => intent.key === key
    ? withOwnReaction(items, intent.emoji, me, intent.on) : items, message.reactions ?? []);
  const toggle = (emoji: string) => reactions.toggle(message, emoji);
  const add = (inBar: boolean) => <button type="button" aria-label="Add reaction" title="Add reaction" aria-haspopup="dialog"
    aria-expanded={!!anchor && anchor.isConnected && anchor.dataset.reactionAdd === (inBar ? "bar" : "chips")}
    data-reaction-add={inBar ? "bar" : "chips"} className={action}
    onClick={(event) => setAnchor(anchor === event.currentTarget ? null : event.currentTarget)}><SmilePlus size={15} /></button>;
  return {
    quickActions: <>
      {quick.map(([emoji, label]) => <button key={emoji} type="button" className={action} aria-label={`React with ${label}`}
        aria-pressed={chips.some((item) => item.emoji === emoji && item.me)} title={label} onClick={() => toggle(emoji)}>
        <Emoji emoji={emoji} size={16} />
      </button>)}
      {add(true)}
    </>,
    reactionFooter: <>
      {chips.length > 0 && <div className="mt-1 flex flex-wrap items-center gap-1" aria-label="Reactions" role="group">
        {chips.map((reaction) => <ReactionChip key={reaction.emoji} reaction={reaction} toggle={() => toggle(reaction.emoji)} />)}
        {add(false)}
      </div>}
      {reactions.notice?.key === key && <p role="alert" className="text-[12.5px] text-sap">{reactions.notice.text}</p>}
      {anchor?.isConnected && (anchor.dataset.reactionAdd === "bar" || chips.length > 0) &&
        <EmojiPicker anchor={anchor} boundary={anchor.closest<HTMLElement>('[data-testid="thread-panel"]') ?? undefined}
          onDismiss={() => setAnchor(null)} onPick={(emoji) => {
            setAnchor(null);
            anchor.focus({ preventScroll: true });
            toggle(emoji);
          }} />}
    </>,
  };
}
