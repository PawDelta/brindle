import { useEffect, useRef, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { ScreenState, type LoadFailure } from "../ScreenState";
import { isEncoreSignedOut } from "../serverSignIn";
import { LIST, quiet, ROW_PAD, rowTone, SectionHead } from "../parts";
import { LaunchesView, type LaunchActions } from "./LaunchesPage";
import { LaunchView } from "./LaunchView";
import type { MadeLaunch } from "./made";
import { BackToInsights, ResultsView } from "./ResultsView";
import type { Answer, DigestState, StoredLaunch, StoredResults } from "./model";

type Load<T> = { client: DaemonClient; data: T } | { client: DaemonClient; failure: LoadFailure };

/* The engine's side of the launch page's actions. */
export function launchActions(client: DaemonClient): LaunchActions {
  return {
    create: (fields, origin) => client.createMediaLaunch({ ...fields, ...(origin ? { origin } : {}) }),
    update: (launch, fields, keepLines) => client.updateMediaLaunch(launch.id, launch.revision, { ...fields, ...(keepLines ? { keepLines } : {}) }),
    preview: (launch, launchAt) => client.previewMediaLaunchMove(launch.id, launchAt),
    end: (launch, choice) => client.endMediaLaunch(launch.id, launch.revision, choice),
    live: (launch) => client.mediaLaunchPageLive(launch.id),
    post: (launch, post, action) => client.mediaLaunchPost(launch.id, post.id, action, post.revision),
    move: (launch, post, at) => client.moveMediaLaunchPost(launch.id, post.id, at),
    tell: (sentence) => client.tellMediaLaunch(sentence),
  };
}

type Both = { made: MadeLaunch[]; held: StoredLaunch[] };

/* Launches: the ones the person made, and stories a source rule holds, which open in their own view. */
export function ConnectedLaunches({ client, focus, visit }: { client: DaemonClient; focus?: string; visit?: number }) {
  const [loaded, setLoaded] = useState<Load<Both>>();
  const [again, setAgain] = useState(0);
  const [heldOpen, setHeldOpen] = useState<{ id: string | null; visit?: number }>();
  useEffect(() => {
    let live = true;
    const made = client.mediaLaunches();
    const held = client.mediaHeldLaunches().catch((error) => isEncoreSignedOut(error) ? { failure: { error } } : undefined);
    Promise.all([made, held]).then(
      ([made, held]) => {
        if (!live) return;
        setLoaded(held && "failure" in held ? { client, failure: held.failure }
          : { client, data: { made: made.launches, held: held?.launches ?? [] } });
      },
      (error) => { if (live) setLoaded({ client, failure: { error } }); },
    );
    return () => { live = false; };
  }, [client, again]);
  if (loaded?.client !== client) return <ScreenState title="Launches" loading />;
  if ("failure" in loaded) return <ScreenState title="Launches" failure={loaded.failure} client={client}
    onAgain={() => { setLoaded(undefined); setAgain((n) => n + 1); }} />;
  const { made, held } = loaded.data;
  const heldFocus = held.find((l) => l.id === focus || l.posts.some((p) => p.id === focus));
  const openHeld = heldOpen && heldOpen.visit === visit ? heldOpen.id : heldFocus?.id;
  if (openHeld) return <ConnectedHeldLaunches client={client} focus={openHeld === heldFocus?.id ? focus : openHeld} visit={visit} only={openHeld}
    onBack={() => { setHeldOpen({ id: null, visit }); }} />;
  const mine = made.find((l) => l.id === focus || l.posts.some((p) => p.id === focus));
  const saved = (launch: MadeLaunch) => setLoaded((current) => current?.client === client && "data" in current
    ? { client, data: { ...current.data, made: current.data.made.some((l) => l.id === launch.id)
        ? current.data.made.map((l) => l.id === launch.id ? launch : l) : [...current.data.made, launch] } }
    : current);
  return <LaunchesView key={visit} launches={made} actions={launchActions(client)} onSaved={saved}
    start={mine && { open: mine.id, post: focus !== mine.id ? focus : undefined }}
    held={held.length > 0 && (
      <section aria-label="Held by a source rule" className="mt-s4">
        <div className="pb-2"><SectionHead count={held.length}>Held by a source rule</SectionHead></div>
        <ul className={LIST}>
          {held.map((launch) => (
            <li key={launch.id}>
              <button type="button" onClick={() => setHeldOpen({ id: launch.id, visit })}
                className={`flex w-full items-center gap-4 ${ROW_PAD} text-left ${rowTone(false)}`}>
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-medium leading-5">{launch.title}</span>
                  <span className="block truncate text-[13px] leading-[19px] text-ink-2">{launch.rule || launch.dateLabel}</span>
                </span>
                <span className="text-[13px] text-ink-3">{launch.posts.length} post{launch.posts.length === 1 ? "" : "s"}</span>
              </button>
            </li>
          ))}
        </ul>
      </section>
    )} />;
}

/* Stories a source rule holds until a release or a date: the hold, its posts and how each will look. */
export function ConnectedHeldLaunches({ client, focus, visit, only, onBack }: {
  client: DaemonClient; focus?: string; visit?: number; only?: string; onBack?(): void;
}) {
  const [loaded, setLoaded] = useState<Load<StoredLaunch[]>>();
  const [selection, setSelection] = useState<{ id: string; visit?: number }>();
  const [again, setAgain] = useState(0);
  useEffect(() => {
    let live = true;
    client.mediaHeldLaunches().then(
      ({ launches }) => { if (live) setLoaded({ client, data: launches }); },
      (error) => { if (live) setLoaded({ client, failure: { error } }); },
    );
    return () => { live = false; };
  }, [client, again]);
  if (loaded?.client !== client) return <ScreenState title="Launches" loading />;
  const launches = "data" in loaded ? loaded.data : [];
  const selected = launches.find((launch) => selection?.visit === visit && selection?.id === launch.id)
    ?? launches.find((launch) => launch.id === focus || launch.posts.some((post) => post.id === focus))
    ?? launches.find((launch) => launch.id === only)
    ?? launches[0];
  if (!selected) return "failure" in loaded
    ? <ScreenState title="Launches" failure={loaded.failure} client={client} onAgain={() => { setLoaded(undefined); setAgain((n) => n + 1); }} />
    : <ScreenState title="Launches">No launches yet.</ScreenState>;
  const update = async (action: Promise<StoredLaunch>) => {
    const changed = await action;
    setLoaded((current) => current?.client === client && "data" in current
      ? { client, data: current.data.map((launch) => launch.id === changed.id ? changed : launch) }
      : current);
  };
  return <LaunchView
    key={selected.id} data={selected} focus={focus} visit={visit}
    onCheck={() => update(client.checkMediaLaunch(selected.id))}
    onRelease={() => update(client.releaseMediaLaunch(selected.id))}
    picker={<>
      {onBack && <button type="button" className={quiet} onClick={onBack}>All launches</button>}
      {launches.length > 1 && (
      <select aria-label="Launch" className="h-[var(--m-h)] rounded-[var(--m-r-sm)] border border-line-strong bg-transparent px-3 text-sm text-ink" value={selected.id}onChange={(event) => setSelection({ id: event.target.value, visit })}>
        {launches.map((launch) => <option key={launch.id} value={launch.id}>{launch.title}</option>)}
      </select>
      )}
    </>}
  />;
}

export function ConnectedResults({ client, focus, initial, onBack }: {
  client: DaemonClient; focus?: string; initial?: "digest" | "receipts"; onBack?(): void;
}) {
  const [loaded, setLoaded] = useState<Load<StoredResults>>();
  const [failed, setFailed] = useState(false);
  const pending = useRef(false);
  const [again, setAgain] = useState(0);
  useEffect(() => {
    let live = true;
    client.mediaResults(undefined, focus).then(
      (data) => { if (live) setLoaded({ client, data }); },
      (error) => { if (live) setLoaded({ client, failure: { error } }); },
    );
    return () => { live = false; };
  }, [client, focus, again]);
  const lead = onBack && <BackToInsights onBack={onBack} />;
  if (loaded?.client !== client) return <ScreenState title="Everything that went out" lead={lead} loading />;
  if ("failure" in loaded) return (
    <ScreenState title="Everything that went out" lead={lead} failure={loaded.failure} client={client}
      onAgain={() => { setLoaded(undefined); setAgain((n) => n + 1); }} />
  );
  const { data } = loaded;
  const update = async (act: () => Promise<(fresh: StoredResults) => StoredResults>) => {
    if (pending.current) return;
    pending.current = true;
    setFailed(false);
    try {
      const apply = await act();
      setLoaded((current) => current?.client === client && "data" in current
        ? { client, data: apply(current.data) } : current);
    } catch {
      setFailed(true);
    } finally {
      pending.current = false;
    }
  };
  const saveDigest = (body: Partial<DigestState>) => {
    const week = data.digest?.week;
    if (!week) return;
    return update(async () => {
      const state = await client.saveMediaDigestState(week, body);
      return (fresh) => fresh.digest?.week === week
        ? { ...fresh, digest: { ...fresh.digest, ...state } } : fresh;
    });
  };
  const record = (id: string, answer: Answer, link: string) => update(async () => {
    const outcome = await client.reconcileMediaReceipt(id, answer, link || undefined);
    return (fresh) => ({
      ...fresh, receipts: { ...fresh.receipts, sends: fresh.receipts.sends.map((send) =>
        send.id === id ? { ...send, detail: outcome.state === send.state ? send.detail : "", ...outcome } : send) },
    });
  });
  return <ResultsView
    data={data} focus={focus} initial={initial} failed={failed} onBack={onBack}
    decision={data.digest?.decision} read={data.digest?.read}
    onRecord={record} onDecide={(decision) => void saveDigest({ decision })} onMarkRead={() => saveDigest({ read: true })}
  />;
}
