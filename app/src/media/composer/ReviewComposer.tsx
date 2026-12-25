import { useMemo } from "react";
import type { DaemonClient } from "../../api/client";
import type { EmailDraft } from "../email/types";
import { useCaptureMediaAction } from "../serverSignIn";
import { button, PlatformMark } from "../parts";
import { ReleaseTile } from "../review/cards";
import { demoAsk } from "../review/fixtures";
import { pendingVersions, planOf, textOf, versionKey, type ReviewAction, type ReviewDispatch, type ReviewState } from "../review/state";
import type { ReviewStory, ReviewVersion } from "../review/types";
import { formatTime } from "../timeFormat";
import type { Platform } from "../types";
import { normalizeLink } from "../calendar/compose";
import { DEFAULT_RULES,linkFor, rulesOf, type Attached } from "./rules";
import { Composer } from "./Composer";
import { Byline } from "./chrome";
import { dueAt, joinLink, linkOf, localParts, splitLink, textFor,type AccountOption, type Drafted, type PostDoc } from "./doc";

/* The editor over one story of the morning review: a tab for each network's version, the words editable in place,
   and Approve for what is ready. Change picks when each network goes, from which account, or not at all, and the
   engine keeps it. A network's picture, video and title are its own: added, removed or written here for that network. */

/* A version's words and the link it ends with. A network that takes no link in its words keeps them as written. */
function splitFor(platform: Platform, text: string): { body: string; link: string } {
  return linkFor(rulesOf(DEFAULT_RULES, platform), "https://").length ? splitLink(text) : { body: text, link: "" };
}
const partsOf = (story: ReviewStory, version: ReviewVersion, state: ReviewState) => splitFor(version.platform, textOf(story, version, state));

function docOf(story: ReviewStory, state: ReviewState, accounts: AccountOption[]): PostDoc {
  const first = story.versions[0];
  return {
    text: partsOf(story, first, state).body,
    link: "",
    // every network keeps the version it was drafted with
    edits: Object.fromEntries(story.versions.map((v) => [v.platform, partsOf(story, v, state).body])) as Partial<Record<Platform, string>>,
    media: [],
    title: "",
    // what Media drafted each network with, kept as the engine holds it: a version never shows another's picture
    own: Object.fromEntries(story.versions.map((v) => {
      const plan = planOf(story, v, state);
      return [v.platform, { media: plan.media ?? [], title: plan.title ?? "", link: partsOf(story, v, state).link }];
    })),
    thread: [],
    // what Change decided before (this session's, else the engine's) is what it opens with
    targets: story.versions.map((v) => {
      const plan = planOf(story, v, state);
      const when = plan.at ? localParts(plan.at) : { date: "", time: v.time };
      // previewed under its own account's name
      const account = accounts.find((a) => a.id === plan.accountId) ?? accounts.find((a) => a.platform === v.platform);
      return { platform: v.platform, on: !plan.off, accountId: plan.accountId, handle: v.handle ?? undefined, name: account?.name, followers: account?.followers, ...when };
    }),
  };
}

const sameTime = (a?: string, b?: string) => (a ? new Date(a).getTime() : 0) === (b ? new Date(b).getTime() : 0);
const sameMedia = (a: Attached[] = [], b: Attached[] = []) =>
  a.length === b.length && a.every((m, i) => m.kind === b[i].kind && m.url === b[i].url && (m.alt ?? "") === (b[i].alt ?? "")
    && (m.width ?? 0) === (b[i].width ?? 0) && (m.height ?? 0) === (b[i].height ?? 0) && (m.seconds ?? 0) === (b[i].seconds ?? 0));

/* Runs the review's own decisions and says when they were kept: the promise fails where the review could not. */
const send = (dispatch: ReviewDispatch, actions: ReviewAction[], email?: EmailDraft) =>
  new Promise<void>((done, failed) => dispatch(actions, () => done(), () => failed(new Error("The review could not keep this.")), email));

