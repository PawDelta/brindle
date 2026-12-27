/* The calm empty state, and the New session composer: where the app lands
   with no session to show, and where "New session" goes. With no project
   yet, the first run's hero instead (FirstRun: the practice run first, then
   open a folder or clone). Otherwise one composer: what brindle should work
   on, a toolbar under it with the project chip (its menu: the projects with
   their running and paused counts, then Open a folder… and Clone a
   repository…), the Session runs on chip (In its own terminal: the
   signed-in CLIs; In brindle: the models brindle runs itself on a key, a
   cloud account or a local model, started with provider "native"; each
   row says what pays; then Add a model or a CLI…; with nothing set up,
   Finish setting up stands in the composer's place),
   Options (session name and branch, opening inside the composer), Attach
   files (dropped anywhere on the window or pasted too) and
   Send ⌘↵ (SendButton); the practice run's row at the foot. With a session
   already running (or paused) in the repo, Send starts on a new branch in
   its own worktree at once, without asking; the
   chevron inside Send offers pausing it instead, or opening (resuming) a
   session there; a start the engine refuses
   with 409 {preflight} (the CLI needs a sign-in, a key, a trust or a
   consent first) shows the engine's items as native UI (Preflight) and
   starts again once they are settled. Started, the app opens the new
   session's provider session. A project is added as the first launch adds
   one (components/ProjectPicker, its rows: open a folder, or clone a
   repository): in the first run's hero while there is none, and from the
   project menu after. */

import { useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { DaemonError, type DaemonClient, type NativeLead, type Repo, type StartSession } from "../../api/client";
import type { PickFolder } from "../../api/open";
import type { SessionDTO } from "../../api/schema";
import { ChipMenu, SEPARATOR } from "../../components/ChipMenu";
import { BranchIcon, FolderIcon, LinkIcon, PaperclipIcon, PlusIcon, SlidersIcon } from "../../components/icons";
import { LoadingButton } from "../../components/LoadingButton";
import { Preflight } from "../../components/Preflight";
import { ProjectPicker } from "../../components/ProjectPicker";
import { pickerOrder, useDefaultRepo } from "../../components/RepoSelect";
import { StateMark } from "../../components/StateMark";
import { button, card, field, h2, label, lede, main, notice as alert, quiet, title } from "../../components/ui";
import { isPaused, providerName } from "../../store/overview";
import { useSessions } from "../../store/sessions";
import { chatServed } from "../../store/chatAccount";
import { useAppState } from "../../store/useStore";
import { useStay, useWarn } from "../../stay";
import { PracticeRow } from "../Onboarding/Demo";
import { ChatDrop } from "../Session/Chat/ChatDrop";
import { FileChip, pastedFiles, readAttached } from "../Session/Chat/Composer";
import { useDraftNow, useNewDraft, type NewDraft, type NewDraftStore } from "./draft";
import { FirstRun } from "./FirstRun";
import { SendButton, sessionLabel, type SendHow } from "./SendButton";

export interface NewSessionProps {
  client: DaemonClient;
  /* Open a session's view: its root agent id, the repo it belongs to. */
  onOpen(root: string, repo: string): void;
  onStarted?(root: string, repo: string): void;
  /* The repo to start in (one just picked); else the first. */
  initialRepo?: string;
  /* The native folder picker, for adding a project (none in a browser tab). */
  pickFolder?: PickFolder;
  /* Fetch the snapshot and inbox again (Sync.refresh). */
  refresh?: () => Promise<void>;
  /* To Settings › Providers, to sign in to a CLI. */
  onSignIn?: () => void;
  /* Arrived to add a project (a finished practice run's Start your own): the folder picker, or the clone form. */
  add?: "open" | "clone";
}

/* The CLI the person picked for their sessions, kept in this app between launches. */
const PICK_KEY = "brindle.supervisorCli";
function readPick(): string {
  try {
    return localStorage.getItem(PICK_KEY) ?? "";
  } catch {
    return "";
  }
}
function rememberPick(p: string) {
  try {
    localStorage.setItem(PICK_KEY, p);
  } catch {
    /* kept for this launch only */
  }
}

/* A model picked to run in brindle, as the pick is kept: "native:<profile>:<model>". */
const NATIVE = "native:";
const leadKey = (l: NativeLead) => `${NATIVE}${l.profile ?? ""}:${l.model}`;
/* What pays for a session in each CLI's own terminal. */
const PAYS: Record<string, string> = { claude: "Claude subscription", codex: "ChatGPT plan", antigravity: "Google account", opencode: "OpenCode account" };
const paid = (pays: string, last: boolean) => (last ? `${pays} · last used` : pays);

const message = (e: unknown) => (e instanceof Error ? e.message : String(e));

/* What a start runs on, as it was asked for. The rest of it is the draft, as that is when the start goes out. */
type RunsOn = Pick<StartSession, "provider" | "model" | "profile">;

/* A file, and every file of one start together, as the engine takes them (attachments.MAX_BYTES, MAX_START_BYTES, MAX_START_FILES). */
const MAX_FILE_MB = 10;
const MAX_FILES_MB = 50;
const MAX_FILES = 20;
const MB = 1024 * 1024;

export function NewSession({ client, onOpen, onStarted = onOpen, initialRepo, pickFolder, refresh, onSignIn = () => undefined, add }: NewSessionProps) {
  const { repos: allRepos, sessions, error: loadError, reload } = useSessions();
  /* The practice repo is for the demo flow only: never a project to start in. */
  const repos = useMemo(() => allRepos && pickerOrder(allRepos.filter((r) => !r.demo)), [allRepos]);
  const [attempt, setAttempt] = useState(0);
  const draft = useNewDraft();
  /* The project to start in: as opened, else the one a draft left here was for; or the one just added. */
  const [chosen, setChosen] = useState(() => initialRepo ?? draft.get().picked);
  const choose = (repo: string) => {
    setChosen(repo);
    draft.set({ picked: repo });
  };
  /* The way of adding a project this screen was opened for, until a project is added: the
     composer that mounts once there is one must not open the picker or the clone form again. */
  const [intent, setIntent] = useState(add);
  // Files dropped anywhere on the window, for the composer to take.
  const [dropped, setDropped] = useState<File[]>();
  const [dropping, setDropping] = useState(false);
  const added = (repo: Repo) => {
    setIntent(undefined);
    choose(repo.repo_root);
    void reload();
  };
  useEffect(() => {
    if (attempt > 0) void reload();
  }, [attempt, reload]);

  if (loadError && repos === null) {
    return (
      <div role="alert" className={`${alert} m-s3 flex items-center gap-s2`}>
        <span>Couldn't load sessions: {loadError}</span>
        <button type="button" className={button} onClick={() => setAttempt((n) => n + 1)}>
          Retry
        </button>
      </div>
    );
  }

  // Files dropped anywhere on the page, as on a session's; the sidebar beside it takes none.
  return (
    <section className="relative flex min-h-0 flex-1" aria-label="New session">
      <ChatDrop enabled={!!repos?.length} onFiles={setDropped} onDragging={setDropping} className="flex min-w-0 flex-1 flex-col overflow-auto px-s4">
        {repos === null ? (
          <p className="mx-auto w-full max-w-[672px] pt-s8 text-sm text-ink-3">Loading…</p>
        ) : repos.length === 0 ? (
          <div data-walkthrough="project-picker">
            <FirstRun client={client} pickFolder={pickFolder} refresh={refresh} onStarted={onStarted} onPicked={added} start={intent} />
          </div>
        ) : (
          <div className="mx-auto flex min-h-full w-full max-w-[672px] flex-col pb-7 pt-s8">
            <h1 className={title}>Start a session</h1>
            <p className={`${lede} mt-1.5`}>Say what you want done. The supervisor plans it and hands out the work.</p>
            <Composer client={client} draft={draft} repos={repos} sessions={sessions} reload={reload} refresh={refresh} onOpen={onOpen} onStarted={onStarted} chosen={chosen} onChoose={choose} pickFolder={pickFolder} onAdded={added} onSignIn={onSignIn} add={intent} dropped={dropped} dropping={dropping} />
            <div className="mt-auto pt-s4">
              <PracticeRow client={client} refresh={refresh} onStarted={onStarted} />
            </div>
          </div>
        )}
      </ChatDrop>
    </section>
  );
}

/* Running and paused sessions in a repo, as the project menu says them. */
function counts(sessions: SessionDTO[] | undefined) {
  const all = sessions ?? [];
  const running = all.filter((s) => !isPaused(s)).length;
  return { running, paused: all.length - running };
}

/* One composer for every repo: the goal on top, a toolbar under it (the
   project chip, the CLI chip, Options, Start), name and branch behind
   Options inside it. A start that conflicts, or that the engine's
   preflight refuses, asks here what to do. */
function Composer({ client, draft, repos, sessions, reload, refresh, onOpen, onStarted, chosen, onChoose, pickFolder, onAdded, onSignIn, add, dropped, dropping }: {
  client: DaemonClient;
  draft: NewDraftStore;
  /* To Settings › Providers, where a CLI is signed in. */
  onSignIn(): void;
  repos: Repo[];
  sessions: Record<string, SessionDTO[]>;
  reload(): Promise<unknown>;
  refresh?: () => Promise<void>;
  onOpen(root: string, repo: string): void;
  onStarted(root: string, repo: string): void;
  chosen?: string;
  onChoose(repo: string): void;
  pickFolder?: PickFolder;
  onAdded(repo: Repo): void;
  add?: "open" | "clone";
  /* Files dropped on the window, a new array for each drop; and whether some are over it now. */
  dropped?: File[];
  dropping: boolean;
}) {
  const fallback = useDefaultRepo(repos);
  const repo = repos.some((r) => r.repo_root === chosen) ? chosen! : (fallback ?? "");
  // A project being added from the project menu: how, and which ask (each one opens afresh).
  const [adding, setAdding] = useState<{ how: "open" | "clone"; ask: number } | null>(add ? { how: add, ask: 0 } : null);
  const { prompt, files, reading, name: sessionName, branch, chatPrivate, start: underWay, filesError, outcome: storedOutcome } = useDraftNow(draft);
  const outcome = storedOutcome?.repo === repo ? storedOutcome : null;
  // Written for the project shown, or the one just added that the list doesn't have yet.
  const edit = (next: Partial<NewDraft>) => draft.edit({ ...next, picked: chosen ?? repo });
  useLayoutEffect(() => draft.set({ repo }), [draft, repo]);
  // Whether the draft is still for this project: another may be picked, here or in a composer opened since.
  const stillHere = () => draft.get().repo === repo;
  // For an answer that lets a held start go on: whether the pick, too, is as it was when asked, as a project just
  // added isn't in the list yet and `repo` alone doesn't show it. `chosen ?? repo` is what `edit` writes on typing.
  const pickedThen = draft.get().picked;
  const samePick = () => [pickedThen, chosen ?? repo].includes(draft.get().picked);
  const busy = underWay !== null;
  // From the click until the session opens (or the start ends without one): said at once, as a status line,
  // so a slow start never looks like a frozen screen.
  const sending = underWay === "out";
  const picker = useRef<HTMLInputElement>(null);
  // While a start is under way it goes on without the file, and clears what is said here: so it is said app-wide.
  // Kept apart from how a start went, which may be another project's by the time a file is read.
  const notAttached = (text: string | null) => {
    if (text && draft.get().start) return warn([{ text, tone: "warn" }]);
    setOutcomeError(null);   // this project's last error, answered by what is said now
    draft.set({ filesError: text });
  };
  const addFiles = async (given: File[], pasted = false) => {
    const now = draft.get();
    if (!given.length) return;
    if (now.start === "out") {
      notAttached(`Not attached, the session was already starting: ${given.map((f) => f.name).join(", ")}.`);
      return;
    }
    const over = given.filter((f) => f.size > MAX_FILE_MB * MB);
    const list = given.filter((f) => !over.includes(f));
    const tooBig = over.length ? `Not attached, over ${MAX_FILE_MB} MB: ${over.map((f) => f.name).join(", ")}.` : null;
    const sizes = list.map((f) => f.size);
    const all = [...now.files.map((f) => f.bytes), ...now.reading, ...sizes];
    if (all.length > MAX_FILES || all.reduce((sum, n) => sum + n, 0) > MAX_FILES_MB * MB) {
      notAttached(all.length > MAX_FILES ? `A session can start with ${MAX_FILES} files at most.` : `The attached files can total ${MAX_FILES_MB} MB at most.`);
      return;
    }
    notAttached(tooBig);
    if (!list.length) return;
    const read = readAttached(list, pasted).then((got) => {
      const then = draft.get();
      const reading = [...then.reading];
      for (const size of sizes) reading.splice(reading.indexOf(size), 1);
      draft.set({ files: [...then.files, ...got.added], reading });
      return got;
    });
    edit({ reading: [...now.reading, ...sizes], reads: Promise.all([now.reads, read]).then(() => undefined) });   // holds no file once read
    const { error } = await read;
    if (error) notAttached(error);
  };
  useEffect(() => {
    if (dropped) void addFiles(dropped);
  }, [dropped]);
  // Open on a draft come back to that has something in them: none of it is sent unseen.
  const [options, setOptions] = useState(!!(sessionName || branch || chatPrivate));
  const chatOn = useAppState((s) => chatServed(s.chat));
  const [provider, setProvider] = useState(readPick);
  // The CLIs a new session in a repo can run on, tied to the repo they were read for.
  const [got, setGot] = useState<{ repo: string; usable: string[] | null } | null>(null);
  const [lookups, setLookups] = useState(0);
  // Null while this repo's list loads, and if it couldn't be read: nothing starts then.
  const usable = got?.repo === repo ? got.usable : null;
  // The models a lead can run on in brindle's own loop (a key, a cloud account, a local model), read as the CLIs are.
  const [gotLeads, setGotLeads] = useState<{ repo: string; leads: NativeLead[] | null; default: string | null } | null>(null);
  const leads = gotLeads?.repo === repo ? gotLeads.leads : null;
  const leadsFailed = gotLeads?.repo === repo && gotLeads.leads === null;
  // Only the CLIs' answer, or (with no CLI to fall back on) the models', is worth stopping for.
  const lookupFailed = (got?.repo === repo && got.usable === null) || (leadsFailed && usable?.length === 0);
  const stay = useStay();
  const warn = useWarn();
  const identity = outcome?.identity ? { repo: outcome.repo, ...outcome.identity } : null;
  const preflight = outcome?.preflight ? { ...outcome.preflight, attempt: outcome.attempt } : null;
  const error = outcome?.error ?? filesError;
  const notes = outcome?.notes ?? [];
  const [gitName, setGitName] = useState("");
  const [gitEmail, setGitEmail] = useState("");

  useEffect(() => {
    setGitName("");
    setGitEmail("");
  }, [repo]);

  const setOutcomeError = (error: string | null, owner = repo, attempt = draft.get().attempt) => {
    const current = draft.get().outcome;
    if (current?.repo !== owner) {
      if (error) draft.set({ outcome: { repo: owner, attempt, error } });
      return;
    }
    const next = { ...current };
    if (error) next.error = error;
    else delete next.error;
    draft.set({ outcome: next.error || next.preflight || next.identity || next.notes?.length ? next : null });
  };

  // The engine answers from its last look and checks the CLIs again behind it: a changed
  // answer comes as a "providers.usable" event, and this repo's list is asked for again.
  const usableChanged = useAppState((s) => s.recent.reduce((last, e) => (e.kind === "providers.usable" && e.repo_root === repo ? e.id : last), 0));
  const asked = useRef<{ repo: string; lookups: number } | null>(null);
  useEffect(() => {
    let live = true;
    // A lookup begins: whatever an earlier one answered for another repo, or before Try again, no
    // longer holds. A changed answer for this repo keeps the list on screen until the new one.
    const again = asked.current?.repo === repo && asked.current.lookups === lookups;
    asked.current = { repo, lookups };
    if (!again) {
      setGot(null);
      setGotLeads(null);
    }
    client
      .usableProviders(repo)
      .then((r) => live && setGot({ repo, usable: r.usable }))
      .catch(() => live && setGot({ repo, usable: null }));
    client
      .nativeLeads(repo)
      .then((r) => live && setGotLeads({ repo, leads: r.leads, default: r.default }))
      // An engine without the listing has no models to offer: the CLIs alone, as before.
      .catch((e: unknown) => live && setGotLeads({ repo, leads: e instanceof DaemonError && e.status === 404 ? [] : null, default: null }));
    return () => {
      live = false;
    };
  }, [client, repo, lookups, usableChanged]);

  // Several CLIs usable: the person's pick (none yet on a first session); one: that one, named;
  // none: a model in brindle, the remembered one, else the engine's default; nothing at all: setup.
  const many = usable !== null && usable.length > 1;
  const chosenCli = many && usable.includes(provider) ? provider : "";
  const offered = leads ?? [];
  const pickedLead = offered.find((l) => leadKey(l) === provider);
  const lead = pickedLead ?? (usable?.length === 0 && !leadsFailed ? (offered.find((l) => l.model === gotLeads?.default) ?? offered[0]) : undefined);
  // Known enough to start: the CLIs, and the models unless a CLI is picked (or the one CLI is, with no model remembered).
  const settled = usable !== null && (leads !== null || leadsFailed || !!chosenCli || (usable.length === 1 && !provider.startsWith(NATIVE)));
  const needsPick = settled && many && !chosenCli && !pickedLead;
  const pick = (p: string) => {
    setProvider(p);
    rememberPick(p);
  };
  // The CLI a start runs on (none when it runs in brindle): the one usable, or the person's pick among several.
  const cli = lead ? "" : usable?.length === 1 ? usable[0] : chosenCli;
  const ready = settled && !needsPick && (!!cli || !!lead);

  /* A start with a session already here (running or paused) never asks.
     Send's way ("n") asks for a new branch in its own worktree outright; a
     conflict from sessions this screen didn't know of yet is answered at
     once with `how` ("n", or "p": pause it and start here) for the session
     the daemon names as the default. */
  const post = async (on: RunsOn, how: SendHow) => {
    const asked = { clicked: Date.now() / 1000 };   // one click, whichever request starts the session
    // The draft as it is now, every file given read: a start held for a sign-in or a Git identity goes on with
    // what was changed meanwhile. From here to the answer it stays as sent (draft.edit).
    await draft.get().reads;
    const now = draft.get();
    const fields = {
      autopilot: true,
      // A choice made stays made, even if chat went away before Start.
      ...(now.chatPrivate ? { chat_private: true } : {}),
      prompt: now.prompt.trim() || undefined,
      // Pause it and start here means this checkout: a Branch given in Options would start elsewhere.
      branch: how === "p" ? undefined : now.branch.trim() || undefined,
      ...on,
      name: now.name.trim() || undefined,
      ...(now.files.length ? { attachments: now.files.map(({ name, data_base64 }) => ({ name, data_base64 })) } : {}),
    };
    if (how === "n" && (sessions[repo] ?? []).length > 0) return client.startSession({ repo, ...fields, choice: "n" }, asked);
    try {
      return await client.startSession({ repo, ...fields }, asked);
    } catch (e) {
      const conflict = e instanceof DaemonError ? e.conflict : undefined;
      const target = conflict?.kind === "running" && conflict.choices.some((c) => c.key === how) ? (conflict.sessions[conflict.default] ?? conflict.sessions[0]) : undefined;
      if (!target) throw e;
      return client.startSession({ repo, ...fields, choice: how, session_id: target.id }, asked);
    }
  };

  // Every start goes through here, and no two at once (`busy`).
  // `here`: whether the person is still on this page, from when they asked (a Git identity is saved first).
  const start = async (on: RunsOn, how: SendHow = "n", here = stay()): Promise<void> => {
    const attempt = draft.get().attempt + 1;
    const previous = draft.get().outcome;
    draft.set({ attempt, start: "out", outcome: null, filesError: null });
    let opened: string | null = null;
    let created = false;
    try {
      const got = await post(on, how);
      // Before anything else: the session started, whichever project or page is shown by now. Its draft is
      // spent, and its warnings are said app-wide.
      draft.sent(repo);
      if (!("opened" in got)) warn(got.notes);
      if (!stillHere()) return;
      if ("opened" in got) opened = got.opened.id;
      else {
        draft.set({ outcome: got.notes.length ? { repo, attempt, notes: got.notes } : null });
        opened = got.id;
        created = true;
      }
    } catch (e) {
      if (e instanceof DaemonError && e.code === "git_identity_missing") {
        draft.set({ outcome: { repo, attempt, identity: { on, how } } });
        return;
      }
      if (e instanceof DaemonError && e.preflight) draft.set({ outcome: { repo, attempt, preflight: { on, how, items: e.preflight } } });
      // No card of its own: a card still showing stays usable, as this (now latest) start's,
      // so its re-checks apply again; any asked before this start began are still dropped.
      else if (previous?.repo === repo) draft.set({ outcome: { ...previous, attempt, error: message(e) } });
      else if (!(e instanceof DaemonError && e.preflight)) draft.set({ outcome: { repo, attempt, error: message(e) } });
    } finally {
      draft.set({ start: null });
    }
    // Opened as soon as the engine returns the id, for someone still here; the session view shows its own starting state.
    if (opened && here()) (created ? onStarted : onOpen)(opened, repo);
    // Read the list and snapshot behind the navigation. The pane may still be launching.
    void Promise.all([reload().catch((e: unknown) => draft.get().attempt === attempt && setOutcomeError(message(e), repo, attempt)), opened ? refresh?.() : undefined]);
  };

  const saveIdentity = async (e: FormEvent) => {
    e.preventDefault();
    if (identity?.repo !== repo || busy) return;
    const mine = identity;
    const here = stay();
    draft.set({ start: "waiting" });
    try {
      await client.setRepoGitIdentity(mine.repo, gitName, gitEmail);
      if (!stillHere() || !samePick()) return;
      draft.set({ outcome: null });
      await start(mine.on, mine.how, here);
    } catch (e) {
      setOutcomeError(message(e), mine.repo, draft.get().attempt);   // shown on its own project, now or when that is back
    } finally {
      draft.set({ start: null });
    }
  };

  const send = (how: SendHow) => {
    // The same guard as Send's: ⌘↵ in the prompt and the chevron's menu come here too.
    if (busy || !repo || !ready || reading.length) return;
    // In brindle: the lead runs in brindle's own loop, on the picked model.
    void start(lead ? { provider: "native", model: lead.model, ...(lead.profile ? { profile: lead.profile } : {}) } : { provider: chosenCli || undefined }, how);
  };
  const submit = (e: FormEvent) => {
    e.preventDefault();
    send("n");
  };

  // A paused session picked from Send's menu: resumed, then opened.
  const resume = async (session: SessionDTO) => {
    if (busy) return;
    const attempt = draft.get().attempt + 1;
    const previous = draft.get().outcome;
    const kept = previous?.repo === repo
      ? (previous.preflight || previous.identity ? { ...previous, error: undefined, notes: undefined, attempt } : null)
      : previous;
    draft.set({ attempt, outcome: kept ?? null, filesError: null });
    const here = stay();
    // Still this resume's project and the latest action: another project picked meanwhile keeps the screen.
    const current = () => stillHere() && attempt === draft.get().attempt;
    draft.set({ start: "waiting" });
    let resumed = false;
    try {
      warn((await client.continueSession(session.id)).notes);
      resumed = true;
    } catch (e) {
      if (current()) setOutcomeError(message(e), repo, attempt);
    } finally {
      draft.set({ start: null });
      await Promise.all([reload().catch((e: unknown) => current() && setOutcomeError(message(e), repo, attempt)), resumed ? refresh?.() : undefined]);
    }
    if (resumed && current() && here()) onOpen(session.id, repo);
  };

  // The sessions running or paused in the project: Send's chevron and the hint beside the chips.
  const inRepo = sessions[repo] ?? [];
  const runningHere = inRepo.filter((s) => !isPaused(s));
  const running = runningHere.length;
  const pausedCount = inRepo.length - running;
  // Where Send goes, and what is already here.
  const hint = `sends on a new branch · ${
    running > 0
      ? running === 1
        ? `${sessionLabel(runningHere[0])} runs here`
        : `${running} sessions run here`
      : pausedCount === 1
        ? `${sessionLabel(inRepo[0])} is paused here`
        : `${pausedCount} paused sessions here`
  }`;
  // Nothing set up: no CLI signed in and no model brindle can run.
  if (usable?.length === 0 && leads?.length === 0) {
    return (
      <section className="mt-s3 flex flex-col gap-s2 border-t border-line pt-s3" aria-label="Finish setting up">
        <h2 className="text-[17px] font-semibold">Finish setting up</h2>
        <p className={`${lede} max-w-prose leading-[21px]`}>
          brindle runs your sessions on a model. Sign in to a coding CLI, or give brindle an API key, a cloud account or a local model to run itself.
        </p>
        <div>
          <button type="button" className={main} onClick={onSignIn}>
            Set up a model
          </button>
        </div>
      </section>
    );
  }
  const here = repos.find((r) => r.repo_root === repo);
  const choice = lead ? lead.label : cli ? providerName(cli) : "";
  const rest = (
    <>
      {lookupFailed && (
        <p role="alert" className={`${alert} flex items-center gap-s2`}>
          <span>Couldn't check which CLIs can run here.</span>
          <button type="button" className={button} onClick={() => setLookups((n) => n + 1)}>
            Try again
          </button>
        </p>
      )}
      {needsPick && (
        <div className="flex flex-col gap-s1">
          <div className={h2}>Which CLI should run your sessions?</div>
          <p className={lede}>You're signed in to {usable.length === 2 ? "two" : usable.length}. brindle remembers the one you pick; change it here any time.</p>
          <div className="flex gap-s1 pt-1">
            {usable.map((p) => (
              <button key={p} type="button" className={button} onClick={() => pick(p)}>
                {providerName(p)}
              </button>
            ))}
          </div>
        </div>
      )}
      {sending && <Starting />}
      {error && (
        <p role="alert" className={alert}>
          {error}
        </p>
      )}
      {notes.length > 0 && (
        <ul className="text-sm">
          {notes.map((n, i) => (
            <li key={i} className={n.tone === "warn" ? "text-ink" : n.tone === "ok" ? "text-pass" : "text-ink-2"}>
              {n.text}
            </li>
          ))}
        </ul>
      )}
    </>
  );
  return (
    <>
    <form aria-label="Start a session" onSubmit={submit} data-dropping={(dropping && !sending) || undefined} className={`mt-s3 flex flex-col rounded-[10px] border ${dropping && !sending ?"border-[var(--drop)]" : "border-line"} bg-[color-mix(in_srgb,var(--surface-2)_70%,var(--canvas))] shadow-[0_1px_2px_rgba(0,0,0,0.04),0_8px_24px_-12px_rgba(0,0,0,0.16)]`}>
      <textarea
        className="field-sizing-content max-h-[50vh] min-h-[118px] w-full resize-none rounded-t-[10px] bg-transparent px-4 py-3.5 text-[15px] leading-[24px] text-ink placeholder:text-ink-3 focus:outline-none"
        aria-label="What should brindle work on?"
        placeholder={dropping && !sending ?"Drop to attach…" : "What should brindle work on? Describe the task…"}
        value={prompt}
        rows={3}
        autoFocus
        readOnly={sending}
        onChange={(e) => edit({ prompt: e.target.value })}
        onKeyDown={(e) => {
          if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) submit(e);
        }}
        onPaste={(e) => {
          const copied = pastedFiles(e.clipboardData);
          if (!copied.length) return;
          e.preventDefault();
          void addFiles(copied, true);
        }}
      />
      {files.length > 0 && (
        <div className="flex max-h-[20vh] flex-wrap gap-2 overflow-y-auto px-4 pb-3">
          {files.map((f) => <FileChip key={f.id} file={f} locked={sending} onRemove={() => edit({ files: draft.get().files.filter((x) => x !== f) })} />)}
        </div>
      )}
      <div className="flex items-start gap-2 border-t border-line px-3 py-2.5" role="toolbar" aria-label="Session settings">
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
        <span data-walkthrough="project-picker" className="inline-flex">
          <ChipMenu soft
            label="Project"
            value={here?.name ?? ""}
            chip={<><FolderIcon />{here?.name}</>}
            heading="Projects"
            searchable
            items={[
              ...repos.map((r) => {
                const c = counts(sessions[r.repo_root]);
                const said = [c.running > 0 && `${c.running} running`, c.paused > 0 && `${c.paused} paused`].filter(Boolean).join(" · ");
                return { key: r.repo_root, label: r.name, checked: r.repo_root === repo, detail: said || undefined, onSelect: () => onChoose(r.repo_root) };
              }),
              SEPARATOR,
              { key: "open", label: "Open a folder…", icon: <FolderIcon />, onSelect: () => setAdding((a) => ({ how: "open", ask: (a?.ask ?? 0) + 1 })) },
              { key: "clone", label: "Clone a repository…", icon: <LinkIcon />, onSelect: () => setAdding((a) => ({ how: "clone", ask: (a?.ask ?? 0) + 1 })) },
            ]}
          />
        </span>
        <ChipMenu soft
          label="Session runs on"
          value={!settled ? "Checking…" : choice || "Pick a CLI"}
          chip={
            !settled ? <span className="text-ink-3">Checking…</span>
            : choice ? <>{choice}{lead && <span className="text-ink-3">· in brindle</span>}</>
            : <><StateMark mark="waiting" label="Waiting" /><span className="text-ink">Pick a CLI</span></>
          }
          tone={needsPick ? "ask" : undefined}
          disabled={!settled}
          heading="Session runs on"
          width={390}
          items={[
            ...(usable?.length ? [{ group: "In its own terminal" }] : []),
            ...(usable ?? []).map((p) => ({ key: p, label: providerName(p), checked: p === cli, detail: paid(PAYS[p] ?? "signed in", p === provider), onSelect: () => pick(p) })),
            ...(usable?.length && offered.length ? [SEPARATOR] : []),
            ...(offered.length ? [{ group: "In brindle" }] : []),
            ...offered.map((l) => ({ key: leadKey(l), label: l.label, checked: l === lead, detail: paid(l.pays, leadKey(l) === provider), onSelect: () => pick(leadKey(l)) })),
            SEPARATOR,
            { key: "add", label: "Add a model or a CLI…", icon: <PlusIcon />, detail: "keys, cloud, local, CLIs", onSelect: onSignIn },
          ]}
          footer={offered.length ? "In brindle, brindle runs the agent and draws its conversation; the key is billed by the token. Workers and reviewers follow your profiles." : "Workers and reviewers follow your profiles."}
        />
        <button type="button" className={`${quiet} ${options ? "bg-ink/6 text-ink" : ""}`} aria-expanded={options} onClick={() => setOptions((o) => !o)}>
          <SlidersIcon />
          Options <span className="text-[10px] text-ink-3">{options ? "▴" : "▾"}</span>
        </button>
        <button type="button" className={quiet} disabled={sending} onClick={() => picker.current?.click()}>
          <PaperclipIcon size={14} />
          Attach files
        </button>
        <input ref={picker} type="file" multiple hidden data-testid="new-session-files" onChange={(e) => {
          void addFiles(Array.from(e.target.files ?? []));
          e.target.value = "";
        }} />
        </div>
        <SendButton
          client={client}
          repo={repo}
          project={here?.name ?? ""}
          sessions={inRepo}
          busy={busy && !identity}
          disabled={busy || !repo || !ready || reading.length > 0}
          onSend={send}
          onOpen={(s) => onOpen(s.id, repo)}
          onResume={(s) => void resume(s)}
        />
      </div>
      {inRepo.length > 0 && (
        <p className="-mt-1 flex min-w-0 items-center gap-1.5 px-4 pb-2.5 text-xs text-ink-3" data-testid="send-hint" title={hint}>
          <BranchIcon size={12} className="shrink-0 text-ink-2" />
          <span className="truncate">{hint}</span>
        </p>
      )}
      {options && (
        <div className="grid grid-cols-2 gap-x-5 gap-y-1.5 border-t border-line px-4 pb-3.5 pt-3" data-testid="start-options">
          <label className="flex flex-col gap-1.5 text-xs text-ink-2">
            Session name
            <input className={field} placeholder="Named from the goal" value={sessionName} readOnly={sending} onChange={(e) => edit({ name: e.target.value })} />
          </label>
          <label className="flex flex-col gap-1.5 text-xs text-ink-2">
            Branch
            <input className={`${field} font-mono`} placeholder="brindle picks one" value={branch} readOnly={sending} onChange={(e) => edit({ branch: e.target.value })} />
          </label>
          <span className="text-[11.5px] text-ink-3">Shown in the sidebar. Empty: named from the goal.</span>
          <span className="text-[11.5px] text-ink-3">Its own worktree. Empty: brindle picks one.</span>
          {chatOn && (
            <label className="col-span-2 mt-2 flex items-center gap-2 text-xs text-ink-2">
              <input type="checkbox" checked={chatPrivate} disabled={busy} onChange={(e) => edit({ chatPrivate: e.target.checked })} />
              Keep this session private in Team Chat
            </label>
          )}
        </div>
      )}
      <div className="flex flex-col gap-s1 border-t border-line px-4 py-3 empty:hidden">{rest}</div>
    </form>
    {identity?.repo === repo && (
      <section aria-label="Git identity" className={`${card} px-s2 py-s2`}>
        <p className={lede}>What name and email should Git put on your commits? Saved for this repo.</p>
        <form onSubmit={saveIdentity} className="flex flex-col gap-s1">
          <label>Name<input className={field} aria-label="Name" required value={gitName} onChange={(e) => setGitName(e.target.value)} /></label>
          <label>Email<input className={field} aria-label="Email" type="email" required value={gitEmail} onChange={(e) => setGitEmail(e.target.value)} /></label>
          <div className="flex gap-s1">
            <LoadingButton type="submit" busy={busy} className={button} disabled={busy || !gitName.trim() || !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(gitEmail.trim())}>Save and start</LoadingButton>
            <button type="button" className={button} disabled={busy} onClick={() => draft.set({ outcome: null })}>Cancel</button>
          </div>
        </form>
      </section>
    )}
    {/* Its own forms (a key's field) can't sit inside the composer's. */}
    {preflight && (
      <Preflight
        preflight={preflight.items}
        onRefresh={(items) => {
          const mine = preflight.attempt;
          // Only while this card's start is still the latest one, and its card still shows.
          const current = draft.get().outcome;
          if (samePick() && current?.repo === repo && current.attempt === mine && current.preflight) draft.set({ outcome: { ...current, preflight: { ...current.preflight, items } } });
        }}
        onLaunch={() => void start(preflight.on, preflight.how)}
        onUseInstead={(other) => {
          // Only a CLI the current repo's lookup says can run.
          if (!usable?.includes(other)) return;
          if (many || lead) setProvider(other);
          void start({ provider: other }, preflight.how);
        }}
        usable={usable ?? []}
        launchLabel="Start"
        repo={repo}
        launching={busy}
      />
    )}
    {adding && (
      <section className="mt-s3 flex flex-col gap-s1" aria-label="Add a project">
        <div className="flex items-center justify-between">
          <span className={label}>Add a project</span>
          <button type="button" className={quiet} onClick={() => setAdding(null)}>
            Close
          </button>
        </div>
        <ProjectPicker
          key={adding.ask}
          client={client}
          pickFolder={pickFolder}
          layout="rows"
          start={adding.how}
          onPicked={(picked) => {
            setAdding(null);
            onAdded(picked);
          }}
        />
      </section>
    )}
    </>
  );
}

/* Shown from the click on: the start is on its way, and for how long so far. */
function Starting() {
  const [seconds, setSeconds] = useState(0);
  useEffect(() => {
    const began = Date.now();
    const tick = setInterval(() => setSeconds(Math.floor((Date.now() - began) / 1000)), 1000);
    return () => clearInterval(tick);
  }, []);
  return (
    <p role="status" className="text-sm text-ink-2">
      Starting the session…{seconds >= 2 ? ` ${seconds}s` : ""}
    </p>
  );
}
