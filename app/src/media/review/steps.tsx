import { useRef, useState } from "react";
import { CheckIcon, LockIcon } from "../../components/icons";
import { Sheet } from "../../components/Sheet";
import { EmojiButton } from "../emoji/EmojiButton";
import { CopyIcon, MoonIcon, ReturnIcon } from "../icons";
import { button, CARD, main, PAGE_HEAD, PersonFace, PlatformMark, quiet, SectionHead, WorkspaceLogo } from "../parts";
import { PLATFORM_NAMES, type TodayData } from "../types";
import { countFor } from "../composer/counting";
import { PostPreview, Words } from "./cards";
import { ReviewHead } from "./chrome";
import { REPLIES, type ReviewReply } from "./fixtures";
import { shorten, type HeldChoice, type ReviewDispatch, type ReviewState } from "./state";
import type { ReviewHeld } from "./types";

type StepProps = { state: ReviewState; dispatch: ReviewDispatch; onBack: () => void; onNext: () => void };

function Avatar({ reply }: { reply: ReviewReply }) {
  return (
    <span className="relative shrink-0">
      <PersonFace name={reply.name} size={32} tone={reply.tone} />
      <span className="absolute -bottom-1 -right-1 rounded-full bg-canvas p-px"><PlatformMark platform={reply.platform} size={14} /></span>
    </span>
  );
}

const draftOf = (r: ReviewReply, s: ReviewState) => s.replyTexts[r.id] ?? r.draft ?? "";