export function StoryComposer({ client, story, accounts = [], index, total, state, dispatch, onBack, onNext, onAccounts, omissionNote, onDraftEmail, onEmailChanged }: {
  client?: DaemonClient | null;
  story: ReviewStory;
  accounts?: AccountOption[];
  omissionNote?: string;
  onAccounts?(): void;
  onDraftEmail?(story: ReviewStory, account: string): Promise<EmailDraft>;
  onEmailChanged?(story: ReviewStory, email: EmailDraft): void;
  index: number;
  total: number;
  state: ReviewState;
  dispatch: ReviewDispatch;
  onBack: () => void;
  onNext: () => void;
}) {
  const captureAction = useCaptureMediaAction(client);
  const initial = useMemo(() => docOf(story, state, accounts), []); // eslint-disable-line react-hooks/exhaustive-deps
  const pending = pendingVersions(story, state);
  const done = pending.length === 0;
  /* The versions still as Media drafted them: not saved by the person, here or in the engine. */
  const drafted: Drafted = Object.fromEntries(story.versions
    .filter((v) => !v.own && textOf(story, v, state) === v.text)
    .map((v) => { const { body, link } = splitFor(v.platform, v.text); return [v.platform, { text: body, link }]; }));
  /* Words changed from what the review holds, per version that can still be changed. */
  const targetOf = (doc: PostDoc, version: ReviewVersion) => doc.targets.find((t) => t.platform === version.platform);
  /* A version switched off in Change is not going anywhere, so what is written on it is left alone. */
  const going = (doc: PostDoc) => pending.filter((version) => targetOf(doc, version)?.on !== false);
  const edits = (doc: PostDoc): ReviewAction[] => going(doc).flatMap((version) => {
    // what would go out against what is held, so a held bare link is saved with its scheme
    const text = joinLink(textFor(doc, version.platform), linkOf(doc, version.platform));
    return text !== textOf(story, version, state) ? [{ type: "text" as const, story, version, text }] : [];
  });
  /* The engine checked the words as it sent them. Once any are saved, only its next review says they were checked;
     words still being written are not the checked ones either. */
  const notesFor = (doc: PostDoc) => {
    const checked = !state.unchecked?.[story.group ?? story.id] && story.versions.every((version) => {
      const sent = splitFor(version.platform, version.text);
      return textFor(doc, version.platform) === sent.body && linkOf(doc, version.platform) === sent.link;
    });
    return story.sources.filter((n) => checked || n.kind !== "check");
  };
  /* When, whether and from which account, for every version still waiting, where that differs from what is kept. */
  const plans = (doc: PostDoc): ReviewAction[] => pending.flatMap((version) => {
    const target = targetOf(doc, version);
    if (!target) return [];
    const kept = planOf(story, version, state);
    const at = target.date && target.time ? dueAt(target.date, target.time) : undefined;
    const off = !target.on;
    // the picture, video and title it goes with, where the person changed them
    const own = doc.own?.[version.platform];
    const media = own && !sameMedia(own.media, kept.media) ? own.media : undefined;
    const title = own && own.title !== (kept.title ?? "") ? own.title : undefined;
    if (sameTime(at, kept.at) && off === !!kept.off && target.accountId === kept.accountId && !media && title === undefined) return [];
    return [{ type: "plan" as const, story, version, at, off: off || undefined, accountId: target.accountId, media, title }];
  });
  const first = story.versions[0];
  // where the words came from, in the byline; what was read and checked is in its tooltip
  // the pages the story's title belongs to: the engine names its link; without one, those the drafts ended with
  const pages = new Set((story.link ? [story.link] : story.versions.map((v) => splitLink(v.text).link)).map(normalizeLink));
  const source = story.sources.find((n) => n.kind !== "check");
  const from = source ? source.title.replace(/^Your /, "your ") : story.title;
  const byline = (doc: PostDoc) => {
    const notes = notesFor(doc);
    const provenance = notes.map((n) => (n.detail ? `${n.title}: ${n.detail}` : n.title)).join("\n") || undefined;
    return <Byline story={story.title} from={from} detail={provenance} checked={notes.some((n) => n.kind === "check")} place={total > 1 ? `${index + 1} of ${total}` : ""} />;
  };
  // the engine gives no times until it has queued a post
  const times = story.versions.map((v) => v.time).filter(Boolean).map(formatTime);
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <Composer
        client={client}
        doc={initial}
        accounts={accounts.filter((a) => story.versions.some((v) => v.platform === a.platform))}
        connected={accounts.map((a) => a.platform)}
        onAccounts={onAccounts}
        brand={accounts.find((a) => a.name)?.name ?? "your brand"}
        mode="approve"
        email={story.email}
        onDraftEmail={onDraftEmail && story.id === (story.group ?? story.id) ? async (doc, account) => {
          const { canWrite, acceptReply } = captureAction();
          const changes = [...edits(doc), ...plans(doc)];
          if (changes.length) await send(dispatch, changes);
          if (!(await acceptReply())) return;
          if (!canWrite()) throw new Error("The email version could not be added.");
          return onDraftEmail(story, account);
        } : undefined}
        onEmailChanged={(email) => onEmailChanged?.(story, email)}
        backLabel="Today"
        onBack={onBack}
        byline={byline}
        linkTitle={(link) => (pages.has(link) ? story.title : undefined)}
        // without an engine (the demo) a made-up rewrite stands in
        ask={client ? undefined : demoAsk}
        statusNote={omissionNote}
        drafted={drafted}
        canAttach
        readOnly={done}
        savedStatus="draft"
        onSave={done ? undefined : async (doc) => { const changes = [...edits(doc), ...plans(doc)]; if (changes.length) await send(dispatch, changes); }}
        onPrimary={done ? undefined : async (doc, email) => {
          const { acceptReply } = captureAction();
          await send(dispatch, [
            ...edits(doc),
            ...plans(doc),
            // a network switched off in Change is skipped; a time picked there is the earliest the engine sends
            ...pending.map((version): ReviewAction => {
              const target = targetOf(doc, version);
              if (target && !target.on) return { type: "skip", story, version };
              return target?.date && target.time
                ? { type: "approve", story, version, at: dueAt(target.date, target.time) }
                : { type: "approve", story, version };
            }),
          ], email);
          if (await acceptReply()) onNext();
        }}
        skipLabel="Skip"
        onSkip={async () => {
          const { canWrite, acceptReply } = captureAction();
          if (story.email && (story.email.state === "awaiting_approval" || story.email.state === "embargoed") && client) {
            const skipped = await client.decideMediaEmail(story.email.id, story.email.revision, { action: "skip" });
            if (!(await acceptReply())) return;
            onEmailChanged?.(story, skipped);
          }
          if (!canWrite()) throw new Error("Couldn’t skip this story.");
          await send(dispatch, pending.map((version) => ({ type: "skip", story, version })));
          if (await acceptReply()) onNext();
        }}
        extra={story.tile ? () => <ReleaseTile tile={story.tile!} /> : undefined}
        whenText={times.length ? `Goes out ${times.join(", ")}` : "Encore picks the times"}
        below={done && (
              <div className="mt-5 flex items-center gap-3 px-1">
                <span className="flex flex-1 items-center gap-2 text-[15px] text-ink-2">
                  {story.versions.map((v) => <PlatformMark key={versionKey(v)} platform={v.platform} size={16} />)}
                  {state.skipped[story.id] && !state.approved[story.id] ? "Skipped" : "Approved"}
                </span>
                <button type="button" onClick={onNext} className={button}>
                  {index === total - 1 ? "Continue" : "Next story"}
                </button>
              </div>
        )}
        placeholder={first.text}
      />
    </div>
  );
}
