/* Settings › Organization: the Git organizations the company's code is in, one per line. Saved for everyone
   with the chat settings, so it is shown only where the server's reply carries it. */

import { useState } from "react";
import { field, main, quiet } from "../../components/ui";

export function GitLocationsRow({ locations, editing, busy, onEdit, onCancel, onSave }: {
  locations: string[];
  editing: boolean;
  busy: boolean;
  onEdit(): void;
  onCancel(): void;
  onSave(locations: string[]): void;
}) {
  const [text, setText] = useState("");
  const name = "Git locations";
  const help = "The Git organizations your company's code is in, such as github.com/your-org.";
  const edit = () => {
    setText(locations.join("\n"));
    onEdit();
  };
  return (
    <div data-testid="org-setting-git_locations" data-state={editing ? "editing" : "reading"} className={`border-t px-s2 py-s1 border-line ${editing ? "bg-here-block" : ""}`}>
      {editing ? (
        <div className="flex flex-col gap-s1">
          <div><h4 className="text-sm font-medium">{name}</h4><p className="text-xs text-ink-3">{help} One per line.</p></div>
          <textarea className={`${field} min-h-20 font-mono`} aria-label={name} value={text} disabled={busy} onChange={(e) => setText(e.target.value)} />
          <div className="flex justify-end gap-s1">
            <button type="button" className={quiet} disabled={busy} onClick={onCancel}>Cancel</button>
            <button type="button" className={main} disabled={busy} onClick={() => onSave(text.split("\n").map((l) => l.trim()).filter(Boolean))}>
              {busy ? "Saving…" : "Save for everyone"}
            </button>
          </div>
        </div>
      ) : (
        <div className="grid grid-cols-[minmax(0,1fr)_minmax(120px,280px)_64px] items-center gap-x-s3">
          <div><h4 className="text-sm font-medium">{name}</h4><p className="text-xs text-ink-3">{help}</p></div>
          <span className="min-w-0 break-all text-sm">{locations.length ? locations.join(", ") : "None"}</span>
          <button type="button" className={`${quiet} justify-self-end text-xs`} aria-label={`Change ${name}`} disabled={busy} onClick={edit}>Change</button>
        </div>
      )}
    </div>
  );
}
