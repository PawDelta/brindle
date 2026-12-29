import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { CalendarView } from "./CalendarView";
import { DraftsView } from "./DraftsView";
import { CalendarComposer, docOf, inputOf } from "../composer/CalendarComposer";
import { EmailPost } from "../email/EmailPost";
import { ScreenBoundary, ScreenState } from "../ScreenState";
import { mediaSessionRevision } from "../serverSignIn";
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
  const destination = useRef<object | null>(null);
  useLayoutEffect(() => {
    destination.current = {};
    return () => { destination.current = null; };
  }, [view, visit, calendar.client]);
  const open = (id?: string) => {
    destination.current = {};
    setCompose({ id });
  };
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
          <CalendarView data={data} posts={posts} onOpen={open} onWrite={() => open()} />
        ) : (
          <DraftsView posts={posts} onOpen={open} onWrite={() => open()}
            client={calendar.client} onChanged={calendar.reload} onDraft={async (generate) => {
              const target = destination.current;
              const revision = mediaSessionRevision(calendar.client);
              const draft = await generate();
              const saved = await calendar.save(undefined, { ...inputOf({ ...docOf(undefined, data.accounts ?? [], data.today), ...draft }), unposted: true }, "draft");
              if (target && destination.current === target && revision === mediaSessionRevision(calendar.client)) open(saved.id);
            }} />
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
