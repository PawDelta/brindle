import { useEffect, useRef, useState } from "react";
import type { DaemonClient } from "../../api/client";
import type { MediaCustomerInsightsDTO, MediaInsightPostDTO } from "../../api/schema";
import { DEFAULT_SLOTS } from "../calendar/compose";
import { addDays } from "../calendar/dates";
import type { CalendarState } from "../calendar/state";
import type { CalPost } from "../calendar/types";
import { CalendarComposer } from "../composer/CalendarComposer";
import { dueAt } from "../composer/doc";
import { ScreenState, type LoadFailure } from "../ScreenState";
import { INSIGHTS } from "./fixtures";
import { InsightsView } from "./InsightsView";
import { moreRequest } from "./words";

/* The Insights page against the engine, and the editor "Post more like this" opens over it. */

type Loaded = { client: DaemonClient; data: MediaCustomerInsightsDTO } | { client: DaemonClient; failure: LoadFailure };

export function InsightsArea({ client, calendar, visit, onWentOut, onAccounts }: {
  /* Without one (the demo) the made-up insights stand in, and a draft starts from the topic alone. */
  client?: DaemonClient;
  calendar?: CalendarState;
  visit?: number;
  onWentOut(): void;
  onAccounts?(): void;
}) {
  const [loaded, setLoaded] = useState<Loaded>();
  const [again, setAgain] = useState(0);
  const [drafting, setDrafting] = useState<string>();
  const [failed, setFailed] = useState(false);
  const [writing, setWriting] = useState<CalPost>();
  /* Each navigation (the sidebar's Insights again) leaves the editor, and an answer still on its way. */
  const turn = useRef(0);
  useEffect(() => {
    turn.current++;
    setWriting(undefined);
    setDrafting(undefined);
    setFailed(false);
    return () => { turn.current++; };
  }, [visit]);
  useEffect(() => {
    if (!client) return;
    let live = true;
    client.mediaInsights().then(
      (data) => { if (live) setLoaded({ client, data }); },
      (error) => { if (live) setLoaded({ client, failure: { error } }); },
    );
    return () => { live = false; };
  }, [client, again]);

  const more = async (post: MediaInsightPostDTO) => {
    const data = calendar?.data;
    if (!calendar || !data || drafting) return;
    const mine = turn.current;
    setDrafting(post.id);
    setFailed(false);
    /* Without an answer from Media the draft still opens, holding the topic to write from. */
    const written = (client && await client.askMediaComposer({ text: post.title, request: moreRequest(post), platform: post.platform })
      .then((answer) => answer.text.trim(), () => "")) || post.title;
    if (turn.current !== mine) return;
    const [text, ...thread] = post.format === "thread" ? written.split(/\n\s*\n/) : [written];
    const account = data.accounts?.find((a) => a.platform === post.platform);
    const date = addDays(data.today, 1);
    const time = DEFAULT_SLOTS.find((slot) => slot.platform === post.platform)?.time ?? "09:00";
    try {
      const kept = await calendar.save(undefined, {
        // no account for that network: the draft goes nowhere, rather than to the usual others
        text, link: "", thread, date, slots: account ? [{ accountId: account.id, dueAt: dueAt(date, time) }] : [],
        wants: post.format === "text" ? undefined : post.format,
      }, "draft");
      if (turn.current === mine) setWriting(kept);
    } catch {
      if (turn.current === mine) setFailed(true);
    } finally {
      if (turn.current === mine) setDrafting(undefined);
    }
  };

  if (writing && calendar?.data) {
    return (
      <CalendarComposer
        key={writing.id}
        client={client}
        post={writing}
        today={calendar.data.today}
        accounts={calendar.data.accounts}
        onAccounts={onAccounts}
        onSave={calendar.save}
        onDelete={calendar.remove}
        onDone={() => setWriting(undefined)}
      />
    );
  }
  const held = client && loaded?.client === client ? loaded : undefined;
  if (held && "failure" in held) {
    return <ScreenState title="Insights" failure={held.failure} client={client}
      onAgain={() => { setLoaded(undefined); setAgain((n) => n + 1); }} />;
  }
  const data = client ? held?.data : INSIGHTS;
  return data ? <InsightsView data={data} failed={failed} drafting={drafting} ready={!!calendar?.data} onMore={(post) => void more(post)} onWentOut={onWentOut} /> : <ScreenState title="Insights" loading />;
}
