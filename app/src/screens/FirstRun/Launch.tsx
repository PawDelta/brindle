/* Before the app: find the daemon (the shell starts it when none runs). An
   engine still starting (its first start can take a while) is waited for,
   behind the logo and loading bar. When
   it can't be found or started, FirstRun offers setup or recovery according
   to whether this build can use a separately installed engine. */

import { useEffect, useState, type ReactNode } from "react";
import { connectOnceStarted } from "../../api/engine";
import { usePtyViews } from "../../api/ptyView";
import type { Setup } from "../../api/setup";
import { Starting } from "../Onboarding/Starting";
import { EngineRecovery, FirstRun } from "./FirstRun";

type State = { kind: "connecting" } | { kind: "setup"; reason: string; canInstall: boolean } | { kind: "ready" };

export function Launch({ setup, children }: { setup: Setup; /* The app, once the daemon runs. */ children: () => ReactNode }) {
  const [state, setState] = useState<State>({ kind: "connecting" });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let live = true;
    connectOnceStarted(setup.connect, () => live).then(
      () => live && setState({ kind: "ready" }),
      async (e) => {
        if (!live) return;
        const canInstall = await setup.canInstall().catch(() => false);
        if (live) setState({ kind: "setup", reason: e instanceof Error ? e.message : String(e), canInstall });
      },
    );
    return () => {
      live = false;
    };
  }, [setup, attempt]);

  // Ready (a first run may just have installed tmux): the pane view asks the shell again.
  const views = usePtyViews();
  const ready = state.kind === "ready";
  const recheck = views?.recheck;
  useEffect(() => {
    if (ready) recheck?.();
  }, [ready, recheck]);

  if (state.kind === "ready") return children();
  if (state.kind === "setup") {
    if (state.canInstall) return <FirstRun setup={setup} reason={state.reason} onReady={() => setState({ kind: "ready" })} />;
    return (
      <EngineRecovery
        reason={state.reason}
        onStart={() => {
          setState({ kind: "connecting" });
          setAttempt((previous) => previous + 1);
        }}
      />
    );
  }
  // The first launch's own first screen (screens/Onboarding): the app's gate shows it on while it asks the engine.
  return <Starting />;
}