/* The drafted replies: the person approves what is sent for them, and copies what they send themselves. */
export function RepliesStep({ state, dispatch, onBack, onNext, replies = REPLIES, live = false }: StepProps & { replies?: ReviewReply[]; live?: boolean }) {
  const replyDrafts = replies.filter((r) => r.draft);
  const replySends = replies.filter((r) => !r.draft);
  const waiting = replyDrafts.filter((r) => !state.replies[r.id]);
  const [pick, setPick] = useState(waiting[0]?.id ?? replyDrafts[0]?.id);
  const [editing, setEditing] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const replyArea = useRef<HTMLTextAreaElement>(null);
  const reply = replyDrafts.find((r) => r.id === pick) ?? waiting[0] ?? replyDrafts[0];
  const text = reply ? draftOf(reply, state) : "";
  const status = reply && state.replies[reply.id];
  const limit = reply?.platform === "x" ? 280 : reply?.platform === "linkedin" ? 3000 : 300;

  /* The conversation opens in a sheet here, keyed by the reply (the original, and the words to paste); "Copied" is only
     said once the clipboard has the words. A refused write leaves the sheet and the button as they were, to try again. */
  const [conversation, setConversation] = useState<string | null>(null);
  /* The latest copy attempt, whose answer is all that "Copied" rests on: an earlier success for the same reply says
     nothing about what the clipboard holds now. Only one write is in flight at a time, across the rows and the sheet,
     so the clipboard can't end up holding a different reply than the one that says Copied. */
  const attempt = state.copy;
  const busy = attempt?.status === "pending";
  const writing = useRef(false);
  const copyAndOpen = async (r: ReviewReply) => {
    // the state covers a write begun before Review was left; the ref covers two clicks before the state is drawn
    if (busy || writing.current) return;
    writing.current = true;
    setConversation(r.id);
    dispatch({ type: "copy", id: r.id, status: "pending" });
    try {
      await navigator.clipboard.writeText(r.copy ?? r.text);
      dispatch({ type: "copy", id: r.id, status: "done" });
    } catch {
      // no clipboard, or the person refused it
      dispatch({ type: "copy", id: r.id, status: "failed" });
    } finally {
      writing.current = false;
    }
  };
  const opened = replySends.find((r) => r.id === conversation);
  const copied = (id: string) => attempt?.id === id && attempt.status === "done";
  const resolve = (id: string, as: "approved" | "skipped") => {
    dispatch({ type: "reply", id, status: as }, () => {
      const after = waiting.find((r) => r.id !== id);
      if (after) { setPick(after.id); setEditing(null); }
    });
  };
  return (
    <div className="relative flex min-h-0 flex-1 flex-col">
      {opened && (
        <Sheet
          label={`Conversation with ${opened.name}`}
          title={opened.name}
          subtitle={<span className="flex items-center gap-1.5"><PlatformMark platform={opened.platform} size={14} />{opened.kind} · {opened.handle}</span>}
          onClose={() => setConversation(null)}
          footer={
            <div className="flex items-center gap-s2 px-s3 py-s2">
              <span className="flex items-center gap-1 text-xs text-ink-2">
                {copied(opened.id) ? <><CheckIcon size={14} />Copied</> : "Not copied yet"}
              </span>
              {!copied(opened.id) && (
                <button type="button" disabled={busy} className={`${button} gap-1.5`} onClick={() => void copyAndOpen(opened)}>
                  <CopyIcon size={14} />
                  Copy
                </button>
              )}
              {opened.url && <a href={opened.url} target="_blank" rel="noopener noreferrer" className={`${quiet} ml-auto`}>
                Open on {PLATFORM_NAMES[opened.platform]}
              </a>}
            </div>
          }
        >
          <div className="flex gap-3">
            <PersonFace name={opened.name} size={32} tone={opened.tone} />
            <div className="min-w-0">
              <p className="text-sm"><span className="font-medium">{opened.name}</span> <span className="text-ink-3">{opened.handle} · {opened.when}</span></p>
              <p data-original className="mt-1 text-[13px] leading-5">{opened.text}</p>
            </div>
          </div>
          <div className="rounded-md border border-line bg-surface-2 p-3">
            <p className="text-xs text-ink-3">Your reply</p>
            <p data-reply className="mt-1 text-[13px] leading-5">{opened.copy ?? opened.text}</p>
          </div>
        </Sheet>
      )}
      <ReviewHead title="Replies" onBack={onBack}>
        {waiting.length > 0 ? (
          <button type="button" className={button} onClick={() => dispatch(waiting.map((r) => ({ type: "reply", id: r.id, status: "approved" })))}>
            Approve all {waiting.length}
          </button>
        ) : (
          <button type="button" className={`${main} gap-2`} onClick={onNext}>
            Continue
            <ReturnIcon size={14} />
          </button>
        )}
      </ReviewHead>
      <div className="grid min-h-0 flex-1 grid-cols-[minmax(0,1fr)] gap-x-6 px-10 min-[1100px]:grid-cols-[minmax(0,1fr)_minmax(0,1.1fr)]">
        <div className="overflow-y-auto pb-s4 pt-2">
          {replyDrafts.length > 0 && <section aria-label={live ? "Draft replies" : "Sent for you"}>
            <div className="pb-3"><SectionHead count={replyDrafts.length}>{live ? "Draft replies" : "Sent for you once you approve"}</SectionHead></div>
            <ul className={`${CARD} space-y-0.5 p-2`}>
              {replyDrafts.map((r) => (
                <li key={r.id}>
                  <button
                    type="button"
                    aria-current={pick === r.id || undefined}
                    onClick={() => { setPick(r.id); setEditing(null); }}
                    className={`flex w-full items-center gap-3 rounded-2xl px-3 py-3 text-left ${pick === r.id ? "bg-[var(--m-selected-row)]" : "hover:bg-[var(--m-hover)]"}`}
                  >
                    <Avatar reply={r} />
                    <span className="min-w-0 flex-1">
                      <span className="flex items-baseline gap-2 text-sm"><span className="font-medium">{r.name}</span><span className="text-ink-2">{r.kind}</span></span>
                      <span className="block truncate text-[13px] text-ink-2">{r.text}</span>
                    </span>
                    {state.replies[r.id] === "approved" ? (
                      <span className="flex items-center gap-1 text-xs text-pass"><CheckIcon size={14} />Approved</span>
                    ) : state.replies[r.id] === "skipped" ? (
                      <span className="text-xs text-ink-3">Skipped</span>
                    ) : (
                      <span className="font-mono text-xs text-ink-3">{r.when}</span>
                    )}
                  </button>
                </li>
              ))}
            </ul>
          </section>}
          {replySends.length > 0 && <section aria-label="You send" className="mt-s4">
            <div className="pb-3"><SectionHead count={replySends.length}>You send these yourself</SectionHead></div>
            <ul className={`${CARD} space-y-0.5 p-2`}>
              {replySends.map((r) => (
                <li key={r.id} className="flex items-center gap-3 px-3 py-3">
                  <Avatar reply={r} />
                  <span className="min-w-0 flex-1">
                    <span className="flex items-baseline gap-2 text-sm"><span className="font-medium">{r.name}</span><span className="text-ink-2">{r.kind}</span><span className="ml-auto font-mono text-xs text-ink-3">{r.when}</span></span>
                    <span className="block truncate text-[13px] text-ink-2">{r.text}</span>
                  </span>
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void copyAndOpen(r)}
                    className={`${button} shrink-0 gap-1.5`}
                  >
                    {copied(r.id) ? <CheckIcon size={14} /> : <CopyIcon size={14} />}
                    {copied(r.id) ? "Copied" : r.url ? "Copy and open" : "Copy"}
                  </button>
                </li>
              ))}
            </ul>
          </section>}
        </div>
        {reply && <aside aria-label={`${reply.name}'s reply`} className="min-w-0 overflow-y-auto pb-s4 pt-2">
          <div className={`${CARD} p-6`}>
          <p className="flex items-center gap-2 text-[13px] text-ink-2"><PlatformMark platform={reply.platform} size={16} />{reply.kind}</p>
          <div className="mt-s3 flex gap-3">
            <PersonFace name={reply.name} size={32} tone={reply.tone} />
            <div className="min-w-0">
              <p className="text-sm"><span className="font-medium">{reply.name}</span> <span className="text-ink-3">{reply.handle} · {reply.when}</span></p>
              <p className="mt-1 text-[13px] leading-5 text-ink-2"><Words text={reply.text} /></p>
            </div>
          </div>
          <div className="mt-s3 flex gap-3">
            {live ? <PlatformMark platform={reply.platform} size={24} /> : <WorkspaceLogo size={32} />}
            <div className="min-w-0 flex-1">
              {live ? <p className="text-sm font-medium">Draft reply</p> : <p className="text-sm"><span className="font-medium">Fernhill Coffee</span> <span className="text-ink-3">@fernhillcoffee</span></p>}
              {editing === reply.id ? (
                <>
                  <textarea
                    ref={replyArea}
                    aria-label="Edit the reply"
                    value={draft}
                    rows={5}
                    onChange={(e) => setDraft(e.target.value)}
                    className="mt-1 block w-full resize-none rounded-lg border border-line-strong bg-canvas p-3 text-[13px] leading-5"
                  />
                  <div className="mt-1 flex justify-end"><EmojiButton field={replyArea} value={draft} onChange={setDraft} /></div>
                </>
              ) : (
                <p data-reply-draft className="mt-1 rounded-lg border border-line-strong p-3 text-[13px] leading-5"><Words text={text} /></p>
              )}
              <p className="mt-2 flex justify-between px-1 text-xs text-ink-3">
                <span>{reply.check}</span>
                <span className="font-mono">{countFor(reply.platform, editing === reply.id ? draft : text)} / {limit}</span>
              </p>
              <div className="mt-s2 flex items-center gap-2">
                {editing === reply.id ? (
                  <>
                    <button type="button" className={main} onClick={() => dispatch({ type: "replyText", id: reply.id, text: draft, original: reply.draft }, () => setEditing(null))}>Save</button>
                    <button type="button" className={quiet} onClick={() => setEditing(null)}>Cancel</button>
                  </>
                ) : (
                  <>
                    <button type="button" className={`${main} gap-1.5`} disabled={status === "approved"} onClick={() => resolve(reply.id, "approved")}>
                      {status === "approved" && <CheckIcon size={14} />}
                      {status === "approved" ? "Approved" : "Approve"}
                    </button>
                    {(!live || !status) && <button type="button" className={button} onClick={() => { setDraft(text); setEditing(reply.id); }}>Edit</button>}
                    <button type="button" className={`${quiet} ml-auto`} disabled={live ? !!status : status === "skipped"} onClick={() => resolve(reply.id, "skipped")}>Skip</button>
                  </>
                )}
              </div>
            </div>
          </div>
          </div>
        </aside>}
      </div>
    </div>
  );
}

