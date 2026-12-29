import { useEffect, useMemo, useState } from "react";
import type { DaemonClient } from "../../api/client";
import type { LoadFailure } from "../ScreenState";
import { mediaStoreChanging, useMediaStoreChanging } from "../enabled";
import { isEncoreSignedOut, mediaSessionRevision, useMediaSessionRevision } from "../serverSignIn";
import { DEFAULT_SLOTS, normalizeLink, type PostInput } from "./compose";
import { addDays } from "./dates";
import type { CalendarData, CalPost } from "./types";

export interface CalendarState {
  /* The engine the editor reads rules from and asks for changes. */
  client?: DaemonClient | null;
  data: CalendarData | null;
  failure?: LoadFailure;
  save(existing: CalPost | undefined, input: PostInput, status: "draft" | "scheduled"): Promise<CalPost>;
  remove(post: CalPost): Promise<void>;
  /* Reads the calendar again, for a change made outside it (an email approved from its own editor). */
  reload?(): void;
}

function defaultSlots(data: CalendarData, day: string) {
  return DEFAULT_SLOTS.flatMap(({ platform, time }) => {
    const account = data.accounts?.find((a) => a.platform === platform);
    return account ? [{ accountId: account.id, dueAt: new Date(`${day}T${time}`).toISOString() }] : [];
  });
}

export function useCalendar(client: DaemonClient | null, active: boolean, visit = 0): CalendarState {
  const revision = useMediaSessionRevision(client);
  const changing = useMediaStoreChanging(client);
  const [loaded, setLoaded] = useState<{ client: DaemonClient; revision: number; data: CalendarData } | null>(null);
  const [failed, setFailed] = useState<{ client: DaemonClient; revision: number; failure: LoadFailure }>();
  const [reads, setReads] = useState(0);
  const version = useMemo(() => ({ writes: 0 }), [client, revision]);
  const data = loaded?.client === client && loaded.revision === revision ? loaded.data : null;
  useEffect(() => {
    if (!client || !active || changing) return;
    let current = true;
    const before = version.writes;
    const latest = () => current && !mediaStoreChanging(client) && before === version.writes && revision === mediaSessionRevision(client);
    setFailed(undefined);
    client.mediaCalendar().then((next) => {
      if (latest()) setLoaded({ client, revision, data: next });
    }, (error) => {
      if (!latest()) return;
      if (isEncoreSignedOut(error)) setLoaded(null);
      setFailed({ client, revision, failure: { error } });
    });
    return () => { current = false; };
  }, [client, active, changing, visit, version, reads, revision]);

  const update = (edit: (posts: CalPost[]) => CalPost[]) => {
    version.writes++;
    setLoaded((current) => current && current.client === client && current.revision === revision
      ? { ...current, data: { ...current.data, posts: edit(current.data.posts) } }
      : current);
  };

  return {
    client, data, failure: failed?.client === client && failed.revision === revision ? failed.failure : undefined,
    reload: () => setReads((n) => n + 1),
    async save(existing, input, status) {
      if (!client || !data || revision !== mediaSessionRevision(client) ||
          (existing && existing.revision === undefined)) throw new Error("Calendar is unavailable");
      const date = input.date ?? existing?.plannedDate ?? existing?.date ?? addDays(data.today, 1);
      const slots = input.slots ?? (existing?.accountSlots?.length ? existing.accountSlots : defaultSlots(data, date));
      const link = normalizeLink(input.link);
      const kept = await client.saveMediaCalendarDraft({
        text: input.text, date, status, slots, link,
        opening: input.opening, customOpening: input.customOpening, openings: input.opening === undefined ? undefined : existing?.openings,
        edits: input.edits, media: input.media, postTitle: input.postTitle, thread: input.thread, wants: input.wants,
        sourceItemIds: input.sourceItemIds, sourceRules: input.sourceRules, unposted: input.unposted, email: input.email,
      }, existing?.revision === undefined ? undefined : { id: existing.id, revision: existing.revision });
      if (revision === mediaSessionRevision(client)) {
        update((posts) => [...posts.filter((p) => p.id !== kept.id), kept]);
        if (kept.email) setReads((n) => n + 1);
      }
      return kept;
    },
    async remove(post) {
      if (!client || revision !== mediaSessionRevision(client) || post.revision === undefined) throw new Error("Calendar is unavailable");
      const { removed } = await client.deleteMediaCalendarDraft(post.id, post.revision);
      if (revision === mediaSessionRevision(client)) update((posts) => posts.filter((p) => p.id !== removed));
    },
  };
}
