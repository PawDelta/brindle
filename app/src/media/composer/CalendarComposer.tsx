import { useMemo, useRef, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { addDays } from "../calendar/dates";
import { DEFAULT_SLOTS, previewText, type PostInput } from "../calendar/compose";
import type { CalendarAccount, CalPost } from "../calendar/types";
import { ViewPost } from "../PostLinks";
import type { Platform } from "../types";
import { Composer, type ComposerProps } from "./Composer";
import { useCaptureMediaAction } from "../serverSignIn";
import { Starters } from "./Starters";
import { activeTargets, dueAt, localParts, textFor, type AccountOption, type PostDoc, type Target } from "./doc";

/* The editor over the Calendar's own routes: Write a post, a draft opened from Drafts, and a post opened from the
   Calendar. It keeps what the person writes through the same save the Calendar uses, so a post written here is the
   post the Calendar shows. */

function targetsOf(post: CalPost | undefined, accounts: CalendarAccount[], today: string): Target[] {
  const day = post?.plannedDate ?? post?.date ?? addDays(today, 1);
  // once it has gone out, the post is its own record: where and when, whether or not the account is still connected
  if (post?.status === "sent") {
    return post.slots.flatMap((s, i) => {
      if (s.platform === "email") return [];
      const account = accounts.find((a) => a.id === post.accountSlots?.[i]?.accountId);
      return [{ platform: s.platform, on: true, accountId: account?.id, handle: s.handle ?? account?.handle, name: account?.name, followers: account?.followers, date: s.date ?? post.date, time: s.time, state: s.state }];
    });
  }
  if (post?.accountSlots?.length) {
    return post.accountSlots.flatMap((slot, i) => {
      const account = accounts.find((a) => a.id === slot.accountId);
      if (!account) return [];
      const shown = post.slots[i];
      // Completed slots keep the actual time, including dry runs.
      const completed = shown?.state === "sent" || shown?.state === "previewed";
      const when = slot.dueAt && !completed ? localParts(slot.dueAt) : { date: shown?.date ?? day, time: shown?.time || DEFAULT_SLOTS.find((s) => s.platform === account.platform)?.time || "09:00" };
      return [{ platform: account.platform, on: true, accountId: account.id, handle: account.handle, name: account.name, followers: account.followers, ...when }];
    });
  }
  const starting = (account: CalendarAccount, on: boolean, time: string): Target =>
    ({ platform: account.platform, on, accountId: account.id, handle: account.handle, name: account.name, followers: account.followers, date: day, time });
  // a post the engine holds that the editor cannot reschedule keeps its networks and times as they are
  const held: Target[] = post
    ? post.slots.flatMap((s) => s.platform === "email" ? [] : [{ platform: s.platform, on: true, date: s.date ?? post.date, time: s.time || "09:00" }])
    : DEFAULT_SLOTS.flatMap(({ platform, time }) => {
      const account = accounts.find((a) => a.platform === platform);
      return account ? [starting(account, true, time)] : [];
    });
  const first = accounts[0];
  if (held.length || !first) return held;
  // where no connected network has a usual time, the first account still gives the post its day, so a network added
  // later has one too; a saved post that goes nowhere keeps it switched off
  return [starting(first, !post, "09:00")];
}

export function docOf(post: CalPost | undefined, accounts: CalendarAccount[], today: string): PostDoc {
  return {
    text: post ? previewText(post.text, post.openings, post.opening, post.customOpening) : "",
    link: post?.link ?? "",
    edits: { ...(post?.edits ?? {}) },
    media: post?.media ?? [],
    title: post?.postTitle ?? "",
    // a thread still to be written opens with its second post empty
    thread: post?.thread ?? (post?.wants === "thread" ? [""] : []),
    wants: post?.wants,
    sourceItemIds: post?.sourceItemIds, sourceRules: post?.sourceRules,
    targets: targetsOf(post, accounts, today),
  };
}

/* What the Calendar's save takes: the words per network, where and when. */
export function inputOf(doc: PostDoc): PostInput {
  const on = activeTargets(doc);
  const slots = on.flatMap((t) => (t.accountId ? [{ accountId: t.accountId, dueAt: dueAt(t.date, t.time) }] : []));
  const first = [...on].sort((a, b) => `${a.date}T${a.time}`.localeCompare(`${b.date}T${b.time}`))[0];
  const edits: Partial<Record<Platform, string>> = {};
  for (const [p, v] of Object.entries(doc.edits)) if (v !== undefined && v !== doc.text) edits[p as Platform] = v;
  return {
    text: doc.text, link: doc.link, edits, media: doc.media, postTitle: doc.title, thread: doc.thread.filter((part) => part.trim()), wants: doc.wants,
    sourceItemIds: doc.sourceItemIds, sourceRules: doc.sourceRules, slots, date: first?.date,
    fallback: on.map((t) => textFor(doc, t.platform)).find((t) => t.trim()),
  };
}

const asOption = (a: CalendarAccount): AccountOption => ({ id: a.id, platform: a.platform, handle: a.handle, name: a.name, followers: a.followers });

export function CalendarComposer({ client, post, today, accounts = [], readOnly, measureMedia, onSave, onDelete, onDone, onAccounts, onEmailChanged }: {
  client?: DaemonClient | null;
  /* How a picture or video is measured; the browser's by default. */
  measureMedia?: ComposerProps["measureMedia"];
  /* Opens Accounts, to connect another network. */
  onAccounts?(): void;
  onEmailChanged?(): void;
  post?: CalPost;
  today: string;
  accounts?: CalendarAccount[];
  readOnly?: boolean;
  onSave(existing: CalPost | undefined, input: PostInput, status: "draft" | "scheduled"): Promise<CalPost>;
  onDelete?(post: CalPost): Promise<void>;
  /* Scheduling, discarding or leaving is the end of writing: the shell goes back to the list the person came from. */
  onDone(): void;
}) {
  // keep the post's revision for the next save, and reflect its current status while the editor stays open
  const kept = useRef(post);
  const captureAction = useCaptureMediaAction(client);
  const [scheduled, setScheduled] = useState(post?.status === "scheduled");
  const initial = useMemo(() => docOf(post, accounts, today), []); // eslint-disable-line react-hooks/exhaustive-deps
  const brand = accounts.find((a) => a.name)?.name ?? "your brand";
  const locked = readOnly || kept.current?.status === "sent";
  // only the person's own saves carry a revision: a post without one is Media's draft, unless they saved its words
  const drafted = useMemo(() => post && post.revision === undefined && !post.own
    ? Object.fromEntries(initial.targets.map((t) => [t.platform, { text: textFor(initial, t.platform), link: initial.link }]))
    : undefined, []); // eslint-disable-line react-hooks/exhaustive-deps
  const keep = async (doc: PostDoc) => {
    const { acceptReply } = captureAction();
    const status = kept.current?.status === "scheduled" ? "scheduled" : "draft";
    const saved = await onSave(kept.current, inputOf(doc), status);
    if (!(await acceptReply())) return;
    kept.current = saved;
    setScheduled(saved.status === "scheduled");
    return saved.email;
  };
  const exists = kept.current?.revision !== undefined;
  const remove = async () => {
    const { acceptReply } = captureAction();
    if (kept.current && kept.current.revision !== undefined && onDelete) await onDelete(kept.current);
    if (await acceptReply()) onDone();
  };
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <Composer
        client={client}
        doc={initial}
        drafted={drafted}
        accounts={accounts.map(asOption)}
        brand={brand}
        mode="schedule"
        backLabel={post?.status === "scheduled" || post?.status === "sent" ? "Calendar" : post ? "Drafts" : "Back"}
        onBack={onDone}
        links={<ViewPost of={post?.slots ?? []} />}
        sent={kept.current?.status === "sent"}
        readOnly={locked}
        email={post?.email}
        onEmailChanged={(email) => {
          const current = kept.current;
          if (email.state === "skipped" && current?.status === "scheduled" && current.slots.every((slot) => slot.platform === "email")) {
            kept.current = { ...current, status: "draft", slots: [], email: undefined };
            setScheduled(false);
          }
          onEmailChanged?.();
        }}
        onDraftEmail={client && !locked ? async (doc, account) => {
          const { acceptReply } = captureAction();
          await keep(doc);
          if (!(await acceptReply())) return;
          const saved = kept.current;
          if (saved?.revision === undefined) throw new Error("The post could not be saved.");
          return client.draftMediaEmailVersion("post", account, saved.id, saved.revision);
        } : undefined}
        savedStatus={scheduled ? "scheduled" : "draft"}
        onSave={locked ? undefined : keep}
        onPrimary={locked ? undefined : async (doc, email) => {
          const { acceptReply } = captureAction();
          const saved = await onSave(kept.current, {
            ...inputOf(doc), email: email && { id: email.id, revision: email.revision },
          }, "scheduled");
          if (!(await acceptReply())) return;
          kept.current = saved;
          onDone();
        }}
        skipLabel={locked ? undefined : scheduled ? "Skip" : "Discard"}
        onSkip={remove}
        menu={{
          onDuplicate: locked ? undefined : async (doc) => { await onSave(undefined, inputOf(doc), "draft"); },
          onDelete: !locked && exists && !scheduled ? remove : undefined,
        }}
        placeholder="What do you want to say?"
        measureMedia={measureMedia}
        onAccounts={onAccounts}
        starters={(fill) => <Starters client={client} onDraft={fill} />}
      />
    </div>
  );
}
