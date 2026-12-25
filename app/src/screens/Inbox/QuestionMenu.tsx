import { useState, type FormEvent, type ReactNode } from "react";
import type { InboxItemDTO } from "../../api/schema";
import { itemKey } from "./items";
import type { InboxActions } from "./useInboxActions";
import { useInboxDraft, type InboxDraftKey } from "./inboxDrafts";

export const menuQuestion = (item: InboxItemDTO) => item.kind === "question" && !!item.choices?.length;

export function QuestionMenu({ item, actions, onAnswered, placeholder, view, triage, inline = false, draftKey }: {
  item: InboxItemDTO;
  actions: InboxActions;
  onAnswered?(text: string): void;
  placeholder: string;
  view?: ReactNode;
  triage?: ReactNode;
  inline?: boolean;
  draftKey?: InboxDraftKey;
}) {
  const [other, setOther] = useState(false);
  const draft = useInboxDraft(draftKey);
  const busy = actions.busy.has(itemKey(item));
  const menu = menuQuestion(item);
  const done = (said: string) => (ok: boolean) => {
    if (!ok) return;
    draft.clear();
    onAnswered?.(said);
  };
  const send = (e: FormEvent) => {
    e.preventDefault();
    const said = draft.text.trim();
    if (!said || busy) return;
    if (menu) actions.run(item, "choose", { token: item.request_id, text: said }, done(said));
    else actions.run(item, "answer", { text: said, request_id: item.request_id ?? undefined }, done(said));
  };
  if (menu && !other) return (
    <div className="iq-question" data-testid="question-card">
      <div className={inline ? "flex flex-wrap items-center gap-1.5" : "iq-choices"} role="menu" data-testid="question-choices">
        {item.choices!.map((c) => (
          <button key={c.id} type="button" role="menuitem" className="btn btn-secondary text-xs" data-testid="question-choice" data-choice={c.id}
            disabled={busy} onClick={() => actions.run(item, "choose", { token: item.request_id, choice: c.id }, done(c.label))}>{c.label}</button>
        ))}
        <button type="button" role="menuitem" className="btn btn-quiet text-xs" data-testid="question-other" disabled={busy} onClick={() => setOther(true)}>
          {inline ? "Something else" : "Other answer…"}
        </button>
      </div>
      {(view || triage) && <div className="iq-acts">{view}{triage}</div>}
    </div>
  );
  return (
    <form onSubmit={send} data-testid="answer-form">
      <div className="iq-box"><textarea rows={2} placeholder={placeholder} aria-label="Your answer" data-testid="answer-box" {...draft.textarea}
        onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) send(e); }} /></div>
      <div className="iq-acts">
        <button type="submit" className="btn btn-primary text-xs" data-testid="answer-send" disabled={busy}>Answer <kbd>⏎</kbd></button>
        {view}{triage}
      </div>
    </form>
  );
}
