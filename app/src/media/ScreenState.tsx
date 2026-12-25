import { Component, createContext, useContext, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import type { DaemonClient } from "../api/client";
import { PageHeader } from "../components/PageHeader";
import { button, CARD, EMPTY, PAGE_HEAD } from "./parts";
import { isEncoreSignedOut, signInToMediaServer } from "./serverSignIn";

export type LoadFailure = { error: unknown };
export const EncoreSessionRenewed = createContext<(() => void) | undefined>(undefined);

/* What a Media screen shows in place of its content, so none is ever a blank canvas: loading, nothing to show, or a
   load that failed. */
export function ScreenState({ title, failure, loading, onAgain, client, onSignedIn = onAgain, lead, children }: {
  title: string; failure?: LoadFailure; loading?: boolean; onAgain?(): void; client?: DaemonClient | null;
  onSignedIn?(): void; lead?: ReactNode; children?: ReactNode;
}) {
  const signedOut = failure && isEncoreSignedOut(failure.error);
  const renew = useContext(EncoreSessionRenewed) ?? onSignedIn;
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>{lead}<PageHeader title={title} /></div>
      <div className="px-10 pt-2">
        <div data-empty data-screen-state role={failure ? "alert" : loading ? "status" : undefined} className={`${EMPTY} flex flex-wrap items-center gap-3`}>
          {signedOut && client && renew ? (
            <RenewSignIn key={title} client={client} onSignedIn={renew} />
          ) : (
            <>
              <p>{failure ? "This didn't load." : loading ? "Loading…" : children}</p>
              {failure && onAgain && <button type="button" className={button} onClick={onAgain}>Try again</button>}
            </>
          )}
        </div>
      </div>
    </div>
  );
}

function RenewSignIn({ client, onSignedIn }: {
  client: DaemonClient; onSignedIn(): void;
}) {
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
      const { session, enabled } = await signInToMediaServer(client, attempt.signal, {
        enable: true,
        onExchange: () => setPhase("saving"),
      });
      if (pending.current !== attempt || attempt.signal.aborted) return;
      if (session.connected && enabled) onSignedIn();
      else setPhase("failed");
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