const OPTION_TO_CHOICE: Record<string, HeldChoice> = { name: "name", link: "link", own: "own", hold: "hold" };

/* The post that was held: why, what to do instead, and the draft as it stands. Each way out that posts has its words
   open to change, and "Write your own" starts from nothing. */
export function HeldStep({ state, dispatch, onBack, onNext, item, live }: StepProps & { item: ReviewHeld; live: boolean }) {
  const prior = state.held[item.id];
  const limit = item.limit ?? 280;
  const [choice, setChoice] = useState<HeldChoice>(prior?.choice ?? (live ? "own" : "name"));
  const [drafted] = useState<Partial<Record<HeldChoice, string>>>(() => ({
    ...Object.fromEntries(item.options.map((o) => [o.id, o.id === "link" ? `${o.post}${item.publicPost ?? ""}` : o.post])),
    own: live ? item.draft : "",
  }));
  const [texts, setTexts] = useState<Partial<Record<HeldChoice, string>>>(() => ({ ...drafted, ...(prior ? { [prior.choice]: prior.text } : {}) }));
  const posting = choice !== "hold";
  const text = texts[choice] ?? "";
  // the customer's name came from a private ticket: no way out may carry it in free text (a public post is linked, not named here)
  const names = posting && item.name && text.toLowerCase().includes(item.name.toLowerCase());
  // linking their public post sends that post's address exactly, as a whole word of the text (not a longer address)
  const needsLink = choice === "link" && !text.split(/\s+/).includes(item.publicPost ?? "");
  const used = countFor(item.platform ?? "x", text);
  // only words the person changed (or saved before) can be too long for them to fix
  const over = used > limit && (!!item.own || text !== drafted[choice]);
  const unfit = posting && (!text.trim() || over || names || needsLink);
  const heldArea = useRef<HTMLTextAreaElement>(null);
  // without a source that holds the customer's public post there is nothing to link, so that way out isn't offered
  const ways = item.options.filter((o) => o.id !== "link" || item.publicPost);
  const options = [...ways.slice(0, -1), { id: "own", title: live ? "Edit the draft" : "Write your own", detail: "", suggested: false, post: "" }, ways[ways.length - 1]];
  const short = live && posting && over && shorten({ platform: item.platform ?? "x", limit }, text);
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <ReviewHead
        title={<>{item.title}<span className="ml-3 inline-flex items-center gap-1.5 align-middle text-[13px] font-normal text-ink-2"><span aria-hidden className="size-1.5 rounded-full bg-sap" />Held</span></>}
        onBack={onBack}
      >
        <button type="button" className={quiet} onClick={() => dispatch({ type: "held", id: item.id, choice: "hold", skip: live }, onNext)}>Skip</button>
      </ReviewHead>
      <div className="grid min-h-0 flex-1 gap-s4 overflow-y-auto px-10 pb-s4 pt-2 min-[1100px]:grid-cols-[minmax(0,1.4fr)_minmax(0,1fr)]">
        <div>
          <div className={`${CARD} flex items-start gap-3 px-5 py-4`}>
            <span className="mt-0.5 text-sap"><LockIcon size={16} /></span>
            <div>
              <p className="text-sm">{item.reason.title}</p>
              <p className="text-[13px] text-ink-2">{item.reason.detail}</p>
            </div>
          </div>
          <div className="mt-s4"><SectionHead>Instead</SectionHead></div>
          <div role="radiogroup" aria-label="Instead" className="mt-s2 flex flex-col gap-2">
            {options.map((o) => (
              <div key={o.id} className={`rounded-2xl border ${choice === o.id ? "border-pass/50 bg-pass-soft" : "border-line bg-[var(--card)] hover:bg-surface-2/60"}`}>
                <label className="flex cursor-pointer items-start gap-3 px-4 py-3">
                  <input type="radio" name="held" className="peer sr-only" checked={choice === o.id} onChange={() => setChoice(OPTION_TO_CHOICE[o.id])} />
                  <span aria-hidden className={`mt-0.5 grid size-4 shrink-0 place-items-center rounded-full border ${choice === o.id ? "border-pass" : "border-line-strong"}`}>
                    {choice === o.id && <span className="size-2 rounded-full bg-pass" />}
                  </span>
                  <span>
                    <span className="flex items-baseline gap-2 text-sm">{o.title}{o.suggested && <span className="text-xs text-ink-2">Suggested</span>}</span>
                    {/* the suggested way out's detail is its words, which show in the box once it is picked */}
                    {o.detail && !(choice === o.id && o.id === "name") && <span className="block text-[13px] text-ink-2">{o.detail}</span>}
                  </span>
                </label>
                {choice === o.id && o.id !== "hold" && (
                  <div className="px-4 pb-3">
                    <textarea
                      ref={heldArea}
                      aria-label="The post"
                      value={text}
                      rows={6}
                      placeholder="Write the post"
                      onChange={(e) => setTexts((t) => ({ ...t, [o.id]: e.target.value }))}
                      className="block w-full resize-none rounded-lg border border-line-strong bg-canvas p-3 text-[13px] leading-5 placeholder:text-ink-3"
                    />
                    <div className="mt-s1 flex items-center gap-s1">
                      {short && <button type="button" className={button} onClick={() => setTexts((t) => ({ ...t, [choice]: short.text }))}>Shorten</button>}
                      <span className="ml-auto"><EmojiButton field={heldArea} value={text} onChange={(next) => setTexts((t) => ({ ...t, [o.id]: next }))} /></span>
                    </div>
                    <p className="mt-1 flex justify-between px-1 text-xs">
                      <span role="status" className="text-fail">{names ? `Still names ${item.name}` : needsLink ? "Add the link to their post" : ""}</span>
                      <span data-count className={`font-mono ${over ? "text-fail" : "text-ink-3"}`}>{used} / {limit}</span>
                    </p>
                  </div>
                )}
              </div>
            ))}
          </div>
          <button type="button" disabled={unfit} title={unfit ? "Fix the post first" : undefined} className={`${main} mt-s3 gap-2`} onClick={() => dispatch({ type: "held", id: item.id, choice, text: posting ? text : undefined }, onNext)}>
            Continue
            <ReturnIcon size={14} />
          </button>
        </div>
        <div>
          <SectionHead>{posting ? "As it will go" : "As drafted"}</SectionHead>
          <div className="mt-s2">
            <PostPreview platform={item.platform ?? "x"} text={posting && text ? text : item.draft} tile={item.tile} mark={!posting || names ? item.name : undefined} live={live} handle={item.handle} />
          </div>
          {item.sources.length > 0 && <div className="mt-s4"><SectionHead>Where it came from</SectionHead></div>}
          <ul className={item.sources.length ? `${CARD} mt-s2 px-5 py-1` : ""}>
            {item.sources.map((s) => (
              <li key={s.title} className="flex items-center gap-3 border-t border-line py-3 text-sm first:border-t-0">
                <span className={s.private ? "text-sap" : "text-pass"}>{s.private ? <LockIcon size={16} /> : <CheckIcon size={16} />}</span>
                <span className="w-24 font-medium">{s.title}</span>
                <span className="min-w-0 flex-1 text-ink-2">{s.detail}</span>
                <span className="text-ink-2">{s.visibility}</span>
              </li>
            ))}
          </ul>
        </div>
      </div>
    </div>
  );
}

