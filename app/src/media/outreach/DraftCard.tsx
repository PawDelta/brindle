import { useRef, useState } from "react";
import { countText } from "../emoji/count";
import { EmojiButton } from "../emoji/EmojiButton";
import { ArrowUpRightIcon } from "../icons";
import { button, main, quiet } from "../parts";
import { BrandAvatar } from "./parts";
import type { Who } from "./types";

/* A reply or message brindle has written, as it will read, with what to do about it: approve it (brindle sends it),
   or, where the person sends it themselves, hand it over ("You send"). Edit opens it in place. */

export function DraftCard({ to, brand, text, youSend, busy, onText, onApprove, onSend, onSkip }: {
  to: Who;
  /* The brand's account that sends it: its handle, shown above the text. */
  brand: { name: string; handle: string };
  text: string;
  youSend: boolean;
  busy?: boolean;
  onText(text: string): void;
  onApprove(): void;
  onSend(): void;
  onSkip(): void;
}) {
  const [editing, setEditing] = useState(false);
  const field = useRef<HTMLTextAreaElement>(null);
  const used = countText(to.platform, text);
  return (
    <section aria-label={`Draft to ${to.name}`} className="mt-s3" data-draft={to.platform}>
      <div className="rounded-[var(--m-r-sm)] border border-line-strong px-s2 pb-s1 pt-s2">
        <header className="flex items-center gap-s1">
          <BrandAvatar platform={to.platform} size={26} />
          <span className="text-sm font-medium">{brand.name}</span>
          {brand.handle && <span className="text-[13px] text-ink-2">{brand.handle}</span>}
        </header>
        {editing ? (
          <textarea
            ref={field}
            aria-label="Edit the draft"
            autoFocus
            disabled={busy}
            value={text}
            onChange={(e) => onText(e.target.value)}
            rows={5}
            className="mt-s1 block w-full resize-none rounded-md border border-line-strong bg-transparent px-2 py-1.5 text-[15px] leading-6 text-ink focus:border-ink-3 focus:outline-none"
          />
        ) : (
          <p className="mt-s1 whitespace-pre-wrap text-[15px] leading-6">{text}</p>
        )}
        <div className="mt-s1 flex items-center justify-end gap-s1">
          {editing && <EmojiButton field={field} value={text} disabled={busy} onChange={onText} />}
          <p className="font-mono text-xs text-ink-3" aria-label={`${used} characters`}>{used}</p>
        </div>
      </div>
      <div className="mt-s2 flex items-center gap-s1">
        {youSend ? (
          <button type="button" className={`${main} gap-2`} disabled={busy || !text.trim()} onClick={onSend}>
            You send
            <ArrowUpRightIcon size={14} />
          </button>
        ) : (
          <button type="button" className={main} disabled={busy || !text.trim()} onClick={onApprove}>Approve</button>
        )}
        <button type="button" className={button} disabled={busy} aria-pressed={editing} onClick={() => setEditing((e) => !e)}>{editing ? "Done" : "Edit"}</button>
        <button type="button" className={quiet} disabled={busy} onClick={onSkip}>Skip</button>
      </div>
    </section>
  );
}
