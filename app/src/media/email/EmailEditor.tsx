import { useEffect, useRef, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { ArrowLeftIcon, CheckIcon } from "../../components/icons";
import { StatusLine } from "../composer/chrome";
import { DateTimeFields } from "../composer/TimePicker";
import { SparkleIcon } from "../icons";
import { button, main, PlatformMark, PREVIEWED } from "../parts";
import { useCaptureMediaAction } from "../serverSignIn";
import { EmailPreview, formatEmailDate as when } from "./EmailPreview";
import { canCancelEmail, type EmailAudiences, type EmailBlock, type EmailDecision, type EmailDraft } from "./types";

/* One email, in the composer's look: the way it will sit in an inbox (who it is from, the subject, the preview line),
   the words of the email under it, who it goes to and when, and Approve or Skip. Media wrote it; the person's own
   email tool sends it. */

const SELECT = "min-h-[34px] rounded-lg border border-line-strong bg-transparent px-2.5 py-1.5 text-sm text-ink";

// a held email is changed in the same place: the engine keeps the person's words and it is ready again
const EDITABLE = (draft: EmailDraft) => draft.state === "awaiting_approval" || draft.state === "embargoed";
/* A local "2026-12-20T09:00" for the time field, from an offset time. */
export const emailLocalTime = (iso: string | null) => {
  if (!iso) return "";
  const d = new Date(iso);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
};
const percent = (n: number) => `${Math.round(n * 100)}%`;
const sameBlocks = (a: EmailBlock[], b: EmailBlock[]) => JSON.stringify(a) === JSON.stringify(b);
const failure = (e: unknown) => (e instanceof Error && e.message ? e.message : "Encore could not keep that.");

export function EmailEditor({ client, draft: first, backLabel, onBack, onChanged, onDecided }: {
  client: DaemonClient;
  draft: EmailDraft;
  backLabel: string;
  onBack(): void;
  /* The draft as the engine holds it now, after each kept change. */
  onChanged?(draft: EmailDraft): void;
  /* The person approved or skipped it: the review moves on. */
  onDecided?(outcome: "approved" | "skipped"): void;
}) {
  const [draft, setDraft] = useState(first);
  const [subject, setSubject] = useState(first.subject);
  const [preview, setPreview] = useState(first.previewText);
  const [blocks, setBlocks] = useState(first.blocks);
  const [error, setError] = useState("");
  const [unconfirmedEdit, setUnconfirmedEdit] = useState(false);
  const [audiences, setAudiences] = useState<EmailAudiences | null>(null);
  const [timing, setTiming] = useState(false);
  const [planned, setPlanned] = useState<{ value: string }>();
  /* Decisions go to the engine one at a time, each for the revision the one before it left: a second one made while
     the first is still on its way waits for it, instead of racing it and being answered out of order. */
  const latest = useRef(first);
  const queue = useRef<Promise<unknown>>(Promise.resolve());
  const refused = useRef(0);
  const captureAction = useCaptureMediaAction(client);
  const readOnly = !EDITABLE(draft);

  useEffect(() => {
    let current = true;
    client.mediaEmailAudiences(draft.accountId).then((a) => { if (current) setAudiences(a); }, () => {});
    return () => { current = false; };
  }, [client, draft.accountId]);

  /* What the engine kept is shown. Words the person has typed since the request went are theirs and stay. */
  const adopt = (next: EmailDraft, base: { subject: string; previewText: string; blocks: EmailBlock[] }) => {
    latest.current = next;
    setDraft(next);
    setSubject((now) => now === base.subject ? next.subject : now);
    setPreview((now) => now === base.previewText ? next.previewText : now);
    setBlocks((now) => sameBlocks(now, base.blocks) ? next.blocks : now);
    onChanged?.(next);
  };

  /* Sends one decision; answers the draft as the engine holds it after, or null when it was refused. */
  const decide = (decision: EmailDecision, { canWrite, acceptReply } = captureAction()): Promise<EmailDraft | null> => {
    const refusedBefore = refused.current;
    const run = queue.current.then(async (): Promise<EmailDraft | null> => {
      // approving after a change that was refused would approve words the person is no longer looking at
      if (!canWrite() || (decision.action === "approve" && refused.current !== refusedBefore)) return null;
      const at = latest.current;
      const sent = decision.action === "edit" ? decision : null;
      setError("");
      try {
        const next = await client.decideMediaEmail(at.id, at.revision, decision);
        if (!(await acceptReply())) return null;
        adopt(next, sent ? { subject: sent.subject ?? at.subject, previewText: sent.previewText ?? at.previewText, blocks: sent.blocks ?? at.blocks } : at);
        if (sent) setUnconfirmedEdit(false);
        return next;
      } catch (e) {
        if (!(await acceptReply())) return null;
        refused.current += 1;
        const rejected = e instanceof DaemonError && (e.code === "invalid" || e.code === "conflict");
        setError(failure(e));
        if (sent) setUnconfirmedEdit(!rejected);
        if (sent && rejected) {
          setSubject((now) => now === (sent.subject ?? at.subject) ? at.subject : now);
          setPreview((now) => now === (sent.previewText ?? at.previewText) ? at.previewText : now);
          setBlocks((now) => sameBlocks(now, sent.blocks ?? at.blocks) ? at.blocks : now);
        }
        return null;
      }
    });
    queue.current = run;
    return run;
  };

  const edited = subject !== draft.subject || preview !== draft.previewText || !sameBlocks(blocks, draft.blocks);
  const saveWords = () => {
    if (readOnly || !edited) return;
    void decide({ action: "edit", subject, previewText: preview, blocks });
  };

  const audience = audiences?.audiences.find((a) => a.id === draft.audienceId);
  const needsSender = !draft.sender.name || !draft.sender.email;
  const ready = draft.state === "awaiting_approval" && !draft.sourceChanged && !!draft.audienceId && !needsSender
    && (!draft.linked || !!draft.at) && !(unconfirmedEdit && edited);
  const where = draft.audienceName ?? "your list";

  const status = (() => {
    if (draft.sourceChanged) return { ok: false, headline: "The post changed after this email was drafted.", detail: "Skip the email and add it again to use the new words." };
    if (draft.state === "embargoed") return { ok: false, headline: "Encore is holding this back.", detail: draft.reasons.join(" ") };
    if (draft.state === "sent") return { ok: true, headline: "Sent.", detail: draft.note ?? `It went to ${where}.` };
    if (draft.state === "scheduled" && draft.delivery === "previewed") return { ok: true, headline: `${PREVIEWED}.`, detail: draft.note ?? "" };
    if (draft.state === "scheduled") return { ok: true, headline: draft.dueAt ? `Scheduled for ${when(draft.dueAt)}.` : "Scheduled.", detail: draft.note ?? "" };
    if (draft.state === "approved") return draft.delivery === "unconfirmed"
      ? { ok: false, headline: "Not sure this went out.", detail: `${draft.note ?? ""} Look in ${draft.providerName} before sending again.`.trim() }
      : { ok: true, headline: "Sending…", detail: "" };
    if (draft.state === "skipped") return { ok: true, headline: "Skipped.", detail: "" };
    if (draft.note) return { ok: false, headline: "This did not go out.", detail: draft.note };
    if (!draft.audienceId) return { ok: false, headline: "Choose who this goes to.", detail: "" };
    if (needsSender) return { ok: false, headline: "Add who the email comes from.", detail: "You can do that in Accounts, under Email." };
    return { ok: true, headline: "Ready to send.", detail: draft.live ? `It goes to ${where}.` : `It goes to ${where}. Preview only: nothing is sent until you turn on live sending in Accounts.` };
  })();

  /* One approval at a time: another click while it is on its way is the same decision, not a second one. */
  const approving = useRef(false);
  const approve = async () => {
    if (approving.current) return;
    const action = captureAction();
    approving.current = true;
    try {
      const next = await decide({ action: "approve", expectedLive: draft.live }, action);
      if (!next || !(await action.acceptReply())) return;
      // The engine answers a refusal from the email tool as an ordinary answer: the email is back in review with the
      // reason. The step stays open, the reason is on screen, and anything already waiting behind it is dropped.
      if (next.state === "awaiting_approval" || next.state === "embargoed") {
        refused.current += 1;
        if (!next.note) setError("Encore could not send this. Check it and try approving again.");
        return;
      }
      onDecided?.("approved");
    } finally {
      approving.current = false;
    }
  };
  const skip = async () => {
    const action = captureAction();
    if (await decide({ action: "skip" }, action) && await action.acceptReply()) onDecided?.("skipped");
  };
  const refreshNumbers = async () => {
    const { canWrite, acceptReply } = captureAction();
    if (!canWrite()) return;
    try {
      await client.mediaEmailStats(draft.id);
      if (!(await acceptReply())) return;
      const next = await client.mediaEmailDraft(draft.id);
      if (await acceptReply()) adopt(next, latest.current);
    } catch (e) {
      if (await acceptReply()) setError(failure(e));
    }
  };

  return (
    <div data-email-editor className="flex h-full min-h-0 flex-col">
      <div className="flex items-center gap-3 px-7 pt-2.5">
        <button type="button" aria-label={`Back to ${backLabel}`} onClick={onBack} className="inline-flex items-center gap-2 rounded-lg px-1.5 py-1 text-[13px] text-ink-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-branch">
          <ArrowLeftIcon size={15} />
          {backLabel}
        </button>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto px-8 pb-6">
        <div className="mx-auto w-full max-w-[680px] min-w-0">
          <p className="mt-[15px] flex items-center gap-2.5 text-[13.5px] text-ink-2">
            <SparkleIcon size={15} className="shrink-0 text-ink-3" />
            Email drafted by Encore, sent by {draft.providerName}
          </p>

          <EmailPreview draft={draft} audience={audience} subject={subject} preview={preview} blocks={blocks} readOnly={readOnly}
            setSubject={setSubject} setPreview={setPreview} setBlocks={setBlocks} saveWords={saveWords} />

          <dl className="mt-5 grid grid-cols-[120px_minmax(0,1fr)] items-center gap-x-4 gap-y-3 px-1 text-sm">
            <dt className="text-ink-2">Goes to</dt>
            <dd className="flex flex-wrap items-center gap-2">
              {readOnly || !audiences ? <span>{where}{draft.segmentName ? `, ${draft.segmentName}` : ""}</span> : (
                <>
                  <select
                    aria-label="Audience"
                    value={draft.audienceId ?? ""}
                    onChange={(e) => {
                      const pick = audiences.audiences.find((a) => a.id === e.target.value);
                      void decide({ action: "plan", audienceId: pick?.id ?? null, audienceName: pick?.name ?? "" });
                    }}
                    className={SELECT}
                  >
                    {!draft.audienceId && <option value="">Choose an audience</option>}
                    {audiences.audiences.map((a) => <option key={a.id} value={a.id}>{a.name}{a.size !== null ? ` (${a.size.toLocaleString("en-US")})` : ""}</option>)}
                  </select>
                  {audiences.canSegment && audience && audience.segments.length > 0 && (
                    <select
                      aria-label="Part of the audience"
                      value={draft.segmentId ?? ""}
                      onChange={(e) => {
                        const pick = audience.segments.find((s) => s.id === e.target.value);
                        void decide({ action: "plan", segmentId: pick?.id ?? null, segmentName: pick?.name ?? "" });
                      }}
                      className={SELECT}
                    >
                      <option value="">Everyone</option>
                      {audience.segments.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
                    </select>
                  )}
                </>
              )}
            </dd>
            <dt className="text-ink-2">When</dt>
            <dd className="flex flex-wrap items-center gap-2">
              {draft.canSchedule ? (
                <>
                  <span data-when>{draft.at ? when(draft.at) : draft.linked ? "Choose a time" : "As soon as you approve"}</span>
                  {!readOnly && <button type="button" onClick={() => setTiming((t) => !t)} aria-expanded={timing} className={button}>Change</button>}
                  {timing && !readOnly && (
                    <DateTimeFields dateLabel="Send date" timeLabel="Send time" fieldClass={SELECT}
                      value={planned?.value ?? emailLocalTime(draft.at)}
                      onChange={(value) => {
                        if (!value && draft.linked) return;
                        const next = { value };
                        setPlanned(next);
                        void decide({ action: "plan", at: value ? new Date(value).toISOString() : null }).then(() => {
                          setPlanned((current) => current === next ? undefined : current);
                        });
                      }}
                    />
                  )}
                </>
              ) : (
                <span data-when>As soon as you approve <span className="text-ink-3">({draft.providerName} cannot schedule from here)</span></span>
              )}
            </dd>
          </dl>

          <StatusLine id="email-status" ok={status.ok} headline={status.headline} detail={status.detail} />
          {error && <p role="alert" data-email-error className="mt-2 px-1 text-sm text-fail">{error}</p>}

          {draft.state === "sent" && (
            <p data-stats className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-1 px-1 text-sm text-ink-2">
              {draft.stats ? (
                <>
                  <span>Opened {percent(draft.stats.openRate)}</span>
                  <span>Clicked {percent(draft.stats.clickRate)}</span>
                  <span>{draft.stats.unsubscribes} unsubscribed</span>
                </>
              ) : <span>Numbers appear here once {draft.providerName} has them.</span>}
              <button type="button" onClick={() => void refreshNumbers()} className={button}>Refresh numbers</button>
            </p>
          )}

          {(!readOnly || canCancelEmail(draft)) && (
            <div className="mt-5 flex items-center gap-3 px-1">
              {!readOnly && <button type="button" onClick={() => void approve()} disabled={!ready} aria-describedby="email-status" title={ready ? undefined : status.headline} className={`${main} gap-2`}>
                <CheckIcon size={15} />
                Approve
              </button>}
              <button type="button" onClick={() => void skip()} className={button}>{canCancelEmail(draft) ? "Cancel email" : "Skip"}</button>
              <span data-sending={draft.live ? "live" : "preview"} className="ml-auto flex items-center gap-2 text-[13px] text-ink-3">
                <PlatformMark platform="email" size={14} />
                {draft.live ? `Sends through ${draft.providerName}` : "Preview only"}
              </span>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
