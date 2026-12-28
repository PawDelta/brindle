import { useEffect, useRef, useState } from "react";
import { CalendarView } from "./CalendarView";
import { DraftsView } from "./DraftsView";
import { CalendarComposer, docOf, inputOf } from "../composer/CalendarComposer";
import { Starters } from "../composer/Starters";
import { EmailPost } from "../email/EmailPost";
import { ScreenBoundary, ScreenState } from "../ScreenState";
import type { CalendarState } from "./state";

/* Calendar, Drafts and the composer use the same engine data as the sidebar. */

type Compose = { id?: string } | null;

export function CalendarArea({ view, calendar, visit, onAccounts }: {
  view: "calendar" | "drafts";
  calendar: CalendarState;
  visit: number;
  onAccounts?(): void;
}) {
  const [compose, setCompose] = useState<Compose>(null);
  // the sidebar's Calendar and Drafts are also the way back out of writing
  useEffect(() => setCompose(null), [view, visit]);
  const place = useRef("");
  place.current = `${view} ${visit}`;
  const { data } = calendar;
  if (!data) return <ScreenState title={view === "calendar" ? "Calendar" : "Drafts"} failure={calendar.failure}
    loading={!calendar.failure} client={calendar.client} onAgain={calendar.reload} />;
  const { posts } = data;
  const editing = compose?.id ? posts.find((p) => p.id === compose.id) : undefined;
  const close = () => setCompose((current) => current === compose ? null : current);
  return (
    <>
      <div className={compose ? "hidden" : "flex min-h-0 flex-1"}>
        {view === "calendar" ? (
          <CalendarView data={data} posts={posts} onOpen={(id) => setCompose({ id })} onWrite={() => setCompose({})} />
        ) : (
          <DraftsView posts={posts} onOpen={(id) => setCompose({ id })} onWrite={() => setCompose({})}
            starters={<Starters client={calendar.client} onDraft={async (text, sourceItemIds) => {
              // the screen the click came from: this callback is the one that render made
              const from = `${view} ${visit}`;
              const saved = await calendar.save(undefined, inputOf({ ...docOf(undefined, data.accounts ?? [], data.today), text, sourceItemIds }), "draft");
              // whatever the person opened while waiting stays open; the new draft is in the list
              if (place.current === from) setCompose((current) => current ?? { id: saved.id });
            }} />} />
        )}
      </div>
      {/* a post that fails to open goes back to the list it was opened from */}
      {compose && (
        <ScreenBoundary key={compose.id ?? "new"} resetKey={view} onBack={close}>
          {editing?.kind === "email" && calendar.client && (
            <EmailPost key={editing.id} client={calendar.client} id={editing.id} onClose={close} onChanged={calendar.reload} />
          )}
          {(!compose.id || (editing && editing.kind !== "email")) && (
            <CalendarComposer
              client={calendar.client}
              post={editing}
              today={data.today}
              accounts={data.accounts}
              onAccounts={onAccounts}
              onEmailChanged={calendar.reload}
              readOnly={!!editing && (editing.revision === undefined || editing.locked)}
              onSave={calendar.save}
              onDelete={calendar.remove}
              onDone={close}
            />
          )}
        </ScreenBoundary>
      )}
    </>
  );
}
