import { useCallback, useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";
import { carriesFiles } from "../../api/attachments";
import type { DaemonClient } from "../../api/client";
import { useCaptureMediaAction, type MediaAction } from "../serverSignIn";
import { ArrowLeftIcon } from "../../components/icons";
import { normalizeLink } from "../calendar/compose";
import { EmojiButton } from "../emoji/EmojiButton";
import { emailLocalTime } from "../email/EmailEditor";
import { EmailPreview } from "../email/EmailPreview";
import { canCancelEmail, type EmailAccount, type EmailAudiences, type EmailDecision, type EmailDraft } from "../email/types";
import { ImageIcon } from "../icons";
import { button, PREVIEWED } from "../parts";
import { formatTime } from "../timeFormat";
import { PLATFORM_NAMES, type Platform } from "../types";
import { AskBox, ChangeBar, ChangePanel, LeavePrompt, MediaPicker, MoreMenu, StatusLine, TOOL, Toolbar, WhenBar, measure, whenLabel, whenSummary, type MenuActions } from "./chrome";
import { NetworkSwitcher, type Width } from "./NetworkSwitcher";
import "./composer.css";
import { countFor, overflowFrom } from "./counting";
import { diffWords, describeChange } from "./diff";
import { activeTargets, checkNetworks, dueAt, isDrafted, isEmptyDoc, linkOf, localParts, mediaOf,sameDoc, statusLine, textFor, titleOf, withAssets, type AccountOption, type Drafted, type PostDoc, type Target } from "./doc";
import { EditableText } from "./EditableText";
import { addFile, drawnAt, IMAGE_TYPES, isLocal, isPictureOrVideo, useDrawn, VIDEO_TYPES } from "./files";
import { typeInto } from "../typeInto";
import { useDismiss } from "../useDismiss";
import { defaultFormat, formatNote, formatsFor, needFor, widthMatters, type FormatId } from "./formats";
import { PencilGlyph } from "./glyphs";
import { useUnsavedGuard } from "./guard";
import { Avatar, PostedAt, previewFor, RemoveMedia } from "./previews";
import { linkFor, mediaFor, rulesOf, useNetworkRules, type Attached } from "./rules";
import { shortenText } from "./shorten";

/* The one editor for a post, wherever it is written or opened: Write a post, Drafts, the morning review, and a post
   opened from the Calendar or Today. It shows the post as each network shows it, lets the words be changed in place,
   says in one plain line whether it will go out, and keeps the when-and-where with the Approve button. */

export type ComposerMode = "approve" | "schedule";

export interface ComposerProps {
  /* Reads each network's rules and asks Media for changes; without one the built-in rules stand in. */
  client?: DaemonClient | null;
  doc: PostDoc;
  accounts: AccountOption[];
  /* The brand's name, for a post whose account is not known. */
  brand: string;
  /* "Approve" posts Media drafted; "Schedule" posts the person wrote. */
  mode: ComposerMode;
  /* Back, with the name of where it goes ("Today"). */
  backLabel: string;
  /* The links to the live posts, for one that has gone out. */
  links?: ReactNode;
  /* It has gone out: only where it went and when is shown. */
  sent?: boolean;
  onBack(): void;
  /* A line above the post: where it came from. */
  byline?: ReactNode | ((doc: PostDoc) => ReactNode);
  /* An informational note alongside the post's status. */
  statusNote?: string;
  /* What Media drafted per network: untouched, it gets no too-long warning or Shorten. */
  drafted?: Drafted;
  /* Cannot be changed: it has gone out, or its delivery has started. */
  readOnly?: boolean;
  /* The status the post is saved as while the person writes: a scheduled post stays scheduled. */
  savedStatus?: "draft" | "scheduled";
  /* Keeps the post as it stands (autosave and the leave prompt). Absent where nothing can be kept. */
  onSave?(doc: PostDoc): Promise<EmailDraft | void>;
  /* Approve or Schedule. */
  onPrimary?(doc: PostDoc, email?: EmailDraft): Promise<void>;
  email?: EmailDraft;
  onDraftEmail?(doc: PostDoc, accountId: string): Promise<EmailDraft | undefined>;
  onEmailChanged?(email: EmailDraft): void;
  /* Skip or Discard. */
  skipLabel?: "Skip" | "Discard";
  onSkip?(doc: PostDoc): void | Promise<void>;
  /* Where times can be chosen. Off where the engine picks them (the morning review). */
  canChange?: boolean;
  menu?: { onDuplicate?(doc: PostDoc): void | Promise<void>; onDelete?(): void | Promise<void> };
  /* Asks for a rewrite; defaults to the engine's. */
  ask?(text: string, request: string, platform: Platform): Promise<string>;
  /* The title of a page the post links to, where the surface knows it: that link is then drawn as its card. */
  linkTitle?(link: string): string | undefined;
  /* A picture the surface draws itself, per network. */
  extra?(platform: Platform): ReactNode;
  /* Said in place of the date and time, where the engine picks them. */
  whenText?: string;
  placeholder?: string;
  /* What a new empty post offers under the card. */
  below?: ReactNode;
  /* Ways to begin a post that has nothing in it yet; `fill` puts words in. Gone once there is anything to edit. */
  starters?(fill: (text: string) => void): ReactNode;
  /* Whether the picture, video, title and thread can be changed here. Off in the morning review, where the engine
     holds what Media drafted and only the words can be changed. */
  canAttach?: boolean;
  /* How a picture or video is measured (its shape and length); the browser's by default. */
  measureMedia?: typeof measure;
  /* The networks with an account connected, where that is more than `accounts` offers for this post. */
  connected?: Platform[];
  /* Opens Accounts: with it, the networks not connected yet are offered under +. */
  onAccounts?(): void;
}

/* Every network Media posts to, in the order they stand. */
const ALL_PLATFORMS = Object.keys(PLATFORM_NAMES) as Platform[];

/* A change Media just made, waiting to be kept or undone. Undo puts back only the words it rewrote: where they were
   written (the shared text, or one network's own) and what stood there; anything else changed meanwhile stays. */
interface Pending {
  platform: Platform;
  /* Whether the rewrite went into a network's own words, and the own words that stood there before, if any. */
  own: boolean;
  prevOwn?: string;
  summary: string;
  request?: string;
  /* The words as they were and as they are, for the drawn difference. */
  from: string;
  to: string;
}

/* One post of a thread: its words, with the emoji picker and the count beside them. */
function ThreadWords({ value, label, onChange, overAt, readOnly, count }: {
  value: string; label: string; onChange(text: string): void; overAt: number; readOnly?: boolean; count?: ReactNode;
}) {
  const field = useRef<HTMLTextAreaElement>(null);
  return (
    <>
      <EditableText ref={field} value={value} label={label} onChange={onChange} overAt={overAt} readOnly={readOnly} placeholder="Next post in the thread" className="text-[16px] leading-6" />
      <div className="mt-1 flex items-center justify-between gap-2">
        {count ?? <span />}
        {!readOnly && <EmojiButton field={field} value={value} onChange={onChange} label={`Add an emoji to ${label}`} />}
      </div>
    </>
  );
}

/* Said of a network's send that is not on record as gone out. */
const outcomeOf = (t: Target) => t.state === "previewed" ? PREVIEWED : t.state === "failed" ? "Failed" : t.state === "unsure" ? "Not confirmed" : "Not sent";

type EmailWords = Pick<EmailDraft, "subject" | "previewText" | "blocks">;
const emailWords = ({ subject, previewText, blocks }: EmailDraft): EmailWords => ({ subject, previewText, blocks });
const waitingEmail = (email?: EmailDraft): email is EmailDraft & { state: "awaiting_approval" | "embargoed" } =>
  email?.state === "awaiting_approval" || email?.state === "embargoed";
const emailSourceOf = (doc: PostDoc) => JSON.stringify([
  doc.text.trim() || Object.values(doc.edits).find((text) => text?.trim())?.trim() || "", normalizeLink(doc.link),
]);

export function Composer(props: ComposerProps) {
  const { client, accounts, brand, mode, backLabel, readOnly, savedStatus = "draft", onSave, onPrimary, skipLabel, onSkip, canChange = true, menu, extra, placeholder, canAttach: mayAttach = true, measureMedia = measure } = props;
  const table = useNetworkRules(client);
  const [doc, setDoc] = useState<PostDoc>(props.doc);
  const [baseline, setBaseline] = useState<PostDoc>(props.doc);
  const [active, setActive] = useState<Platform>(() => props.doc.targets.find((t) => t.on)?.platform ?? props.doc.targets[0]?.platform ?? "x");
  const [pending, setPending] = useState<Pending | null>(null);
  const [asking, setAsking] = useState(false);
  const [askError, setAskError] = useState("");
  const [changing, setChanging] = useState(false);
  const [picking, setPicking] = useState(false);
  /* Files on their way to the engine, why one could not be added, and a file being dragged over the post. */
  const [adding, setAdding] = useState(0);
  const [addErrors, setAddErrors] = useState<string[]>([]);
  const [over_, setOver] = useState(false);
  const fileInput = useRef<HTMLInputElement>(null);
  const byAddress = useRef<HTMLDivElement>(null);
  const saveOnRender = useRef<MediaAction | null>(null);
  const [altPlatform, setAltPlatform] = useState<Platform | null>(null);
  const [linkOpen, setLinkOpen] = useState(props.doc.wants === "link");
  const [leaving, setLeaving] = useState<((go: boolean) => void) | null>(null);
  const [saving, setSaving] = useState<"idle" | "saving" | "failed">("idle");
  const [saveError, setSaveError] = useState("");
  const [savedAt, setSavedAt] = useState("");
  const [actionError, setActionError] = useState("");
  const [busy, setBusy] = useState(false);
  const [email, setEmail] = useState(props.email);
  const emailRef = useRef(email);
  const [emailSource, setEmailSource] = useState(() => emailSourceOf(props.doc));
  const [emailTimeEdit, setEmailTimeEdit] = useState<string>();
  const emailTimeRef = useRef<string | undefined>(undefined);
  const [words, setWords] = useState<EmailWords | undefined>(() => email && emailWords(email));
  const wordsRef = useRef(words);
  wordsRef.current = words;
  const [lookingAtEmail, setLookingAtEmail] = useState(false);
  const [emailAccounts, setEmailAccounts] = useState<EmailAccount[]>();
  const [emailAudiences, setEmailAudiences] = useState<{ client: DaemonClient; accountId: string; data: EmailAudiences }>();
  const [emailBusy, setEmailBusy] = useState(false);
  const emailWorking = useRef(false);
  const submitting = useRef(false);
  const emailActive = lookingAtEmail && !!email && email.state !== "skipped";
  const previewAccount = emailActive ? email?.accountId : undefined;
  const audienceData = emailAudiences?.client === client && emailAudiences?.accountId === previewAccount
    ? emailAudiences?.data : undefined;
  const emailAudience = audienceData?.audiences.find((a) => a.id === email?.audienceId);
  const emailWaiting = waitingEmail(email);
  const emailCancelable = canCancelEmail(email);
  const emailChanged = emailWaiting && (email.sourceChanged || (mode === "schedule" && emailSource !== emailSourceOf(doc)));
  const emailProblem = emailChanged ? "The post changed after Encore wrote its email. Skip the email and add it again to use the new words."
    : emailWaiting && email.state === "embargoed" ? "The email is held. Open Email to see what needs attention."
    : emailWaiting && (!email.audienceId || !email.sender.email || !email.sender.name) ? "Set up the email audience and sender in Accounts."
    : emailWaiting && emailTimeEdit !== undefined && Number.isNaN(new Date(emailTimeEdit).getTime()) ? "Choose a time for the email." : "";
  const offerEmail = !!props.onDraftEmail && !readOnly;
  useEffect(() => {
    if (!offerEmail || !client?.mediaEmail) return;
    let current = true;
    client.mediaEmail().then(({ accounts }) => {
      if (current) setEmailAccounts(accounts.filter((a) => a.state === "connected"));
    }, () => { if (current) setEmailAccounts(undefined); });
    return () => { current = false; };
  }, [client, offerEmail]);
  useEffect(() => {
    if (audienceData || !previewAccount || !client?.mediaEmailAudiences) return;
    let current = true;
    client.mediaEmailAudiences(previewAccount).then((data) => {
      if (current) setEmailAudiences({ client, accountId: previewAccount, data });
    }, () => {});
    return () => { current = false; };
  }, [client, previewAccount, audienceData]);
  const statusId = useId();
  const textRef = useRef<HTMLTextAreaElement>(null);
  const moreMenu = useRef<HTMLDivElement>(null);
  const altBox = useRef<HTMLDivElement>(null);
  const linkButton = useRef<HTMLButtonElement>(null);
  const linkBox = useRef<HTMLLabelElement>(null);
  const docRef = useRef(doc);
  docRef.current = doc;
  const baselineRef = useRef(baseline);
  baselineRef.current = baseline;
  /* Writes to the engine go one after another: a save, a final Approve or Schedule, and the next save each wait for
     the one before, and each reads the post as it stands when its turn comes. */
  const chain = useRef<Promise<unknown>>(Promise.resolve());
  const captureAction = useCaptureMediaAction(client);
  const enqueue = useCallback(<T,>(job: (action: MediaAction) => Promise<T>, action = captureAction()): Promise<T | undefined> => {
    const turn = chain.current.then(async () => {
      if (!action.canWrite() && !(await action.acceptReply())) return;
      if (action.canWrite()) return job(action);
    }).catch(async (error: unknown) => {
      if (await action.acceptReply()) throw error;
      return undefined;
    });
    chain.current = turn.catch(() => undefined);
    return turn;
  }, [captureAction]);

  const dirty = !readOnly && !!onSave && !sameDoc(doc, baseline) && !isEmptyDoc(doc);
  const checks = useMemo(() => checkNetworks(doc, table, props.drafted), [doc, table, props.drafted]);
  /* Every connected network has a tab, on this post or not; so has one the post already names, and one being looked at.
     Looking at a network with no account is its own choice: it puts nothing on the post. */
  const linked = props.connected ?? accounts.map((a) => a.platform);
  const [looking, setLooking] = useState<Platform | null>(null);
  // a post that has gone out offers no network it did not go to
  const networks = ALL_PLATFORMS.filter((p) => props.sent ? doc.targets.some((t) => t.platform === p && t.on)
    : linked.includes(p) || p === looking || doc.targets.some((t) => t.platform === p));
  const [chosen, setChosen] = useState<Partial<Record<Platform, FormatId>>>({});
  const [width, setWidth] = useState<Width>("desktop");
  // Shorten goes to the first network that is too long and has a cut that fits, and that same network is what it cuts
  const status = useMemo(
    () => statusLine(doc, table, (p) => {
      const rule = rulesOf(table, p);
      return !!shortenText(p, textFor(doc, p), rule.maxChars, linkFor(rule, linkOf(doc, p)));
    }, props.drafted, emailWaiting),
    [doc, table, props.drafted, emailWaiting],
  );
  const socialCount = activeTargets(doc).length;
  const blocked = readOnly || (socialCount > 0 && !status.ok) || (!socialCount && !emailWaiting)
    || !!emailProblem
    || busy || emailBusy || adding > 0;
  // a network taken off the post, however it was, gives the screen to one the post still goes to
  const still = activeTargets(doc);
  const gone = !readOnly && doc.targets.some((t) => t.platform === active && !t.on) && still.length > 0;
  const platform = looking ?? (gone ? still[0].platform : networks.includes(active) ? active : networks[0] ?? active);
  const rules = rulesOf(table, platform);
  const here = doc.targets.find((t) => t.platform === platform);
  /* Whether this post can be sent to the network on screen; where it cannot (the morning review holds only what was
     drafted) it is a preview only, and nothing typed there would go anywhere. */
  const sendable = !!here || accounts.some((a) => a.platform === platform);
  const unavailable = readOnly || (emailBusy && !emailWaiting) || (!sendable && !!doc.own);
  const locked = unavailable || busy;
  /* Where each network keeps its own picture and title (the morning review), one is added only to a network that takes
     it, and a post is not threaded: the network's version is the one that was drafted. */
  const perNetwork = !!doc.own?.[platform];
  const canAttach = mayAttach && !locked && (!perNetwork || rules.need !== "none");

  const onEmailChanged = props.onEmailChanged;
  const adoptEmail = useCallback((next: EmailDraft) => {
    emailRef.current = next;
    setEmail(next);
    onEmailChanged?.(next);
  }, [onEmailChanged]);

  /* Keeps the post as it stands. Called when the person leaves a field, changes network, keeps a change, closes
     Change, or leaves; never on a clock. */
  const save = useCallback(async (action?: MediaAction): Promise<boolean> => (await enqueue(async ({ acceptReply }) => {
    const d = docRef.current;
    if (!onSave || readOnly || sameDoc(d, baselineRef.current) || isEmptyDoc(d)) return true;
    const emailOnly = activeTargets(d).length === 0 && (canCancelEmail(emailRef.current) || waitingEmail(emailRef.current));
    if (savedStatus === "scheduled" && !emailOnly && !statusLine(d, table, undefined, props.drafted).ok) return false;
    setSaving("saving");
    try {
      const kept = await onSave(d);
      if (!(await acceptReply())) {
        setSaving("idle");
        return false;
      }
      const currentEmail = emailRef.current;
      if (kept && currentEmail && kept.id === currentEmail.id && kept.revision > currentEmail.revision) adoptEmail(kept);
      baselineRef.current = d;
      setBaseline(d);
      setSavedAt(formatTime(new Date()));
      setSaving("idle");
      return true;
    } catch (error) {
      if (!(await acceptReply())) {
        setSaving("idle");
        return false;
      }
      setSaveError(error instanceof Error && error.message ? error.message : "Not saved");
      setSaving("failed");
      return false;
    }
  }, action)) ?? false, [adoptEmail, enqueue, onSave, readOnly, savedStatus, table, props.drafted]);

  /* Leaving with changes that are not saved asks first. */
  const asking_ = useRef<Promise<boolean> | null>(null);
  const askLeave = useCallback((): Promise<boolean> => {
    // one question at a time: a second way out asks the same one
    asking_.current ??= new Promise<boolean>((resolve) => {
      setLeaving(() => (go: boolean) => { asking_.current = null; setLeaving(null); resolve(go); });
    });
    return asking_.current;
  }, []);
  useUnsavedGuard(dirty, askLeave);

  const leave = async () => {
    if (dirty && !(await askLeave())) return;
    props.onBack();
  };
  const resolveLeave = async (choice: "save" | "leave" | "stay") => {
    const done = leaving;
    if (!done) return;
    if (choice === "save") done(await save());
    else done(choice === "leave");
  };

  const edit = (change: (d: PostDoc) => PostDoc) => setDoc((d) => change(d));

  /* Typing into the words is keeping the change: from then on Undo has nothing of Media's to put back. */
  const setText = (value: string) => {
    setPending(null);
    edit((d) => d.edits[platform] !== undefined ? { ...d, edits: { ...d.edits, [platform]: value } } : { ...d, text: value });
  };
  const hasOwn = doc.edits[platform] !== undefined;
  const toggleOwn = () => {
    edit((d) => {
      if (d.edits[platform] !== undefined) {
        const { [platform]: _drop, ...rest } = d.edits;
        return { ...d, edits: rest };
      }
      return { ...d, edits: { ...d.edits, [platform]: textFor(d, platform) } };
    });
    void save();
  };

  const target = (p: Platform, change: Partial<Target>) => edit((d) => {
    const found = d.targets.find((t) => t.platform === p);
    if (found) return { ...d, targets: d.targets.map((t) => t.platform === p ? { ...t, ...change } : t) };
    const account = accounts.find((a) => a.platform === p);
    const base = d.targets.find((t) => t.on) ?? d.targets[0];
    const fresh: Target = { platform: p, on: true, accountId: account?.id, handle: account?.handle, name: account?.name, followers: account?.followers, date: base?.date ?? "", time: base?.time ?? "09:00", ...change };
    return { ...d, targets: [...d.targets, fresh] };
  });
  const decideEmail = async (decision: EmailDecision, { canWrite, acceptReply }: MediaAction) => {
    const current = emailRef.current;
    if (!current || !client) return;
    if (!canWrite()) throw new Error("Encore could not keep the email version.");
    const next = await client.decideMediaEmail(current.id, current.revision, decision);
    if (await acceptReply()) adoptEmail(next);
  };
  const saveEmail = async (action: MediaAction) => {
    const current = emailRef.current;
    const edited = wordsRef.current;
    if (!current || !edited || !waitingEmail(current) || JSON.stringify(edited) === JSON.stringify(emailWords(current))) return;
    await decideEmail({ action: "edit", ...edited }, action);
  };
  const saveEmailTime = async (action: MediaAction) => {
    const edited = emailTimeRef.current;
    const current = emailRef.current;
    if (!waitingEmail(current) || edited === undefined) return;
    const at = new Date(edited);
    if (!edited || Number.isNaN(at.getTime())) throw new Error("Choose a time for the email.");
    if (edited !== emailLocalTime(current.at)) await decideEmail({ action: "plan", at: at.toISOString() }, action);
    if (await action.acceptReply() && emailTimeRef.current === edited) {
      emailTimeRef.current = undefined;
      setEmailTimeEdit(undefined);
    }
  };
  const keepEmailTime = () => { void enqueue(saveEmailTime).catch((error: Error) => setActionError(error.message)); };
  const emailAction = async (work: (action: MediaAction) => Promise<void>) => {
    if (emailWorking.current) return;
    emailWorking.current = true;
    setEmailBusy(true);
    setActionError("");
    try {
      await enqueue(work);
    } catch (error) {
      setActionError(error instanceof Error ? error.message : "Encore could not keep the email version.");
    } finally {
      emailWorking.current = false;
      setEmailBusy(false);
    }
  };
  const addEmail = (account: EmailAccount) => void emailAction(async ({ acceptReply }) => {
    const shown = docRef.current;
    if (isEmptyDoc(shown)) throw new Error("Write the post before adding its email version.");
    const next = await props.onDraftEmail?.(shown, account.id);
    if (!next || !(await acceptReply())) return;
    adoptEmail(next);
    setWords(emailWords(next));
    setEmailSource(emailSourceOf(shown));
    emailTimeRef.current = undefined;
    setEmailTimeEdit(undefined);
    setLookingAtEmail(true);
    if (mode === "schedule") {
      baselineRef.current = shown;
      setBaseline(shown);
    }
  });
  const sameTime = () => edit((d) => {
    const first = d.targets.find((t) => t.on);
    return first ? { ...d, targets: d.targets.map((t) => ({ ...t, date: first.date, time: first.time })) } : d;
  });
  const now = () => {
    const d = new Date();
    const pad = (n: number) => String(n).padStart(2, "0");
    const date = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
    const time = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
    return { ...docRef.current, targets: docRef.current.targets.map((t) => ({ ...t, date, time })) };
  };

  const run = async (next: PostDoc) => {
    if (!onPrimary || submitting.current) return;
    submitting.current = true;
    setBusy(true);
    setActionError("");
    try {
      await enqueue(async (action) => {
        await saveEmail(action);
        if (!(await action.acceptReply())) return;
        await saveEmailTime(action);
        if (!(await action.acceptReply())) return;
        if (!action.canWrite()) throw new Error("That did not go through. The post is still here.");
        const email = emailRef.current;
        if (waitingEmail(email)) await onPrimary(next, email);
        else await onPrimary(next);
        if (!(await action.acceptReply())) return;
        baselineRef.current = next;
        setBaseline(next);
      });
    } catch (e) {
      setActionError(e instanceof Error && e.message ? e.message : "That did not go through. The post is still here.");
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  };
  const primary = () => { if (!blocked) void run(docRef.current); };
  const postNow = () => { const next = now(); setDoc(next); if (!blocked && statusLine(next, table, undefined, props.drafted).ok) void run(next); };

  /* Ask Media (and Shorten): the change is made at once and shown, and the person keeps it or undoes it. */
  const change = (request: string | undefined, summaryFor: (from: string, to: string) => string, make: () => Promise<string | null>) => async () => {
    const before = docRef.current;
    const from = textFor(before, platform);
    setAskError("");
    setAsking(true);
    try {
      const to = await make();
      if (to === null || to === from) { setAskError(to === null ? "Encore could not change it just now." : "That is how it already reads."); return; }
      if (docRef.current !== before && textFor(docRef.current, platform) !== from) return;  // the person kept typing
      const prevOwn = docRef.current.edits[platform];
      setDoc((d) => d.edits[platform] !== undefined ? { ...d, edits: { ...d.edits, [platform]: to } } : { ...d, text: to });
      setPending({ platform, own: prevOwn !== undefined, prevOwn, summary: summaryFor(from, to), request, from, to });
    } catch {
      setAskError("Encore could not change it just now.");
    } finally {
      setAsking(false);
    }
  };
  const askEngine = props.ask ?? (client ? async (text: string, request: string, p: Platform) => (await client.askMediaComposer({ text, request, platform: p })).text : undefined);
  const onAsk = (request: string) => {
    if (!askEngine) return;
    void change(request, describeChange, async () => askEngine(textFor(docRef.current, platform), request, platform))();
  };
  const shorten = () => {
    const cut = status.fix;
    if (!cut) return;
    const tab = cut;
    setLooking(null);
    setActive(tab);
    const d = docRef.current;
    const text = textFor(d, tab);
    const rule = rulesOf(table, tab);
    const short = shortenText(tab, text, rule.maxChars, linkFor(rule, linkOf(d, tab)));
    if (!short) return;
    // a shortened network gets its own words, so the others keep theirs
    setDoc((now) => ({ ...now, edits: { ...now.edits, [tab]: short.text } }));
    setPending({ platform: tab, own: true, prevOwn: d.edits[tab], summary: `Shortened for ${rulesOf(table, tab).name}`, from: text, to: short.text });
  };
  const keep = () => { setPending(null); void save(); };
  const undo = () => {
    if (!pending) return;
    const { platform: p, own, prevOwn, from } = pending;
    setDoc((d) => {
      if (!own) return { ...d, text: from };
      const { [p]: _gone, ...rest } = d.edits;
      return { ...d, edits: prevOwn === undefined ? rest : { ...rest, [p]: prevOwn } };
    });
    setPending(null);
  };

  const insert = (char: "#" | "@") => {
    const box = textRef.current;
    const value = textFor(docRef.current, platform);
    const at = box ? box.selectionStart : value.length;
    const lead = at > 0 && !/\s/.test(value[at - 1]) ? " " : "";
    if (typeInto(box, `${lead}${char}`, at)) return;
    setText(`${value.slice(0, at)}${lead}${char}${value.slice(at)}`);
    box?.focus();
  };

  /* A picture, video or title belongs to the network on screen where the post keeps one for each (the morning review). */
  const addMedia = (item: Attached, on: Platform = platform, action = captureAction()) => {
    edit((d) => withAssets(d, on, (a) => ({ ...a, media: [...a.media, item].slice(-4) })));
    measureMedia(drawnAt(item.url), item.kind, (size) => {
      const adopt = () => edit((d) => withAssets(d, on, (a) => ({ ...a, media: a.media.map((m) => m.url === item.url ? { ...m, ...size } : m) })));
      if (action.canWrite()) adopt();
      else void action.acceptReply().then((keep) => { if (keep) adopt(); });
    });
    // saved once the post holds it: a file arrives outside an event, before the next render
    saveOnRender.current = action;
  };
  useEffect(() => {
    const action = saveOnRender.current;
    saveOnRender.current = null;
    if (action) void save(action);
  }, [doc, save]);

  /* Picked, dropped or pasted files: each goes to the engine, then on the post, in the order they were given. */
  const addFiles = async (files: File[]) => {
    const action = captureAction();
    const on = platform;
    const taken = files.filter(isPictureOrVideo);
    // every file that is refused is named with why, and the rest are still added
    const refuse = (file: File, why: string) => setAddErrors((lines) => [...lines, `${file.name}: ${why}`]);
    setAddErrors([]);
    for (const file of files) if (!isPictureOrVideo(file)) refuse(file, "Only pictures and videos can be added.");
    if (!client || !taken.length || !action.canWrite()) return;
    setPicking(false);
    setAdding((n) => n + 1);
    for (const file of taken) {
      try {
        const added = await addFile(client, file, action);
        if (!added || !(await action.acceptReply())) break;
        addMedia(added, on, action);
      } catch (e) {
        if (!(await action.acceptReply())) break;
        refuse(file, e instanceof Error && e.message ? e.message : "That file could not be added.");
      }
    }
    setAdding((n) => n - 1);
  };
  /* The system's file picker; without a daemon there is nowhere to keep a file, so an address is asked for. */
  const pickFile = () => (client ? fileInput.current?.click() : setPicking(true));
  const removeMedia = (url: string) => { const on = platform; edit((d) => withAssets(d, on, (a) => ({ ...a, media: a.media.filter((m) => m.url !== url) }))); void save(); };
  const setAlt = (index: number, alt: string) => {
    edit((d) => withAssets(d, platform, (a) => ({ ...a, media: a.media.map((m, i) => i === index ? { ...m, alt } : m) })));
  };
  const setTitle = (title: string) => { const on = platform; edit((d) => withAssets(d, on, (a) => ({ ...a, title }))); };

  const mine = mediaOf(doc, platform);
  /* A drafted version (the morning review) shows the picture it was drafted with; where the network takes none, the
     status line says it is not posted there. */
  const shown = useDrawn(client, perNetwork ? mine : mediaFor(rules, mine));
  const pictures = mine.flatMap((item, index) => item.kind === "image" ? [{ item, index }] : []);
  const altOpen = altPlatform === platform && pictures.length > 0;
  const closeAlt = () => { setAltPlatform(null); void save(); };
  useDismiss(altOpen, closeAlt, moreMenu, altBox);
  useDismiss(linkOpen, () => { setLinkOpen(false); void save(); }, linkButton, linkBox);
  const account = here ?? accounts.find((a) => a.platform === platform);
  const who = { name: account?.name ?? brand, handle: account?.handle, followers: account?.followers };
  const link = linkFor(rules, linkOf(doc, platform));
  const post = { media: shown, link: normalizeLink(link), thread: doc.thread, wants: doc.wants };
  const formats = formatsFor(platform, rules);
  const format = formats.find((f) => f.id === chosen[platform])?.id ?? defaultFormat(platform, formats, post);
  /* A thread changes how the whole post goes out, so one is begun only on a network the post goes to. */
  const threads = !!here?.on && formats.some((f) => f.id === "thread");
  const need = format === "thread" && !doc.thread.length && !here?.on
    ? { message: `Put ${rules.name} on this post to write a thread.`, attach: false }
    : needFor(format, post);
  const note = need ? undefined : formatNote(format, post);
  const narrow = width === "phone" && widthMatters(platform, format);
  const text = textFor(doc, platform);
  const over = rules.maxChars && !isDrafted(doc, platform, props.drafted) ? overflowFrom(platform, text, link, rules.maxChars) : -1;
  const diff = pending && pending.platform === platform ? diffWords(pending.from, pending.to) : undefined;
  const Preview = previewFor(platform);
  const empty = doc.text.trim() === "" && Object.keys(doc.edits).length === 0;
  /* Nothing written, attached or threaded yet: the card shows the way in, not problems. */
  const blank = empty && mine.length === 0 && doc.thread.length === 0 && !readOnly;
  /* A thread is handed to the person to send, so a date and time cannot be promised for it. */
  const threaded = doc.thread.some((part) => part.trim() !== "");
  const fill = (words: string) => {
    // an answer that arrives after the person has written something of their own is left out
    const now = docRef.current;
    if (now.text.trim() !== "" || Object.values(now.edits).some((t) => t?.trim())) return;
    setText(words);
    void save();
    textRef.current?.focus();
  };

  const body = (
    <EditableText
      ref={textRef}
      value={text}
      label={`Post text for ${rules.name}`}
      onChange={setText}
      overAt={over}
      diff={diff}
      readOnly={locked}
      placeholder={placeholder ?? "What do you want to say?"}
      className="m-editor-main"
    />
  );

  // the posts of a thread are written in its preview, so adding one opens it
  const addToThread = () => {
    setChosen((c) => ({ ...c, [platform]: "thread" }));
    edit((d) => ({ ...d, thread: [...d.thread, ""] }));
  };
  const menuActions: MenuActions = {
    onThread: mayAttach && !perNetwork && threads ? addToThread : undefined,
    onAltText: canAttach && pictures.length > 0 ? () => setAltPlatform(platform) : undefined,
    onPostNow: onPrimary && canChange && !threaded ? postNow : undefined,
    onDuplicate: menu?.onDuplicate ? () => { void menu.onDuplicate?.(docRef.current); } : undefined,
    // Delete waits for any save still out, so it finds the post that save made
    onDelete: menu?.onDelete ? () => { void enqueue(async () => { await menu.onDelete?.(); }); } : undefined,
  };
  const saveNote = saving === "failed" ? saveError : saving === "saving" ? "Saving" : savedAt ? `Saved ${savedAt}` : "";
  /* A draft started to go with a picture or video asks for it when the preview has no slot. */
  const wanted = (doc.wants === "image" || doc.wants === "video") &&
    (rules.need === "none" || rules.need === "optional") && mine.length === 0 ? doc.wants : undefined;
  const noun = wanted === "image" ? "a picture" : wanted === "video" || (rules.kinds.length === 1 && rules.kinds[0] === "video") ? "a video" : "a picture or video";

  const missed = props.sent ? still.filter((t) => t.state !== "sent" && t.state !== "previewed") : [];
  const tabs = networks.map((p) => ({
    platform: p,
    on: still.some((t) => t.platform === p),
    connected: linked.includes(p) || doc.targets.some((t) => t.platform === p),
    sendable: accounts.some((a) => a.platform === p) || doc.targets.some((t) => t.platform === p),
    // once it has gone out, the only thing to look at is a send that did not happen
    problems: props.sent ? missed.filter((t) => t.platform === p).map(outcomeOf)
      : blank ? [] : checks.find((c) => c.platform === p)?.problems ?? [],
  }));
  const sends = doc.targets.filter((t) => t.on && t.state === "sent");
  const sentSummary = [
    sends.length ? `Sent ${whenSummary({ ...doc, targets: sends })}` : "",
    ...still.filter((t) => t.state === "previewed").map((t) => `${PREVIEWED} on ${PLATFORM_NAMES[t.platform]}`),
    ...missed.map((t) => `${outcomeOf(t)} on ${PLATFORM_NAMES[t.platform]}`),
  ].filter(Boolean).join(" · ");
  const pick = (p: Platform) => { setLookingAtEmail(false); if (p !== looking) setLooking(null); setActive(p); void save(); };
  const byline = (typeof props.byline === "function" ? props.byline(doc) : props.byline) ??(empty ? `New post for ${brand}` : `Post for ${brand}`);
  const emailTime = email?.dueAt ?? email?.at;
  const emailWhen = emailTime ? localParts(emailTime) : null;
  const [emailDate = "", emailClock = ""] = (emailTimeEdit ?? emailLocalTime(emailTime ?? null)).split("T");
  const canChangeSocial = canChange && !threaded && !readOnly;
  const canChangeEmail = emailWaiting && !readOnly;
  const emailOffered = offerEmail && (!email || email.state === "skipped") && !emailBusy;

  return (
    <div data-composer data-mode={mode} className="flex h-full min-h-0 flex-col">
      <div className="flex items-center gap-3 px-7 pt-2.5">
        <button type="button" aria-label={`Back to ${backLabel}`} onClick={() => void leave()} className="inline-flex items-center gap-2 rounded-lg px-1.5 py-1 text-[13px] text-ink-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-branch">
          <ArrowLeftIcon size={16} />
          {backLabel}
        </button>
        <span className="flex-1" />
        {props.links}
        {saveNote &&<span data-save-state={saving} aria-live="polite" className={`text-sm ${saving === "failed" ? "text-fail" : "text-ink-3"}`}>{saveNote}</span>}
        {!readOnly && <div ref={moreMenu}><MoreMenu actions={menuActions} hasPicture={pictures.length > 0} /></div>}
      </div>

      {/* room as tall as the footer below (77px) after the last thing, so it scrolls well clear of it */}
      <div className="min-h-0 flex-1 overflow-y-auto px-8 pb-[77px]">
        <div className="mx-auto w-full max-w-[680px]">
          {/* where the two don't fit side by side the networks drop under the byline, which is never cut short */}
          <div className="mt-2.5 flex flex-wrap items-center justify-between gap-x-3 gap-y-2 px-1">
            <h1 className="min-w-0 text-[13px] font-normal text-ink-2">{byline}</h1>
            <div className="relative ml-auto shrink-0">
              <NetworkSwitcher
                tabs={tabs}
                active={platform}
                table={table}
                onPick={pick}
                onSet={(p, on) => { setLookingAtEmail(false); setLooking(null); target(p, { on }); setActive(p); }}
                readOnly={readOnly}
                unavailable={sendable ? undefined : linked.includes(platform) ? `Nothing was drafted for ${rules.name} this time.` : `${rules.name} isn’t connected.`}
                formats={formats}
                format={format}
                onFormat={(id) => setChosen((c) => ({ ...c, [platform]: id as FormatId }))}
                width={widthMatters(platform, format) ? width : undefined}
                onWidth={setWidth}
                unconnected={props.sent ? [] : ALL_PLATFORMS.filter((p) => !linked.includes(p))}
                onPreview={(p) => { setLookingAtEmail(false); setLooking(p); }}
                onAccounts={props.onAccounts}
                email={{
                  selected: emailActive, added: !!email && email.state !== "skipped",
                  pick: () => { setLookingAtEmail(true); void save(); },
                  options: emailOffered ? emailAccounts?.map((a) => ({
                    id: a.id, label: emailAccounts.length === 1 ? "Email newsletter" : `Email newsletter · ${a.name}`,
                    add: () => addEmail(a),
                  })) : undefined,
                  connect: emailOffered && emailAccounts?.length === 0 ? props.onAccounts : undefined,
                }}
              />
            </div>
          </div>

          {emailActive && email && words ? (
            <section id={statusId} data-email-version aria-label="Email version">
              <EmailPreview draft={email} audience={emailAudience} {...words} preview={words.previewText}
                readOnly={!emailWaiting || !!readOnly || busy}
                setSubject={(subject) => setWords({ ...words, subject })}
                setPreview={(previewText) => setWords({ ...words, previewText })}
                setBlocks={(update) => setWords({ ...words, blocks: update(words.blocks) })}
                saveWords={() => { void enqueue(saveEmail).catch((error: Error) => setActionError(error.message)); }} />
              {(emailChanged || email.note || email.reasons.length > 0) && <p className="mt-2 text-sm text-fail">{[emailChanged && emailProblem, email.note, ...email.reasons].filter(Boolean).join(" ")}</p>}
              {emailWaiting && (!email.audienceId || !email.sender.email || !email.sender.name) && props.onAccounts && (
                <button type="button" className={`${button} mt-3`} onClick={props.onAccounts}>Set up the email audience and sender</button>
              )}
            </section>
          ) : <>
          <div
            data-card
            data-blank={blank ? "" : undefined}
            data-drop={over_ ? "" : undefined}
            onBlur={(e) => { if (!e.currentTarget.contains(e.relatedTarget as Node | null)) void save(); }}
            onDragOver={(e) => { if (!canAttach || !carriesFiles(e.dataTransfer)) return; e.preventDefault(); setOver(true); }}
            onDragLeave={(e) => { if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setOver(false); }}
            onDrop={(e) => { setOver(false); if (!canAttach || !carriesFiles(e.dataTransfer)) return; e.preventDefault(); void addFiles([...e.dataTransfer.files]); }}
            onPaste={(e) => {
              // only a picture or video is taken from the clipboard; words paste into the field as ever
              const files = [...(e.clipboardData?.files ?? [])].filter(isPictureOrVideo);
              if (!canAttach || !client || !files.length) return;
              e.preventDefault();
              void addFiles(files);
            }}
            className="mt-4 rounded-[var(--m-r-lg)] border border-transparent bg-[var(--card)] p-6 shadow-[var(--m-shadow)] data-[drop]:border-dashed data-[drop]:border-ink-3 data-[drop]:bg-surface-2"
          >
            {networks.length === 0 ? (
              offerEmail || email ? (
                <EditableText ref={textRef} value={doc.text} label="Post text" onChange={(value) => edit((d) => ({ ...d, text: value }))}
                  placeholder={placeholder ?? "What do you want to say?"} readOnly={locked} className="m-editor-main" />
              ) : <p className="text-ink-2">Choose where this post goes.</p>
            ) : (
              <RemoveMedia.Provider value={canAttach && !readOnly ? removeMedia : undefined}>
              <div data-format={format} data-width={narrow ? "phone" : "desktop"} className={narrow ? "mx-auto max-w-[375px] rounded-[var(--m-r-lg)] border border-line px-6 py-5" : ""}>
                <PostedAt.Provider value={!props.sent || !here ? undefined : here.state === "sent" ? whenSummary({ ...doc, targets: [here] }) : outcomeOf(here)}>
                <Preview
                  platform={platform}
                  rules={rules}
                  account={who}
                  body={body}
                  link={post.link}
                  linkTitle={props.linkTitle?.(post.link)}
                  media={shown}
                  title={titleOf(doc, platform)}
                  onTitle={readOnly || !canAttach ? undefined : setTitle}
                  extra={extra?.(platform)}
                  onAttach={canAttach && !readOnly ? pickFile : undefined}
                  format={format}
                  need={need}
                />
                </PostedAt.Provider>
              </div>
              </RemoveMedia.Provider>
            )}
            {note && <p data-format-note className="mt-3 text-center text-xs text-ink-3">{note}</p>}
            {format === "thread" && doc.thread.length > 0 && (
              <ol aria-label="Thread" className="mt-5 space-y-4 border-t border-line pt-4">
                {doc.thread.map((part, i) => {
                  const cap = rules.maxChars;
                  const used = countFor(platform, part);
                  return (
                    <li key={i} data-thread-post className="flex gap-3">
                      <Avatar name={who.name} size={44} />
                      <div className="min-w-0 flex-1">
                        <p className="flex items-baseline gap-1.5 whitespace-nowrap text-[15px]">
                          <span className="font-semibold text-ink">{who.name}</span>
                          <span className="min-w-0 truncate text-ink-3">{who.handle}</span>
                        </p>
                        <ThreadWords
                          value={part}
                          label={`Post ${i + 2} of the thread`}
                          onChange={(value) => edit((d) => ({ ...d, thread: d.thread.map((p, j) => j === i ? value : p) }))}
                          overAt={cap ? overflowFrom(platform, part, "", cap) : -1}
                          readOnly={readOnly || busy || !threads}
                          count={cap > 0 ? <p data-count={used} className={`text-xs ${used > cap ? "text-fail" : "text-ink-3"}`}>{used} of {cap}</p> : undefined}
                        />
                      </div>
                      {/* dropping a reply is always possible: it is the way back from a thread the post can no longer carry */}
                      {!readOnly && <button type="button" aria-label={`Remove post ${i + 2}`} onClick={() => { edit((d) => { const thread = d.thread.filter((_, j) => j !== i); return { ...d, thread, wants: d.wants === "thread" && !thread.length ? undefined : d.wants }; }); void save(); }} className="self-start text-ink-3 hover:text-ink">×</button>}
                    </li>
                  );
                })}
              </ol>
            )}
            {/* The preview shows the first attachment. Keep the rest accessible for removal. */}
            {mine.length > (shown.length ? 1 : 0) && !readOnly && canAttach && (
              <ul className="mt-4 flex flex-wrap gap-2" aria-label="Attached">
                {mine.slice(shown.length ? 1 : 0).map((m) => (
                  <li key={m.url} className="flex items-center gap-2 rounded-lg border border-line px-2.5 py-1 text-sm text-ink-2">
                    <ImageIcon size={14} />
                    <span className="max-w-[16rem] truncate">{m.kind === "video" ? "Video" : "Picture"}: {isLocal(m.url) ? "from this computer" : m.url.replace(/^https:\/\//, "")}</span>
                    <button type="button" onClick={() => removeMedia(m.url)} aria-label={`Remove ${m.kind}`} className="text-ink-3 hover:text-ink">×</button>
                  </li>
                ))}
              </ul>
            )}
            {altOpen && (
              <div ref={altBox} className="mt-3 space-y-2">
                {pictures.map(({ item, index }, picture) => (
                  <label key={`${item.url}:${index}`} className="block text-sm text-ink-2">
                    {pictures.length === 1 ? "Describe the picture" : `Describe picture ${picture + 1}`}
                    <input
                      autoFocus={picture === 0}
                      readOnly={busy}
                      value={item.alt ?? ""}
                      onChange={(e) => setAlt(index, e.target.value)}
                      onBlur={() => void save()}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") { e.preventDefault(); closeAlt(); textRef.current?.focus(); }
                      }}
                      className="mt-1.5 w-full rounded-lg border border-line-strong bg-transparent px-2.5 py-1.5 text-sm text-ink outline-none focus-visible:border-ink-3"
                    />
                  </label>
                ))}
              </div>
            )}
            {linkOpen && (
              <label ref={linkBox} className="mt-3 block text-sm text-ink-2">
                Link
                <input autoFocus readOnly={busy} value={linkOf(doc, platform)} onChange={(e) => { const on = platform; const link = e.target.value; edit((d) => (d.own?.[on] ? withAssets(d, on, (a) => ({ ...a, link })) : { ...d, link })); }} onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); void save(); setLinkOpen(false); textRef.current?.focus(); } }} placeholder="https://" className="mt-1.5 w-full rounded-lg border border-line-strong bg-transparent px-2.5 py-1.5 text-sm text-ink outline-none focus-visible:border-ink-3" />
              </label>
            )}
            {(blank || wanted) && canAttach && (
              <button type="button" data-wants={wanted} onClick={pickFile} className="mt-5 flex h-[127px] w-full items-center justify-center gap-2.5 rounded-2xl border border-dashed border-line-strong text-[15px] text-ink-2 hover:text-ink">
                <ImageIcon size={16} />
                Add {noun}
              </button>
            )}
            {canAttach && client && (
              <input
                ref={fileInput}
                type="file"
                data-media-file
                aria-label="Picture or video file"
                tabIndex={-1}
                accept={rules.need !== "none" && rules.kinds.length === 1 && rules.kinds[0] === "video" ? VIDEO_TYPES : `${IMAGE_TYPES},${VIDEO_TYPES}`}
                className="sr-only"
                onChange={(e) => {
                  const files = [...(e.target.files ?? [])];
                  e.target.value = "";    // so the same file can be picked again
                  void addFiles(files);
                }}
              />
            )}
            {adding > 0 && <p role="status" data-adding className="mt-3 text-center text-sm text-ink-3">Adding your file…</p>}
            {addErrors.length > 0 && (
              <div role="alert" data-add-error className="mt-3 text-center text-sm text-fail">
                {addErrors.map((line, i) => <p key={i}>{line}</p>)}
              </div>
            )}
            {canAttach && client && (
              <div ref={byAddress} className="mt-2 flex justify-end">
                <button type="button" aria-expanded={picking} onClick={() => setPicking(!picking)} className="rounded text-xs text-ink-3 underline decoration-line-strong underline-offset-4 hover:text-ink focus-visible:outline-2 focus-visible:outline-branch">
                  Use an address
                </button>
              </div>
            )}
            {picking && canAttach && <MediaPicker onAdd={addMedia} onClose={() => setPicking(false)} opener={byAddress} />}
            {!locked && (
              <Toolbar
                onPicture={canAttach ? pickFile : undefined}
                onInsert={insert}
                onLink={() => setLinkOpen(!linkOpen)}
                linkButton={linkButton}
                hasLink={linkOpen || !!linkOf(doc, platform)}
                emoji={<EmojiButton field={textRef} value={text} onChange={setText} className={TOOL} />}
              >
                {networks.length > 0 && sendable && (
                  <>
                    {hasOwn &&<span className="mr-2 text-sm text-ink-3">{rules.name} has its own words</span>}
                    <button type="button" aria-pressed={hasOwn} onClick={toggleOwn} className={`inline-flex items-center gap-2 rounded-lg px-2.5 py-1.5 text-sm ${hasOwn ? "bg-surface-2 text-ink" :"text-ink-2 hover:text-ink"}`}>
                      <PencilGlyph size={16} />
                      Edit for {rules.name} only
                    </button>
                  </>
                )}
              </Toolbar>
            )}
          </div>

          {pending && <ChangeBar request={pending.request} summary={pending.summary} onKeep={keep} onUndo={undo} />}
          {!props.sent && checks.length > 0 && !blank && (
            <StatusLine
              id={statusId}
              ok={status.ok && !emailProblem}
              headline={status.ok && emailProblem ? emailProblem : status.headline}
              detail={[status.detail, props.statusNote, !status.ok && emailProblem].filter(Boolean).join(" ")}
              fixName={status.fix ? rulesOf(table, status.fix).name : undefined}
              onFix={readOnly ? undefined : shorten}
            />
          )}
          {!props.sent && (!email || email.state === "skipped") && checks.length === 0 && <StatusLine id={statusId} ok={false} headline="Choose where this post goes." detail="" />}
          {checks.length === 0 && emailProblem && <StatusLine id={statusId} ok={false} headline={emailProblem} detail="" />}

          {!unavailable && !blank && <AskBox onAsk={onAsk} busy={asking} error={askError} disabled={busy || !askEngine || text.trim() === "" || !!pending} />}
          {pending && askError && <p role="alert" className="mt-2 px-1 text-sm text-fail">{askError}</p>}

          {props.below}
          {blank && props.starters?.(fill)}
          </>}
          {emailBusy && !email && <p role="status" className="mt-3 text-sm text-ink-2">Encore is writing the email…</p>}
          {actionError && <p role="alert" data-action-error className="mt-2 px-1 text-sm text-fail">{actionError}</p>}
        </div>
      </div>

      <WhenBar
        doc={props.sent ? { ...doc, targets: sends } : doc}
        whenText={props.sent ? sentSummary : threaded ? "You send this one, from Replies"
          : activeTargets(doc).some((t) => t.date) ? undefined : props.whenText}
        emailWhen={emailWhen && emailTime && email?.state !== "skipped"
          ? { stamp: emailTime, label: whenLabel(emailWhen.date, emailWhen.time) } : undefined}
        canChange={canChangeSocial || canChangeEmail}
        changing={changing}
        onChange={() => {
          if (changing) {
            keepEmailTime();
            void save();
          }
          setChanging(!changing);
        }}
        panel={changing && (canChangeSocial || canChangeEmail) ? (
          <ChangePanel doc={doc} accounts={accounts} table={table} showSocial={canChangeSocial}
            onTarget={target} onSame={sameTime} onNow={postNow}
            email={canChangeEmail ? {
              account: email.providerName, date: emailDate, time: emailClock, disabled: busy || emailBusy,
              onChange: (date, time) => {
                const value = `${date}T${time}`;
                emailTimeRef.current = value;
                setEmailTimeEdit(value);
                setActionError("");
              },
              onBlur: keepEmailTime,
            } : undefined}
          />
        ) : undefined}
        primary={!!onPrimary && !readOnly}
        onPrimary={primary}
        blocked={blocked}
        describedBy={statusId}
        primaryLabel={threaded ? "Send it myself" : mode === "approve" ? "Approve" : "Schedule"}
        versionCount={mode === "approve" ? socialCount + Number(emailWaiting) : undefined}
        skipLabel={emailActive && emailCancelable ? "Cancel email" : emailActive && emailWaiting ? "Skip email" : skipLabel}
        onSkip={emailActive && (emailCancelable || (emailWaiting && !readOnly))
          ? () => void emailAction(async (action) => {
            await decideEmail({ action: "skip" }, action);
            if (await action.acceptReply()) setLookingAtEmail(false);
          })
          : onSkip && skipLabel && !readOnly && !blank ? () => {
            void enqueue(async () => { await onSkip(docRef.current); }).catch((error: Error) => setActionError(error.message));
          } : undefined}
      />
      {leaving && <LeavePrompt canSave={!!onSave} onSave={() => void resolveLeave("save")} onLeave={() => void resolveLeave("leave")} onStay={() => void resolveLeave("stay")} />}
    </div>
  );
}

export { dueAt };
