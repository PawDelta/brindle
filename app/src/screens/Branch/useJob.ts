/* Follows one long action: the route answers a job id at once, then
   job.progress lines and finally job.done or job.failed (payload.job = that
   id) arrive on the event stream, which the store keeps in `recent`. */

import { useContext, useEffect, useRef, useState } from "react";
import type { Job } from "../../api/client";
import type { BusEvent } from "../../api/events";
import { StoreContext } from "../../store/useStore";

export interface JobState {
  label: string;
  status: "starting" | "running" | "done" | "failed";
  id?: string;
  progress: string[];
  /* job.done's payload.result, or the failure's message. */
  result?: unknown;
  error?: string;
  /* The engine's error code on a failure ("developer_tools_missing", ...). */
  code?: string;
}

const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

export function useJob() {
  const store = useContext(StoreContext);
  if (!store) throw new Error("useJob needs a <StoreContext.Provider>");
  const [job, setJob] = useState<JobState | null>(null);
  const mounted = useRef(true);
  const unmountCleanups = useRef(new Set<() => void>());
  const latestInvocation = useRef(0);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      for (const cleanup of [...unmountCleanups.current]) cleanup();
    };
  }, []);

  const start = async (label: string, run: () => Promise<Job>, done?: (result: unknown) => void) => {
    const invocation = ++latestInvocation.current;
    let seen = store.getState().lastEventId;
    let started: Job | undefined;
    let requestPending = true;
    let terminal = false;
    let completed = false;
    const held: BusEvent[] = [];
    let unsubscribe = () => {};

    const cleanup = () => {
      if (terminal) return;
      terminal = true;
      unsubscribe();
      unmountCleanups.current.delete(cleanupOnUnmount);
    };

    const cleanupOnUnmount = () => {
      if (!requestPending && !started?.onCompleted) cleanup();
    };

    const apply = (event: BusEvent) => {
      if (terminal || !started || event.payload.job !== started.job) return;
      const jobId = started.job;
      if (event.kind === "job.progress") {
        const line = typeof event.payload.text === "string" ? event.payload.text : typeof event.payload.url === "string" ? event.payload.url : typeof event.payload.line === "string" ? event.payload.line : null;
        if (line && mounted.current) setJob((current) => (current && current.id === jobId ? { ...current, progress: [...current.progress, line] } : current));
      } else if (event.kind === "job.done") {
        if (mounted.current) {
          setJob((current) => (current && current.id === jobId ? { ...current, status: "done", result: event.payload.result } : current));
        }
        cleanup();
        if (!completed) {
          completed = true;
          started.onCompleted?.();
        }
        // A cleared or replaced job's follow-up no longer applies.
        if (mounted.current && invocation === latestInvocation.current) done?.(event.payload.result);
      } else if (event.kind === "job.failed") {
        if (mounted.current) {
          const err = event.payload.error as { message?: string; code?: string } | undefined;
          setJob((current) => (current && current.id === jobId ? { ...current, status: "failed", error: err?.message ?? "the job failed", code: err?.code } : current));
        }
        cleanup();
      }
    };

    const collect = () => {
      const fresh = store.getState().recent.filter((event) => event.id > seen);
      if (fresh.length === 0) return;
      seen = fresh.at(-1)!.id;
      for (const event of fresh) {
        if (!event.kind.startsWith("job.") || typeof event.payload.job !== "string") continue;
        if (started) apply(event);
        else held.push(event);
      }
    };

    unsubscribe = store.subscribe(collect);
    unmountCleanups.current.add(cleanupOnUnmount);
    if (mounted.current) setJob({ label, status: "starting", progress: [] });
    let response: Job;
    try {
      collect();
      response = await run();
    } catch (e) {
      requestPending = false;
      cleanup();
      if (mounted.current && invocation === latestInvocation.current) {
        setJob({ label, status: "failed", progress: [], error: message(e), code: (e as { code?: string }).code });
      }
      return;
    }

    collect();
    started = response;
    requestPending = false;
    if (mounted.current && invocation === latestInvocation.current) {
      setJob({ label, status: "running", id: started.job, progress: [] });
    }
    for (const event of held) {
      if (terminal) break;
      apply(event);
    }
    if (!mounted.current && !started.onCompleted) cleanup();
  };

  const busy = job?.status === "starting" || job?.status === "running";
  return { job, busy, start, clear: () => { latestInvocation.current++; setJob(null); } };
}
