import { Component, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import type { DaemonClient } from "../api/client";
import { PageHeader } from "../components/PageHeader";
import { useMediaStoreChanging, useMediaStoreUnconfirmed } from "./enabled";
import { button, CARD, EMPTY, PAGE_HEAD } from "./parts";
import { isEncoreSignedOut, signInToMediaServer, syncMediaStore } from "./serverSignIn";

export type LoadFailure = { error: unknown };

export function MediaStoreBoundary({ client, title, progress, children }: {
  client?: DaemonClient | null; title?: string; progress?: ReactNode; children: ReactNode;
}) {
  const changing = useMediaStoreChanging(client);
  const unconfirmed = useMediaStoreUnconfirmed(client);
  const message = "Updating your Encore connection…";
  return <>
    {changing && (title
      ? <ScreenState title={title} loading={!unconfirmed} lead={progress}>
          {unconfirmed && client ? <StoreUnconfirmed client={client} /> : message}
        </ScreenState>
      : unconfirmed && client ? <div className="px-s2 py-2 text-sm"><StoreUnconfirmed client={client} /></div>
      : <p role="status" className="px-s2 py-2 text-sm text-ink-3">{message}</p>)}
    {/* Preserve unsaved edits if the connection change fails. */}
    <div className={changing ? "hidden" : "contents"} hidden={changing} inert={changing}>{children}</div>
  </>;
}

/* The daemon couldn't say which store a failed connection change left it with. Writes wait until it does. */
export function StoreUnconfirmed({ client }: { client: DaemonClient }) {
  const [asking, setAsking] = useState(false);
  return (
    <div role="alert" data-store-unconfirmed className="flex flex-wrap items-center gap-3">
      <span>Couldn't confirm your Encore connection.</span>
      <button type="button" className={button} disabled={asking} onClick={() => {
        setAsking(true);
        void syncMediaStore(client).finally(() => setAsking(false));
      }}>Try again</button>
    </div>
  );
}

/* What a Media screen shows in place of its content, so none is ever a blank canvas: loading, nothing to show, or a
   load that failed. */
export function ScreenState({ title, failure, loading, onAgain, client, lead, children }: {
  title: string; failure?: LoadFailure; loading?: boolean; onAgain?(): void; client?: DaemonClient | null;
  lead?: ReactNode; children?: ReactNode;
}) {
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>{lead}<PageHeader title={title} /></div>
      <div className="px-10 pt-2">
        <LoadNotice key={title} failure={failure} loading={loading} onAgain={onAgain} client={client}>{children}</LoadNotice>
      </div>
    </div>
  );
}

/* The box itself, for a screen that keeps its own controls around it. */
export function LoadNotice({ failure, loading, onAgain, client, children }: {
  failure?: LoadFailure; loading?: boolean; onAgain?(): void; client?: DaemonClient | null; children?: ReactNode;
}) {
  const signedOut = failure && isEncoreSignedOut(failure.error);
  return (
    <div data-empty data-screen-state role={failure ? "alert" : loading ? "status" : undefined} className={`${EMPTY} flex flex-wrap items-center gap-3`}>
      {signedOut && client ? (
        <RenewSignIn client={client} />
      ) : (
        <>
          <div>{failure ? "This didn't load." : children ?? (loading ? "Loading…" : undefined)}</div>
          {failure && onAgain && <button type="button" className={button} onClick={onAgain}>Try again</button>}
        </>
      )}
    </div>
  );
}

function RenewSignIn({ client }: { client: DaemonClient }) {
  const pending = useRef<AbortController | null>(null);
  const [phase, setPhase] = useState<"waiting" | "saving" | "failed">();
  useLayoutEffect(() => {
    setPhase(undefined);
    return () => {
      pending.current?.abort();
      pending.current = null;
    };
  }, [client]);

  const signIn = async () => {
    if (pending.current) return;
    const attempt = new AbortController();
    pending.current = attempt;
    setPhase("waiting");
    try {
      const { session } = await signInToMediaServer(client, attempt.signal, {
        onExchange: () => setPhase("saving"),
      });
      if (pending.current !== attempt || attempt.signal.aborted) return;
      if (!session.connected) setPhase("failed");
    } catch {
      if (pending.current === attempt && !attempt.signal.aborted) setPhase("failed");
    } finally {
      if (pending.current === attempt) {
        pending.current = null;
        setPhase((current) => current === "failed" ? current : undefined);
      }
    }
  };

  return <>
    <p>Your Encore sign-in expired.</p>
    {phase === "waiting" ? (
      <>
        <p>Finish signing in in your browser.</p>
        <button key="cancel" type="button" className={button} onClick={() => pending.current?.abort()}>Cancel</button>
      </>
    ) : phase === "saving" ? <p>Saving your Encore sign-in…</p> : (
      <>
        {phase === "failed" && <p>Couldn't sign in to Encore.</p>}
        <button key="sign-in" type="button" className={button} onClick={() => void signIn()}>Sign in to Encore</button>
      </>
    )}
  </>;
}

/* One screen failing to draw keeps the sidebar and the rest of Media. Going anywhere else (`resetKey`) clears it. */
export class ScreenBoundary extends Component<{ resetKey: string; onBack(): void; children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  componentDidUpdate(before: { resetKey: string }) {
    if (before.resetKey !== this.props.resetKey && this.state.failed) this.setState({ failed: false });
  }
  render() {
    if (!this.state.failed) return this.props.children;
    const again = () => this.setState({ failed: false });
    return (
      <div className="flex min-w-0 flex-1 items-start justify-center px-10 pt-8">
        <div role="alert" className={`${CARD} w-full max-w-[680px] px-6 py-5`}>
          <h1 className="text-base font-semibold">This didn't open</h1>
          <div className="mt-s2 flex gap-s1">
            <button type="button" className={button} onClick={again}>Try again</button>
            <button type="button" className={button} onClick={() => { again(); this.props.onBack(); }}>Back</button>
          </div>
        </div>
      </div>
    );
  }
}
