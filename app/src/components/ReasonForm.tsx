/* A short reason, typed and sent: rejecting a request to take a plan, rejecting a work request
   (Team chat card l2; docs/design/team-chat/spec.md, section 5.8). Extracted from the admin-release
   reason input in screens/Library/PlanOwnership.tsx, which l2 switches to it.
   Enter sends (when the reason is allowed), Escape cancels. `field` and `action` name the form and its
   confirm button for a caller's own selectors (data-field, data-action). */

import { useState, type ReactElement } from "react";
import { field as fieldClass, main, quiet } from "./ui";

export interface ReasonFormProps {
  label: string;
  placeholder?: string;
  required?: boolean;
  max?: number;
  onSubmit(reason: string): void;
  onCancel(): void;
  /* The confirm button's words; "Send" when absent. */
  submit?: string;
  disabled?: boolean;
  busy?: boolean;
  field?: string;
  action?: string;
}

export function ReasonForm({ label, placeholder, required = false, max = 500, onSubmit, onCancel, submit = "Send",
  disabled = false, busy = false, field, action }: ReasonFormProps): ReactElement {
  const [reason, setReason] = useState("");
  const trimmed = reason.trim();
  const ready = !disabled && (!required || trimmed.length > 0);
  const send = () => { if (ready) onSubmit(trimmed); };
  return (
    <span className="flex basis-full flex-wrap items-center gap-1.5" data-field={field}>
      <input type="text" aria-label={label} placeholder={placeholder ?? (required ? "Reason (required)" : "Reason (optional)")}
        className={`${fieldClass} min-w-0 flex-1`} value={reason} maxLength={max} disabled={disabled}
        onChange={(e) => setReason(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter") { e.preventDefault(); send(); }
          else if (e.key === "Escape") { e.preventDefault(); onCancel(); }
        }} />
      <button type="button" data-action={action} data-busy={busy || undefined} disabled={!ready} className={main} onClick={send}>{submit}</button>
      <button type="button" className={quiet} disabled={disabled} onClick={onCancel}>Cancel</button>
    </span>
  );
}