/* All clear: what is going out today, and what comes next. */
export function DoneView({ today, onClose, live }: { today: TodayData; onClose: () => void; live: boolean }) {
  const going = today.posts.filter((p) => p.scheduled).sort((a, b) => a.slots[0].time.localeCompare(b.slots[0].time));
  const held = today.posts.filter((p) => p.held);
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className={`${PAGE_HEAD} flex items-center justify-between gap-s3`}>
        <h1 className="text-[22px] font-semibold tracking-[-0.015em]">Today <span className="ml-1 text-[13px] font-normal text-ink-2">{today.dateLabel}</span></h1>
        <button type="button" className={button} onClick={onClose}>Back to Today</button>
      </div>
      <div className={`grid min-h-0 flex-1 ${live ? "" : "min-[1100px]:grid-cols-[minmax(0,1fr)_336px]"}`}>
        <div className="overflow-y-auto px-10 pb-s4 pt-2">
          <div data-all-clear className={`${CARD} flex items-center gap-4 px-6 py-5`}>
            <span className="grid size-11 place-items-center rounded-full bg-pass-soft text-pass"><CheckIcon size={20} /></span>
            <span>
              <span className="block text-lg font-semibold">All clear</span>
              <span className="block text-sm text-ink-2">Everything you approved goes out on time. There's nothing else to do.</span>
            </span>
          </div>
          {going.length > 0 && <><div className="mt-s4"><SectionHead count={going.length}>Going out</SectionHead></div>
          <ul className={`${CARD} mt-s2 px-5 py-1`}>
            {going.map((p) => (
              <li key={p.id} className="grid grid-cols-[72px_minmax(0,1fr)_auto] items-center gap-3 border-t border-line py-4 first:border-t-0">
                <span className="font-mono text-sm">{p.slots[0].time}</span>
                <span className="min-w-0">
                  <span className="block text-sm font-medium">{p.title}</span>
                  <span className="mt-1 flex items-center gap-3 text-xs text-ink-2">
                    {p.slots.map((s) => (
                      <span key={s.platform} className="flex items-center gap-1.5"><PlatformMark platform={s.platform} size={14} /><span className="font-mono">{s.time}</span></span>
                    ))}
                  </span>
                </span>
                <span className="flex items-center gap-1.5 text-[13px] text-ink-2"><span aria-hidden className="size-2 rounded-full border border-ink-3" />Scheduled</span>
              </li>
            ))}
          </ul></>}
          {held.length > 0 &&<p className="mt-s3 text-[13px] text-ink-2">{held.length} still held: {held.map((p) => p.title).join(", ")}</p>}
        </div>
        {!live && <aside aria-label="Tomorrow" className="px-10 pb-s4 pt-2 min-[1100px]:pl-0">
          <div className={`${CARD} px-6 py-5`}>
            <SectionHead>Tomorrow</SectionHead>
            <p className="mt-s2 flex gap-4 text-sm"><span className="font-mono">08:30</span>Ready for you to check</p>
            <ul className="mt-s2 border-l border-line pl-4 text-sm">
              <li className="py-1.5">Refill tins, a first look<span className="block text-xs text-ink-3">From your product updates page</span></li>
              <li className="py-1.5">Open day, save the date<span className="block text-xs text-ink-3">From your events page</span></li>
            </ul>
            <p className="mt-s3 flex items-center gap-2 rounded-xl bg-surface-2 px-3 py-2.5 text-[12.5px] text-ink-2"><MoonIcon size={16} />Quiet 18:00 to 08:00</p>
          </div>
        </aside>}
      </div>
    </div>
  );
}
