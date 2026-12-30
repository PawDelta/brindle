import { useEffect, useRef, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import type { SourceDraft } from "../calendar/types";
import { KindIcon } from "../SourcesView";
import { button, LIST } from "../parts";
import type { MediaSource } from "../types";

/* "Or start from something you already have": the sources Media reads, each one a way to begin a post. Draft with
   Media asks the engine for a first version from that source and hands the words to the editor. */
export function Starters({ client, onDraft }: { client?: DaemonClient | null; onDraft(draft: SourceDraft): void | Promise<void> }) {
  const [sources, setSources] = useState<MediaSource[]>([]);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");

  /* Gone as soon as the list is: an answer that comes after is not applied. */
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);

  useEffect(() => {
    if (!client) return;
    let current = true;
    client.mediaSources().then((data) => { if (current) setSources(data.sources.slice(0, 3)); }, () => {});
    return () => { current = false; };
  }, [client]);

  if (!client || sources.length === 0) return null;

  const draft = async (source: MediaSource) => {
    setBusy(source.id);
    setError("");
    try {
      const answer = await client.draftFromMediaSource(source.id);
      if (!alive.current) return;
      if (answer.text.trim()) await onDraft(answer);
      else setError("Encore could not draft from that one. Try another, or write it yourself.");
    } catch (e) {
      /* A refusal says why (the source's rule, say); anything else gets the plain line. */
      const why = e instanceof DaemonError && e.status === 409 ? e.message : "";
      if (alive.current) setError(why || "Encore could not draft from that one. Try another, or write it yourself.");
    } finally {
      if (alive.current) setBusy("");
    }
  };

  return (
    <section aria-label="Start from something you already have" className="mt-10 px-1">
      <h2 className="text-[13px] font-semibold leading-5 text-ink-3">Or start from something you already have</h2>
      <ul className={`${LIST} mt-2`}>
        {sources.map((source) => (
          <li key={source.id} className="flex items-center gap-3 py-3">
            <KindIcon kind={source.kind} size={16} />
            <span className="min-w-0 flex-1">
              <span className="block truncate text-sm font-medium leading-5 text-ink">{source.name}</span>
              <span className="block truncate text-[13px] leading-5 text-ink-2">{source.detail}</span>
            </span>
            <button
              type="button"
              disabled={busy !== ""}
              aria-label={`Draft with Encore from ${source.name}`}
              onClick={() => void draft(source)}
              className={button}
            >
              Draft with Encore
            </button>
          </li>
        ))}
      </ul>
      {error && <p role="alert" className="mt-2 text-sm text-fail">{error}</p>}
    </section>
  );
}
