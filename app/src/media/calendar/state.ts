import { useEffect, useMemo, useState } from "react";
import type { DaemonClient } from "../../api/client";
import type { LoadFailure } from "../ScreenState";
import { isEncoreSignedOut } from "../serverSignIn";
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
  const [loaded, setLoaded] = useState<{ client: DaemonClient; data: CalendarData } | null>(null);
  const [failed, setFailed] = useState<{ client: DaemonClient; failure: LoadFailure }>();
  const [reads, setReads] = useState(0);
  const version = useMemo(() => ({ writes: 0 }), [client]);
  const data = loaded?.client === client ? loaded.data : null;
  useEffect(() => {
    if (!client || !active) return;
    let current = true;
    const before = version.writes;
    setFailed(undefined);
    client.mediaCalendar().then((next) => {
      if (current && before === version.writes) setLoaded({ client, data: next });
    }, (error) => {
      if (!current || before !== version.writes) return;
      if (isEncoreSignedOut(error)) setLoaded(null);
      setFailed({ client, failure: { error } });
    });
    return () => { current = false; };
  }, [client, active, visit, version, reads]);

  const update = (edit: (posts: CalPost[]) => CalPost[]) => {
    version.writes++;
    setLoaded((current) => current && current.client === client
      ? { client: current.client, data: { ...current.data, posts: edit(current.data.posts) } }
      : current);
  };

  return {
    client, data, failure: failed?.client === client ? failed.failure : undefined,
    reload: () => setReads((n) => n + 1),
    async save(existing, input, status) {
      if (!client || !data || (existing && existing.revision === undefined)) throw new Error("Calendar is unavailable");
      const date = input.date ?? existing?.plannedDate ?? existing?.date ?? addDays(data.today, 1);
      const slots = input.slots ?? (existing?.accountSlots?.length ? existing.accountSlots : defaultSlots(data, date));
      const link = normalizeLink(input.link);
      const kept = await client.saveMediaCalendarDraft({
        text: input.text, date, status, slots, link,
        opening: input.opening, customOpening: input.customOpening, openings: input.opening === undefined ? undefined : existing?.openings,
        edits: input.edits, media: input.media, postTitle: input.postTitle, thread: input.thread, wants: input.wants,
        email: input.email,
      }, existing?.revision === undefined ? undefined : { id: existing.id, revision: existing.revision });
      update((posts) => [...posts.filter((p) => p.id !== kept.id), kept]);
      if (kept.email) setReads((n) => n + 1);
      return kept;
    },
    async remove(post) {
      if (!client || post.revision === undefined) throw new Error("Calendar is unavailable");
      const { removed } = await client.deleteMediaCalendarDraft(post.id, post.revision);
      update((posts) => posts.filter((p) => p.id !== removed));
    },
  };
}
