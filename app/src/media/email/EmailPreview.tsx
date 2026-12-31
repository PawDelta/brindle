import { EditableText } from "../composer/EditableText";
import { MailIcon, PenIcon } from "../icons";
import { useTimeFormat } from "../../lib/timeFormat";
import { formatTime } from "../timeFormat";
import type { EmailAudience, EmailBlock, EmailDraft } from "./types";
import "./email-preview.css";

export function formatEmailDate(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return date.toString();
  const day = date.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
  return `${day}, ${formatTime(date)}`;
}

function MailInput({ label, placeholder, value, change, save, readOnly, subject = false }: {
  label: string; placeholder: string; value: string; change(text: string): void; save(): void; readOnly: boolean; subject?: boolean;
}) {
  return (
    <label data-can-edit={readOnly ? undefined : ""} className={`m-email-look-field ${subject ? "m-email-look-subject" : "m-email-look-preview-line"}`}>
      <input
        aria-label={label}
        placeholder={placeholder}
        value={value}
        readOnly={readOnly}
        onChange={(e) => change(e.target.value)}
        onBlur={save}
        onKeyDown={(e) => { if (e.key === "Enter") e.currentTarget.blur(); }}
      />
      {!readOnly && <PenIcon size={subject ? 15 : 13} className="m-email-pencil" aria-hidden />}
    </label>
  );
}

function Block({ block, index, readOnly, onText }: { block: EmailBlock; index: number; readOnly: boolean; onText(text: string): void }) {
  switch (block.type) {
    case "heading":
    case "paragraph":
    case "quote": {
      const kind = { heading: "Heading", paragraph: "Paragraph", quote: "Quote" }[block.type];
      return (
        <div className={`m-email-look-field m-email-look-body-words m-email-look-${block.type}`} data-can-edit={readOnly ? undefined : ""}>
          <EditableText value={block.text} label={`${kind} ${index + 1}`} readOnly={readOnly} onChange={onText} />
          {!readOnly && <PenIcon size={13} className="m-email-pencil" aria-hidden />}
        </div>
      );
    }
    case "button":
      return <a className="m-email-look-cta" href={block.url} target="_blank" rel="noopener noreferrer">{block.label}</a>;
    case "image":
      return <img src={block.url} alt={block.alt ?? ""} />;
    default:
      return <hr />;
  }
}

export function EmailPreview({ draft, audience, subject, preview, blocks, readOnly, setSubject, setPreview, setBlocks, saveWords }: {
  draft: EmailDraft;
  audience?: EmailAudience;
  subject: string;
  preview: string;
  blocks: EmailBlock[];
  readOnly: boolean;
  setSubject(value: string): void;
  setPreview(value: string): void;
  setBlocks(change: (all: EmailBlock[]) => EmailBlock[]): void;
  saveWords(): void;
}) {
  useTimeFormat();
  const stamp = draft.sentAt ?? draft.dueAt ?? draft.at;
  const inboxTime = stamp ? formatTime(new Date(stamp)) : "Now";
  const sender = draft.sender.name || "Add a sender in Accounts";
  const initial = (draft.sender.name || draft.providerName).charAt(0).toUpperCase();
  const recipient = [draft.audienceName, draft.segmentName].filter(Boolean).join(", ") || "your list";
  const size = draft.segmentId ? audience?.segments.find((s) => s.id === draft.segmentId)?.size : audience?.size;
  return (
    <div className="m-email-look">
      <section aria-label="Inbox preview" data-inbox className="m-email-look-inbox">
        <MailIcon size={17} aria-hidden />
        <span className="m-email-look-inbox-sender">{sender}</span>
        <div className="m-email-look-inbox-words">
          <strong>{subject || "No subject"}</strong>
          <MailInput label="Preview text" placeholder="Preview line" value={preview} change={setPreview} save={saveWords} readOnly={readOnly} />
        </div>
        <time dateTime={stamp ?? undefined}>{inboxTime}</time>
      </section>
      <article aria-label="Opened message" data-card className="m-email-look-message">
        <header className="m-email-look-header">
          <MailInput label="Subject" placeholder="Subject" value={subject} change={setSubject} save={saveWords}
            readOnly={readOnly} subject />
          <div className="m-email-look-sender">
            <span className="m-email-look-avatar" aria-hidden="true">{initial}</span>
            <div><strong>{sender}</strong><p>to {recipient}{size != null && ` (${size.toLocaleString()})`}</p></div>
            <time dateTime={stamp ?? undefined}>{stamp ? formatEmailDate(stamp) : "Now"}</time>
          </div>
        </header>
        <div className="m-email-look-body" onBlur={(e) => {
          if (!e.currentTarget.contains(e.relatedTarget as Node | null)) saveWords();
        }}>
          {blocks.map((block, i) => (
            <Block key={i} block={block} index={i} readOnly={readOnly}
              onText={(text) => setBlocks((all) => all.map((item, j) => j === i && "text" in item ? { ...item, text } : item))} />
          ))}
          <footer className="m-email-look-unsubscribe">
            {draft.sender.name && <span>{draft.sender.name}</span>}
            <span className="m-email-look-unsubscribe-link" title={`${draft.providerName} adds the unsubscribe link and your address when it sends.`}>Unsubscribe</span>
          </footer>
        </div>
      </article>
    </div>
  );
}
