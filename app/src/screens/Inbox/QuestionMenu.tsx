import { useLayoutEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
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
  const form = useRef<HTMLFormElement>(null);
  const focusOther = useRef(false);
  const draft = useInboxDraft(draftKey);
  const sending = actions.busy.has(itemKey(item));
  const busy = sending || (!!draftKey && actions.sending.length > 0);
  const menu = menuQuestion(item);
  const options = !!draftKey && menu;
  const selected = item.choices?.find((choice) => draft.choice === `choice:${choice.id}`);
  useLayoutEffect(() => {
    if (!focusOther.current) return;
    const box = form.current?.querySelector<HTMLTextAreaElement>("textarea");
    if (box) {
      focusOther.current = false;
      box.focus();
    }
  }, [other, draft.choice]);
  const requestOtherFocus = () => {
    const box = form.current?.querySelector<HTMLTextAreaElement>("textarea");
    if (box) box.focus();
    else focusOther.current = true;
  };
  const done = (said: string) => (ok: boolean) => {
    if (!ok) return;
    draft.clear();
    onAnswered?.(said);
  };
  const send = (e: FormEvent) => {
    e.preventDefault();
    if (busy) return;
    if (options && selected) {
      actions.run(item, "choose", { token: item.request_id, choice: selected.id }, done(selected.label), draft.text || selected.label);
      return;
    }
    const said = draft.text.trim();
    if (!said || (options && draft.choice !== "other")) return;
    if (menu) actions.run(item, "choose", { token: item.request_id, text: said }, done(said), draftKey && draft.text);
    else actions.run(item, "answer", { text: said, request_id: item.request_id ?? undefined, typed: draft.typed }, done(said), draftKey && draft.text);
  };
  if (menu && !options && !other) return (
    <div className="iq-question" data-testid="question-card">
      <div className={inline ? "flex flex-wrap items-center gap-1.5" : "iq-choices"} role="menu" data-testid="question-choices">
        {item.choices!.map((c) => (
          <button key={c.id} type="button" role="menuitem" className="btn btn-secondary text-xs" data-testid="question-choice" data-choice={c.id}
            disabled={busy} onClick={() => actions.run(item, "choose", { token: item.request_id, choice: c.id }, done(c.label))}>{c.label}</button>
        ))}
        <button type="button" role="menuitem" className="btn btn-quiet text-xs" data-testid="question-other" disabled={busy} onClick={() => { requestOtherFocus(); setOther(true); }}>
          {inline ? "Something else" : "Other answer…"}
        </button>
      </div>
      {(view || triage) && <div className="iq-acts">{view}{triage}</div>}
    </div>
  );
  return (
    <form ref={form} onSubmit={send} data-testid="answer-form">
      {options && <div className="iq-question" data-testid="question-card">
        <div className="iq-answers" aria-label="Your answer" data-testid="question-choices">
          {item.choices!.map((choice, index) => (
            <button key={choice.id} type="button" className="iq-answer" data-testid="question-choice" data-choice={choice.id}
              data-answer-key={index < 3 ? index + 1 : undefined} disabled={busy}
              onClick={() => actions.run(item, "choose", { token: item.request_id, choice: choice.id }, done(choice.label), draft.text || choice.label)}>
              {index < 3 && <kbd>{index + 1}</kbd>}<span>{choice.label}</span>
            </button>
          ))}
          <button type="button" className="iq-answer" data-testid="question-other" data-answer-key={item.choices!.length < 3 ? item.choices!.length + 1 : undefined} disabled={busy} onClick={() => { requestOtherFocus(); draft.choose("other"); }}>
            {item.choices!.length < 3 && <kbd>{item.choices!.length + 1}</kbd>}<span>Something else…</span>
          </button>
        </div>
      </div>}
      {(!options || draft.choice === "other") && <div className="iq-box"><textarea rows={2} placeholder={placeholder} aria-label="Your answer" data-testid="answer-box"
        readOnly={!!draftKey && sending} {...draft.textarea}
        onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) send(e); }} /></div>}
      {draftKey && sending && <span role="status">Sending…</span>}
      <div className="iq-acts">
        {(!options || draft.choice === "other") && <button type="submit" className="btn btn-primary text-xs" data-primary data-testid="answer-send"
          disabled={busy || (options && !selected && (draft.choice !== "other" || !draft.text.trim()))}>Answer</button>
        }
        {view}{triage}
      </div>
    </form>
  );
}
