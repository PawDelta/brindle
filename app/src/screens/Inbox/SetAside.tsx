import { useState } from "react";
import type { ChatAccount } from "../../store/chatAccount";
import { readSaved, saveDurably, storageKey } from "./inboxDrafts";
import type { SentWorkItem } from "./items";

function dateLabel(value?: string | null) {
  if (!value) return null;
  // A date without a time belongs to the local calendar, including west of UTC.
  const date = new Date(/^\d{4}-\d{2}-\d{2}$/.test(value) ? value + "T00:00:00" : value);
  if (!Number.isFinite(date.getTime())) return null;
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const week = new Date(today);
  week.setDate(week.getDate() + 7);
  return date.toLocaleDateString(undefined, date >= today && date < week
    ? { weekday: "long" }
    : { month: "short", day: "numeric", ...(date.getFullYear() !== today.getFullYear() && { year: "numeric" }) });
}

export function useSetAside(account?: ChatAccount | null) {
  const [, redraw] = useState(0);
  return (item: SentWorkItem) => {
    if (!item.set_aside || !item.set_aside_at || !account) return;
    const key = storageKey({
      owner: JSON.stringify([account.org, account.sub]),
      item: `set-aside:${item.request_id}`,
      revision: item.set_aside_at,
    });
    if (readSaved<boolean>(key)) return;
    return {
      date: dateLabel(item.set_aside_until),
      accept() {
        saveDurably(key, true);
        redraw((n) => n + 1);
      },
    };
  };
}

export function SetAsideActions({ item, noteId, date, accept }: {
  item: SentWorkItem;
  noteId: string;
  date: string | null;
  accept(): void;
}) {
  const [failed, setFailed] = useState(false);
  return <div className="inbox-shelf-aside">
    {item.set_aside_note && <p id={noteId}><q>{item.set_aside_note}</q></p>}
    <div className="iq-acts">
      <button type="button" className="btn btn-primary text-xs" onClick={(event) => {
        try {
          accept();
          event.currentTarget.closest(".inbox-shelf-item")?.querySelector<HTMLButtonElement>(".inbox-shelf-row")?.focus();
        } catch {
          setFailed(true);
        }
      }}>{date ? `${date} is fine` : "That’s fine"}</button>
    </div>
    {failed && <p role="alert">Couldn’t save your response.</p>}
  </div>;
}
