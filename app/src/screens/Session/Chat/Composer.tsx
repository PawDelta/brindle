/* The message box shared by a session's chat and a channel (Team chat card c1; l2 fills `addSlot`;
   docs/design/team-chat/spec.md, section 5.8). ChatBox renders the session's queue and status;
   Team chat uses a compact row with the add choices, field and send button.
   Send: the draft goes to `onSend` as one text (what was typed, then each paste in full) with the files;
   on success what was sent leaves the draft, on failure the draft stays and the line says why.
   Attach: picked, pasted and dropped files are read here as bytes ({name, data_base64}), never a path, and
   wait as chips for Send. In the normal box a paste over 30 lines or 4096 UTF-8 bytes becomes a chip too.
   Each draft (including its expanded state) lives in a store keyed by `draftKey`, not in the component,
   so a box unmounted mid-draft comes back as it was. */

import { Code, Smile } from "lucide-react";
import { lazy, Suspense, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState, useSyncExternalStore, type ClipboardEvent, type KeyboardEvent, type ReactElement, type ReactNode, type Ref } from "react";
import { fileAttachment } from "../../../api/attachments";
import type { AnalysisDoc } from "../../../api/client";
import type { ChatAttachmentDTO } from "../../../api/schema";
import { CloseIcon, FileIcon, PaperclipIcon, PlusIcon, TextLinesIcon } from "../../../components/icons";
import { button, main } from "../../../components/ui";
import { EmojiPicker } from "../../../emoji/EmojiPicker";
import { commandKey } from "../../../lib/platform";
import { notKeyed } from "../../../lib/typedText";
import { useDismiss } from "../../../media/useDismiss";
import { typeInto } from "../../../media/typeInto";
import type { ChatMention } from "../../../store/chat";
import { isPlanDoc } from "../../Library/libraryStages";
import { fitChatFile, isChatImage } from "../../Chat/chatFiles";
import type { CodeDraft } from "../../Chat/CodeEditor";
import { byteCount, chatBudgetLabel, chatBytesLeft } from "../../Chat/chatText";
import { continueList, editChatFormat, ExpandedKeys, ExpandToggle, FormatBar, formatButtonClass, formatShortcut, FormatToggle, isNewline, type ChatFormatEdit, type FormatCommand } from "../../Chat/FormatBar";
import { chatPlainText } from "../../Knowledge/Markdown";
import { useChatMentions, type MentionScope } from "../Visuals/Mentions";

export interface ComposerSend {
  text: string;
  /* Each file's bytes ({name, data_base64}), never a path. */
  files: ChatAttachmentDTO[];
  mentions: ChatMention[];
  here: boolean;
  /* Keyboard input alone: nothing pasted, dropped or brought back by undo, and no files. */
  typed?: boolean;
}

export interface ComposerProps {
  /* The draft's text and its setter: `useDraftText(draftKey)`. */
  value: string;
  onText(text: string): void;
  /* Resolves once sent (what was sent then leaves the draft); a rejection keeps the draft and says why. */
  onSend(send: ComposerSend): unknown;
  busy?: boolean;
  /* Nothing can be sent from here (a read-only conversation). `busy` doesn't stop a send. */
  disabled?: boolean;
  placeholder: string;
  people?: MentionScope;
  draftKey: string;
  /* A choice in the compact add menu, kept mounted while the menu is closed. */
  addSlot?(open: boolean, close: () => void): ReactNode;
  dropping?: boolean;
  droppedFiles?: File[];
  onFilesConsumed?(): void;
  /* The field's name for a screen reader; the placeholder when absent. */
  label?: string;
  /* Inside the box, above the draft (the session's queued messages). */
  above?: ReactNode;
  /* The status line when the box has no error of its own to show. */
  notice?: ReactNode;
  /* Beside Send (the session's Stop). */
  actions?: ReactNode;
  /* The error line, when the caller keeps it (ChatBox shares it with its queue's actions). */
  error?: string | null;
  onError?(error: string | null): void;
  typing?: Ref<ChatBoxTyping>;
  /* In the drawn session view: prose-size text, the softer edge and its one shadow. */
  native?: boolean;
  compact?: "message" | "reply";
  autoFocus?: boolean;
  testId?: string;
  /* Whether files can be attached (a channel's message takes them once l2 uploads them). */
  attach?: boolean;
  teamChatFiles?: boolean;
}

/** Text typed elsewhere (the agent's pane) put in the box at its caret, the keyboard moved to the box with it:
 * "" only moves the keyboard (a composition or dead key, whose text the box's own field then takes). */
export interface ChatBoxTyping {
  type(text: string, pasted?: boolean): void;
}

/* A paste over either limit becomes a chip; at or under both it is ordinary text. */
export const PASTE_LINES = 30;
export const PASTE_BYTES = 4096;

/* Lines are the line breaks in the text, not where a long line wraps; a last line with no break after it counts too. */
export function lineCount(text: string): number {
  const breaks = text.split("\n").length - 1;
  return breaks + (text === "" || text.endsWith("\n") ? 0 : 1);
}
export const plural = (n: number, one: string) => `${n} ${one}${n === 1 ? "" : "s"}`;
const sized = (bytes: number) => (bytes < 1024 ? `${bytes} B` : bytes < 1024 * 1024 ? `${Math.round(bytes / 1024)} KB` : `${(bytes / (1024 * 1024)).toFixed(1)} MB`);
export const said = (e: unknown) => (e instanceof Error ? e.message : String(e));

export interface Attached {
  id: number;
  name: string;
  data_base64: string;
  bytes: number;
  /* An image's own bytes as a data URL, for its thumbnail (the app's CSP allows data: images). */
  image: string | null;
  /* From the clipboard, where an image has no name worth showing. */
  pasted: boolean;
  code?: CodeDraft;
}
interface Pasted {
  id: number;
  text: string;
  lines: number;
  bytes: number;
}

const chipClass = "inline-flex h-7 max-w-full items-center gap-2 rounded-md border bg-surface-2 pl-2 pr-1 text-[12.5px] text-ink";
export const removeClass = "inline-flex size-5 shrink-0 items-center justify-center rounded-sm text-ink-3 hover:bg-line hover:text-ink focus-visible:outline-2 focus-visible:outline-ink-2";

/* The drafts, by key. The store is the one truth, and every mounted box subscribes to it, so a send that ends
   while another box for the same key is showing updates that one too. `token` is the request out for the
   key, if any: it outlives the component, so a remounted box can't send the same draft again. `reading`
   counts the adds whose files are still being read or shrunk: the draft waits for them. */
interface Slot { text: string; files: Attached[]; pastes: Pasted[]; linked: AnalysisDoc | null; token: number | null; hasPaste: boolean; expanded: boolean; reading: number }
const EMPTY: Slot = { text: "", files: [], pastes: [], linked: null, token: null, hasPaste: false, expanded: false, reading: 0 };
const slots = new Map<string, Slot>();
// A send can outlive its box. Keep its identity across remounts and busy transitions, until the draft changes.
const identities = new Map<string, object>();
export function draftIdentity(key: string): object {
  const identity = identities.get(key) ?? {};
  identities.set(key, identity);
  return identity;
}
const watchers = new Set<() => void>();
const watch = (tell: () => void) => {
  watchers.add(tell);
  return () => void watchers.delete(tell);
};
const change = (key: string, update: (now: Slot) => Slot) => {
  const before = slots.get(key) ?? EMPTY;
  const after = update(before);
  if (before.text !== after.text || before.files !== after.files || before.pastes !== after.pastes || before.linked !== after.linked) {
    identities.delete(key);
  }
  slots.set(key, after);
  watchers.forEach((tell) => tell());
};
let nextChipId = 0;
let nextRequest = 0;
let clearings = 0;
export const clearChatDrafts = () => {
  clearings++;
  slots.clear();
  identities.clear();
  watchers.forEach((tell) => tell());
};
type Next<T> = T | ((now: T) => T);
const resolve = <T,>(next: Next<T>, now: T): T => (typeof next === "function" ? (next as (now: T) => T)(now) : next);

export function seedDraftText(key: string, text: string): void {
  const draft = slots.get(key) ?? EMPTY;
  if (draft.text || draft.files.length || draft.pastes.length || draft.linked || draft.token !== null) return;
  change(key, (slot) => ({ ...slot, text }));
}

/* A draft's text and its setter, kept with its files under `key` (`chat:<conv>`, `chat:<conv>:<root>`, an agent id). */
export function useDraftText(key: string): [string, (next: Next<string>) => void] {
  const { text } = useSyncExternalStore(watch, () => slots.get(key) ?? EMPTY);
  return [text, (next) => change(key, (s) => {
    const now = resolve(next, s.text);
    return { ...s, text: now, hasPaste: !!now && s.hasPaste };
  })];
}

export function useDraftLink(key: string): [AnalysisDoc | null, (doc: AnalysisDoc | null) => void] {
  const linked = useSyncExternalStore(watch, () => slots.get(key)?.linked ?? null);
  return [linked, (doc) => change(key, (s) => ({ ...s, linked: doc }))];
}

/* The people a text names with @handle, among those the box offers; `@here` is not one of them. */
function mentionsIn(text: string, people?: MentionScope): ChatMention[] {
  if (!people?.people.length) return [];
  const handles = new Set(people.people.map((p) => p.name.toLowerCase()));
  const named = new Set<string>();
  for (const match of text.matchAll(/(^|[^\w@])@([\w.-]+)/g)) {
    let handle = match[2].toLowerCase();
    // A final period can belong to a handle. Prefer the longest matching name.
    while (handle.endsWith(".") && !handles.has(handle)) handle = handle.slice(0, -1);
    named.add(handle);
  }
  return people.people.filter((p) => named.has(p.name.toLowerCase())).map((p) => ({ handle: p.name, sub: p.key }));
}

const FORMAT_KEY = "brindle.chat.formatting";
const CodeEditor = lazy(() => import("../../Chat/CodeEditor"));

export function Composer({ value: text, onText, onSend, busy = false, disabled = false, placeholder, people, draftKey, addSlot, dropping = false, droppedFiles, onFilesConsumed, label, above, notice, actions, error: heldError, onError, typing, native = false, compact, testId = "composer", attach = true, autoFocus, teamChatFiles = false }: ComposerProps): ReactElement {
  const { files, pastes, linked, token: pending, expanded: draftExpanded, reading } = useSyncExternalStore(watch, () => slots.get(draftKey) ?? EMPTY);
  const expanded = !!compact && draftExpanded;
  const setFiles = (next: Next<Attached[]>) => change(draftKey, (s) => ({ ...s, files: resolve(next, s.files) }));
  const setPastes = (next: Next<Pasted[]>) => change(draftKey, (s) => ({ ...s, pastes: resolve(next, s.pastes) }));
  const [ownError, setOwnError] = useState<string | null>(null);
  const error = onError ? heldError ?? null : ownError;
  const setError = onError ?? setOwnError;
  const [scrolled, setScrolled] = useState(false);
  const [preview, setPreview] = useState<number | null>(null);
  const [addOpen, setAddOpen] = useState(false);
  const generation = useSyncExternalStore(watch, () => clearings);
  const [codeDraft, setCodeDraft] = useState<{ generation: number; file?: Attached; initial?: CodeDraft & { name: string } }>();
  if (codeDraft && (disabled || codeDraft.generation !== generation)) setCodeDraft(undefined);
  const codeOpen = !!(teamChatFiles && !disabled && codeDraft?.generation === generation);
  const [emojiAnchor, setEmojiAnchor] = useState<HTMLButtonElement | null>(null);
  if (emojiAnchor && (disabled || !compact)) setEmojiAnchor(null);
  const [formatOpen, setFormatOpen] = useState(() => {
    try { return !!compact && localStorage.getItem(FORMAT_KEY) === "open"; } catch { return false; }
  });
  const add = useRef<HTMLDivElement>(null);
  useDismiss(addOpen, () => setAddOpen(false), add);
  // Text the person didn't key in is in the draft until it empties.
  const markPasted = () => change(draftKey, (s) => ({ ...s, hasPaste: !!s.text }));

  const editor = useRef<HTMLTextAreaElement>(null);
  const frame = useRef<HTMLDivElement>(null);
  // A channel's mention picker (c2, Mentions.tsx): open only where `people` is given.
  const mentions = useChatMentions({ scope: disabled ? undefined : people, value: text, onText, box: editor });
  const picker = useRef<HTMLInputElement>(null);
  // A box that opens on a saved draft carries on at its end.
  const caret = useRef<[number, number] | null>(text.length ? [text.length, text.length] : null);
  const shown = useRef({ draftKey, mounted: true });
  shown.current.draftKey = draftKey;
  useEffect(() => {
    const now = shown.current;
    now.mounted = true;
    return () => { now.mounted = false; };
  }, []);
  const still = (key: string) => shown.current.mounted && shown.current.draftKey === key;

  // Another draft's box: nothing of the last one's preview or error carries over.
  const [owner, setOwner] = useState(draftKey);
  if (owner !== draftKey) {
    setOwner(draftKey);
    setOwnError(null);
    setPreview(null);
    setAddOpen(false);
    setCodeDraft(undefined);
    setEmojiAnchor(null);
  }

  // The field is as tall as its text; the box's 40vh stops it there and the text scrolls inside.
  const fit = () => {
    const el = editor.current;
    if (!el) return;
    // The box keeps its height meanwhile: a list beside it would grow into the space, and WebKit scroll it off its foot.
    const around = frame.current;
    if (around) around.style.height = `${around.offsetHeight}px`;
    el.style.height = "auto";
    if (el.scrollHeight) el.style.height = `${el.scrollHeight}px`;
    if (around) around.style.height = "";
    setScrolled(el.scrollTop > 0);
  };
  useLayoutEffect(() => {
    fit();
    if (caret.current !== null) {
      editor.current?.setSelectionRange(...caret.current);
      caret.current = null;
    }
  }, [text, expanded]);
  useEffect(() => {
    const el = editor.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    // A narrower window wraps the text again.
    let width = el.clientWidth;
    const watcher = new ResizeObserver(() => {
      if (el.clientWidth === width) return;
      width = el.clientWidth;
      fit();
    });
    watcher.observe(el);
    return () => watcher.disconnect();
  }, []);

  const hasText = !!text.trim();
  // What was typed, then every paste in full, in the order pasted.
  const parts = [...(hasText ? [text] : []), ...pastes.map((p) => p.text)];
  const compactBody = compact ? parts.join("\n") : undefined;
  const remaining = compactBody === undefined ? Infinity : chatBytesLeft(compactBody);
  const canSend = !disabled && !codeOpen && !reading && remaining >= 0 && (parts.length > 0 || files.length > 0);
  // One request out per draft (held in the store, so a remounted box respects it), and each releases the
  // lock once, by its own token: a request that ends late can't unlock one sent after it.
  const submit = async () => {
    if ((slots.get(draftKey) ?? EMPTY).token !== null || !canSend) return;
    const token = ++nextRequest;
    const started = { key: draftKey, text, files, pastes, linked };
    const typed = hasText && !slots.get(draftKey)?.hasPaste && !pastes.length && !files.length;
    const release = () => change(started.key, (s) => (s.token === token ? { ...s, token: null } : s));
    change(draftKey, (s) => ({ ...s, token }));
    const body = compactBody ?? parts.join("\n");
    setError(null);
    try {
      const addressed = compact ? chatPlainText(body, true) : body;
      await onSend({ text: body, files: files.map(({ name, data_base64 }) => ({ name, data_base64 })), mentions: mentionsIn(addressed, people),
        here: /(^|[^\w@])@here(?![\w-])/.test(addressed), typed });
      // What was sent leaves the draft, whichever box (if any) is showing it; later edits stay.
      change(started.key, (s) => ({
        text: s.text === started.text ? "" : s.text,
        hasPaste: s.text === started.text ? false : s.hasPaste,
        files: s.files.filter((f) => !started.files.includes(f)),
        pastes: s.pastes.filter((p) => !started.pastes.includes(p)),
        linked: s.linked === started.linked ? null : s.linked,
        token: s.token === token ? null : s.token,
        expanded: (s.text !== started.text || s.files.some((f) => !started.files.includes(f))
          || s.pastes.some((p) => !started.pastes.includes(p)) || s.linked !== started.linked) && s.expanded,
        reading: s.reading,
      }));
      if (still(started.key)) setPreview(null);
    } catch (e) {
      if (still(started.key)) setError(`Not sent: ${said(e)}`);
    } finally {
      release();
    }
  };
  const replaceSelection = (el: HTMLTextAreaElement, { from, to, insert, selection }: ChatFormatEdit) => {
    el.focus({ preventScroll: true });
    const next = el.value.slice(0, from) + insert + el.value.slice(to);
    if (next === el.value) {
      el.setSelectionRange(...selection);
      return;
    }
    caret.current = selection;
    if (!insert && typeof document.execCommand === "function") {
      el.setSelectionRange(from, to);
      if (document.execCommand("delete")) {
        el.setSelectionRange(...selection);
        return;
      }
    } else if (typeInto(el, insert, from, to)) {
      el.setSelectionRange(...selection);
      return;
    }
    onText(next);
  };
  const applyFormat = (command: FormatCommand) => {
    const el = editor.current;
    if (el && !disabled) replaceSelection(el, editChatFormat(el.value, el.selectionStart, el.selectionEnd, command));
  };
  const pickEmoji = (emoji: string) => {
    setEmojiAnchor(null);
    const el = editor.current;
    if (!el || disabled) return;
    const { selectionStart: from, selectionEnd: to } = el;
    const end = from + emoji.length;
    replaceSelection(el, { from, to, insert: emoji, selection: [end, end] });
    markPasted();
  };
  const toggleFormat = () => {
    const next = !formatOpen;
    setFormatOpen(next);
    try { localStorage.setItem(FORMAT_KEY, next ? "open" : "closed"); } catch { /* Use the current box's state. */ }
    editor.current?.focus({ preventScroll: true });
  };
  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    const composing = e.nativeEvent.isComposing || e.keyCode === 229;
    if (composing || mentions.onKeyDown(e)) return;
    const modified = e.metaKey || e.ctrlKey;
    const newline = isNewline(e, expanded);
    if (compact && !disabled && !e.altKey) {
      const el = e.currentTarget;
      const command = commandKey(e) && !e.shiftKey ? formatShortcut(e.key.toLowerCase()) : undefined;
      if (command) {
        e.preventDefault();
        e.stopPropagation();
        if (!e.repeat) applyFormat(command);
        return;
      }
      if (e.key === "Enter" && newline && !modified) {
        const edit = continueList(el.value, el.selectionStart, el.selectionEnd);
        if (edit) {
          e.preventDefault();
          replaceSelection(el, edit);
          return;
        }
      }
    }
    if (e.key !== "Enter" || newline) return;
    e.preventDefault();
    void submit();
  };

  const addFiles = async (list: File[], pasted = false, editing?: { code: CodeDraft; file?: Attached }) => {
    if (!list.length) return false;
    const key = draftKey;
    change(key, (s) => ({ ...s, reading: s.reading + 1 }));
    const started = clearings;
    const { added, error } = await readAttached(list, pasted, teamChatFiles);
    if (started !== clearings) return false;   // the drafts were cleared meanwhile: a new account's takes nothing of the last one's
    let saved = false;
    const previous = editing?.file;
    const replacement = editing && added[0] && { ...added[0], id: previous?.id ?? added[0].id, code: editing.code };
    change(key, (s) => {
      let files = s.files;
      if (previous && replacement && files.includes(previous)) {
        files = files.map((file) => file === previous ? replacement : file);
      } else if (!previous && added.length) {
        files = [...files, ...(replacement ? [replacement] : added)];
      }
      saved = files !== s.files;
      return { ...s, reading: s.reading - 1, files };
    });
    if (still(key)) setError(error ?? (previous && !saved ? "This attachment changed while you were editing it." : null));
    return saved;
  };
  const consumed = useRef<File[] | null>(null);
  useEffect(() => {
    if (!droppedFiles?.length || consumed.current === droppedFiles) return;
    consumed.current = droppedFiles;
    void addFiles(droppedFiles);
    onFilesConsumed?.();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [droppedFiles]);

  const insert = (pasted: string) => {
    const el = editor.current;
    if (!el) return;
    // The webview's own insertion keeps undo; where there is none, the text is put in at the selection.
    if (typeof document.execCommand === "function" && document.execCommand("insertText", false, pasted)) return;
    const from = el.selectionStart ?? el.value.length;
    const to = el.selectionEnd ?? from;
    caret.current = [from + pasted.length, from + pasted.length];
    onText(el.value.slice(0, from) + pasted + el.value.slice(to));
  };
  useImperativeHandle(typing, () => ({
    type(typed: string, pasted = false) {
      const el = editor.current;
      if (!el) return;
      if (document.activeElement !== el) {
        el.focus({ preventScroll: true });
        el.setSelectionRange(el.value.length, el.value.length);
      }
      if (typed) insert(typed);
      if (pasted) markPasted();
    },
  }));
  const onPaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    if (disabled) return;       // the read-only field takes nothing, chips included
    const copied = pastedFiles(e.clipboardData);
    const pasted = e.clipboardData.getData("text/plain").replace(/\r\n?/g, "\n");
    if (copied.length) {
      e.preventDefault();
      void addFiles(copied, true);
      return;
    }
    if (!pasted) return;
    e.preventDefault();
    const lines = lineCount(pasted);
    const bytes = byteCount(pasted);
    if (!expanded && (lines > PASTE_LINES || bytes > PASTE_BYTES)) setPastes((now) => [...now, { id: ++nextChipId, text: pasted, lines, bytes }]);
    else {
      insert(pasted);
      markPasted();
    }
  };

  const opened = pastes.find((p) => p.id === preview) ?? null;
  const closePreview = () => {
    setPreview(null);
    editor.current?.focus();
  };
  const documents = files.filter((f) => !f.image);
  const pictures = files.filter((f) => f.image);
  const hasChips = above || files.length > 0 || pastes.length > 0 || (compact && linked);
  // Chips keep their natural height up to half the composer limit, with the rest available to the draft.
  const compactChipsHeight = "20vh";
  const compactDraftHeight = hasChips ? `calc(40vh - 12px - ${compactChipsHeight})` : "calc(40vh - 12px)";
  // Said while files are over the session: the placeholder of an empty draft, and the status line once there is text (a placeholder hides then).
  const dropWord = "Drop to attach…";
  const dropStatus = dropping && text !== "" ? <span className="block truncate text-ink">{dropWord}</span> : null;
  const draft = (
    <textarea
      ref={editor}
      autoFocus={autoFocus}
      readOnly={disabled}
      rows={1}
      value={text}
      placeholder={dropping ? dropWord : placeholder}
      aria-label={label ?? placeholder}
      spellCheck
      onChange={(e) => {
        onText(e.target.value);
        if (notKeyed(e.nativeEvent)) markPasted();
        mentions.onCaret(e.target);
      }}
      onKeyUp={(e) => mentions.onCaret(e.currentTarget)}
      onClick={(e) => mentions.onCaret(e.currentTarget)}
      onFocus={compact ? () => setAddOpen(false) : undefined}
      onBlur={mentions.close}
      onKeyDown={onKeyDown}
      onPaste={onPaste}
      onScroll={(e) => setScrolled(e.currentTarget.scrollTop > 0)}
      style={{
        overflowY: "auto",
        resize: "none",
        minHeight: expanded ? "min(170px, 48vh)" : native ? 24 : 22,
        ...(compact ? { maxHeight: expanded ? "48vh" : compactDraftHeight } : {}),
        // The top line fades while there is more above it.
        ...(scrolled ? { maskImage: "linear-gradient(to bottom, transparent, #000 26px)", WebkitMaskImage: "linear-gradient(to bottom, transparent, #000 26px)" } : {}),
      }}
      className={`block shrink bg-transparent text-ink outline-none ${dropping ? "placeholder:text-ink" : "placeholder:text-ink-3"} ${expanded ? "order-first min-w-0 basis-full px-2 py-1" : compact ? "min-w-0 flex-1" : "mt-3 w-full px-4"} ${native ? "text-[15px] leading-[24px]" : "text-sm leading-[22px]"}`}
    />
  );
  const closeAdd = () => {
    setAddOpen(false);
    add.current?.querySelector("button")?.focus();
  };
  const attachButton = attach && (
    <button
      type="button"
      className={compact ? addChoice : "inline-flex size-7 shrink-0 items-center justify-center rounded-md text-ink-3 hover:bg-surface-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-ink-2"}
      aria-label="Attach files"
      title="Attach files"
      disabled={disabled}
      onClick={() => {
        if (compact) closeAdd();
        picker.current?.click();
      }}
    >
      <PaperclipIcon size={15} />
      {compact && "Attach a file"}
    </button>
  );
  const fileInput = (
    <input
      ref={picker}
      type="file"
      multiple
      hidden
      data-testid="chat-file-picker"
      onChange={(e) => {
        void addFiles(Array.from(e.target.files ?? []));
        e.target.value = "";
      }}
    />
  );
  const status = error ? <p role="alert" className="truncate text-fail" title={error}>{error}</p> : notice;
  const send = (
    <button type="button" className={compact ? `${button} h-6 shrink-0 px-[9px] text-xs` : main}
      disabled={!canSend || pending !== null} onClick={() => void submit().then(() => editor.current?.focus())}>
      Send
    </button>
  );

  return (
    <div
      className="relative shrink-0"
      data-doc-finder-anchor=""
      data-testid={testId}
      data-busy={busy || undefined}
      // Esc closes the open preview from wherever the focus is: the draft (where it stays), the chip or the preview.
      onKeyDown={(e) => {
        if (compact && !disabled && e.metaKey && e.shiftKey && e.key.toLowerCase() === "l") {
          const link = add.current?.querySelector<HTMLButtonElement>('[data-action="library-link"]');
          if (link && !link.disabled) { e.preventDefault(); setAddOpen(true); link.click(); }
          return;
        }
        if (e.key !== "Escape" || preview === null) return;
        e.preventDefault();
        e.stopPropagation();
        closePreview();
      }}
    >
      {opened && <PastePreview paste={opened} onClose={closePreview} />}
      {codeOpen && codeDraft && <Suspense fallback={<span role="status" className="absolute bottom-full left-0">Opening code editor…</span>}>
        <CodeEditor initial={codeDraft.initial} onAttach={(file, code) => addFiles([file], false, { code, file: codeDraft.file })}
          onClose={() => {
            if (!still(draftKey) || generation !== clearings) return;
            setCodeDraft(undefined);
            editor.current?.focus();
          }} />
      </Suspense>}
      {/* Mounted before any drag, so the drop word is announced as it starts; the box's own name stays put. */}
      <span role="status" className="sr-only" data-testid="chat-drop-live">{dropping ? dropWord : ""}</span>
      {mentions.list}
      <div
        ref={frame}
        data-testid="chat-composer"
        style={{ maxHeight: expanded ? undefined : "40vh" }}
        className={`flex min-h-0 flex-col border bg-field transition-[border-color,box-shadow] duration-150 ${compact
          ? "rounded-[4px] border-line-strong focus-within:border-ink-2"
          // Files over the session: the box's edge says where they land, in place of its own focus edge: one firm line, no halo.
          : `rounded-[10px] ${dropping ? "border-[var(--drop)] shadow-[0_0_0_1px_var(--drop)]" : `focus-within:border-ink-2 focus-within:shadow-[0_0_0_3px_var(--here)] ${native ? "border-line shadow-[0_1px_2px_rgba(0,0,0,.04),0_8px_24px_-12px_rgba(0,0,0,.16)]" : "border-line-strong"}`}`}`}
        data-dropping={dropping || undefined}
        data-native={native || undefined}
      >
        {hasChips && (
          <div className="flex min-h-0 shrink flex-col gap-2 overflow-y-auto px-3 pt-3" style={compact ? { maxHeight: compactChipsHeight } : undefined}>
            {above}
            {compact && linked && (
              <div>
                <span data-testid="library-linked" data-doc={linked.id} data-stage={linked.chat_stage}
                  className="inline-flex max-w-full items-center gap-1 rounded-md border border-line px-1.5 py-0.5 text-xs text-ink-2">
                  <FileIcon size={13} className="flex-none text-ink-3" />
                  <span className="min-w-0 truncate">{linked.title || "Untitled"}</span>
                  <span className="shrink-0">· {linked.kind === "plan" || isPlanDoc(linked) ? "Plan" : linked.kind ? linked.kind[0].toUpperCase() + linked.kind.slice(1) : "Document"} · {linked.chat_stage || "Stage unknown"}</span>
                  <button type="button" aria-label="Remove the Library link" className="text-ink-3 hover:text-ink"
                    onClick={() => change(draftKey, (s) => ({ ...s, linked: null }))}><CloseIcon size={12} /></button>
                </span>
              </div>
            )}
            {documents.length > 0 && (
              <div className="flex flex-wrap gap-2">
                {documents.map((f) => (
                  <FileChip key={f.id} file={f} onRemove={() => setFiles((now) => now.filter((x) => x !== f))}
                    onEdit={f.code && !disabled && !codeOpen && pending === null ? () => {
                      if (f.code) {
                        setPreview(null);
                        setCodeDraft({ generation, file: f, initial: { ...f.code, name: f.name } });
                      }
                    } : undefined} />
                ))}
              </div>
            )}
            {(pictures.length > 0 || pastes.length > 0) && (
              <div className="flex flex-wrap gap-2">
                {pictures.map((f) => (
                  <FileChip key={f.id} file={f} onRemove={() => setFiles((now) => now.filter((x) => x !== f))} />
                ))}
                {pastes.map((p) => (
                  <span key={p.id} data-testid="paste-chip" className={`${chipClass} ${p.id === preview ? "border-ink-2" : "border-line-strong"}`}>
                    <button
                      type="button"
                      className="inline-flex min-w-0 items-center gap-2 rounded-sm focus-visible:outline-2 focus-visible:outline-ink-2"
                      aria-label={`Preview pasted text, ${plural(p.lines, "line")}, ${sized(p.bytes)}`}
                      aria-expanded={p.id === preview}
                      onClick={() => {
                        setPreview(p.id === preview ? null : p.id);
                        // The draft keeps the focus (and the box its edge) while the preview is open.
                        editor.current?.focus();
                      }}
                    >
                      <TextLinesIcon size={14} className="shrink-0 text-ink-2" />
                      <span className="text-[13px] font-semibold">Pasted text</span>
                      <span className="truncate font-mono text-ink-3">{plural(p.lines, "line")} · {sized(p.bytes)}</span>
                    </button>
                    <button
                      type="button"
                      className={removeClass}
                      aria-label="Remove pasted text"
                      onClick={() => {
                        setPastes((now) => now.filter((x) => x !== p));
                        if (p.id === preview) setPreview(null);
                      }}
                    >
                      <CloseIcon size={12} />
                    </button>
                  </span>
                ))}
              </div>
            )}
          </div>
        )}
        {compact && (formatOpen || expanded) && <FormatBar disabled={disabled} apply={applyFormat} />}
        {compact ? (
          <div className={`flex min-h-10 shrink-0 items-center gap-1.5 py-[5px] pr-[5px] ${expanded ? "flex-wrap" : ""} ${attach || addSlot ? "pl-[5px]" : "pl-3"}`}>
            {(attach || addSlot) && (
              <div ref={add} className="relative shrink-0">
                <button type="button" aria-label="Add to message" aria-expanded={addOpen} disabled={disabled}
                  className="inline-flex size-7 items-center justify-center rounded-[4px] text-ink-3 hover:bg-surface-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-ink-2 disabled:opacity-[var(--dim)]"
                  onClick={() => setAddOpen(!addOpen)}><PlusIcon size={16} /></button>
                {/* The Library picker captures the account that opened the conversation. Keep it mounted when tucked away. */}
                <div hidden={!addOpen} data-popover={addOpen ? "" : undefined}
                  className="absolute bottom-full left-0 z-20 mb-2 w-max rounded-[4px] border border-line-strong bg-surface p-1 shadow-lg">
                  {attachButton}
                  {teamChatFiles && attach && <button type="button" className={addChoice} disabled={disabled || codeOpen}
                    onClick={() => {
                      setAddOpen(false);
                      setPreview(null);
                      setCodeDraft({ generation });
                    }}><Code size={15} aria-hidden />Code</button>}
                  {addSlot?.(addOpen, closeAdd)}
                </div>
              </div>
            )}
            {fileInput}
            {draft}
            {expanded && <ExpandedKeys action="send" />}
            {actions}
            <FormatToggle open={formatOpen || expanded} disabled={disabled || expanded} toggle={toggleFormat} />
            <ExpandToggle open={expanded} disabled={disabled} toggle={() => {
              change(draftKey, (s) => ({ ...s, expanded: !s.expanded }));
              editor.current?.focus({ preventScroll: true });
            }} />
            <button type="button" className={formatButtonClass} aria-label="Add emoji" title="Add emoji"
              aria-haspopup="dialog" aria-expanded={!!emojiAnchor} disabled={disabled}
              onMouseDown={(e) => e.preventDefault()} onClick={(e) => setEmojiAnchor(emojiAnchor ? null : e.currentTarget)}>
              <Smile size={17} strokeWidth={1.75} aria-hidden />
            </button>
            {emojiAnchor && <EmojiPicker anchor={emojiAnchor} boundary={emojiAnchor.closest<HTMLElement>('[data-testid="thread-panel"]') ?? undefined}
              onPick={pickEmoji} onDismiss={() => setEmojiAnchor(null)} />}
            {send}
          </div>
        ) : (
          <>
            {draft}
            <div className="flex shrink-0 items-center gap-2 px-3 pb-2.5 pt-1.5">
              {attachButton}
              {fileInput}
              <div className="min-w-0 flex-1 text-[13px]" data-testid="chat-drop-prompt" data-dropping={dropStatus ? "" : undefined}>{dropStatus ?? status}</div>
              {actions}
              {send}
            </div>
          </>
        )}
      </div>
      {compact && status && <div className="min-w-0 px-3 pt-1 text-[13px]">{status}</div>}
      {remaining <= 1024 && <p role={remaining < 0 ? "alert" : undefined} className={`px-3 pt-1 text-xs ${remaining < 0 ? "text-fail" : "text-ink-3"}`}>
        {chatBudgetLabel(remaining)}
      </p>}
    </div>
  );
}

export const addChoice = "flex w-full items-center gap-2 rounded-[4px] px-2 py-1 text-sm text-ink hover:bg-surface-2 focus-visible:outline-2 focus-visible:outline-ink-2 disabled:opacity-[var(--dim)]";

/* Dropped, picked or pasted files read for their chips, and what to say of any that can't be. */
export async function readAttached(list: File[], pasted = false, teamChat = false): Promise<{ added: Attached[]; error: string | null }> {
  const fitted = teamChat ? await Promise.all(list.map(fitChatFile)) : list;
  const read = await Promise.allSettled(fitted.map((file) => file && fileAttachment(file)));
  const added = read.flatMap((r, i): Attached[] => {
    const file = fitted[i];
    if (r.status !== "fulfilled" || !r.value || !file) return [];
    const image = teamChat ? isChatImage(file.type) : file.type.startsWith("image/");
    return [{ id: ++nextChipId, ...r.value, bytes: file.size, image: image ? `data:${file.type};base64,${r.value.data_base64}` : null, pasted }];
  });
  const unread = list.filter((_, i) => read[i].status === "rejected").map((f) => f.name);
  const oversized = list.filter((_, i) => fitted[i] === null).map((f) => f.name);
  return { added, error: [
    oversized.length ? `Files must be 8 MB or smaller: ${oversized.join(", ")}.` : "",
    unread.length ? `Couldn't read ${unread.join(", ")}.` : "",
  ].filter(Boolean).join(" ") || null };
}

/* The files a paste is of, none when it is text. */
export function pastedFiles(data: DataTransfer): File[] {
  const copied = Array.from(data.files ?? []);
  // A copied file comes with its name as text; text with a picture of itself (a spreadsheet's cells) is text.
  const names = new Set(copied.map((f) => f.name));
  return data.getData("text/plain").split(/\r\n?|\n/).every((line) => !line.trim() || names.has(line.trim())) ? copied : [];
}

/* A file waiting for Send: its name, or for an image its thumbnail, pixel size and weight. */
export function FileChip({ file, onRemove, onEdit, locked = false }: { file: Attached; onRemove(): void; onEdit?(): void; locked?: boolean }) {
  const [pixels, setPixels] = useState<string | null>(null);
  return (
    <span data-testid="attachment-chip" className={`${chipClass} border-line-strong ${file.image ? "h-8" : ""}`}>
      {file.image ? (
        <>
          <img src={file.image} alt="" className="h-5 w-8 shrink-0 rounded-sm border border-line object-cover" onLoad={(e) => setPixels(`${e.currentTarget.naturalWidth} × ${e.currentTarget.naturalHeight}`)} />
          <span className="truncate text-[13px] font-semibold">{file.pasted ? "Pasted screenshot" : file.name}</span>
          <span className="shrink-0 font-mono text-ink-3">{pixels ? `${pixels} · ` : ""}{sized(file.bytes)}</span>
        </>
      ) : file.code ? (
        <button type="button" disabled={!onEdit} onClick={onEdit}
          className="inline-flex min-w-0 items-center gap-2 rounded-sm focus-visible:outline-2 focus-visible:outline-ink-2">
          <Code size={14} className="shrink-0 text-ink-2" />
          <span className="truncate font-mono">{file.name}</span>
          <span className="shrink-0 text-ink-3">{plural(lineCount(file.code.text), "line")}</span>
        </button>
      ) : (
        <>
          <FileIcon size={14} className="shrink-0 text-ink-2" />
          <span className="truncate font-mono">{file.name}</span>
        </>
      )}
      <button type="button" className={removeClass} disabled={locked} aria-label={`Remove ${file.image && file.pasted ? "pasted screenshot" : file.name}`} onClick={onRemove}>
        <CloseIcon size={12} />
      </button>
    </span>
  );
}

/* The pasted text, to check it is the right thing: read-only, numbered, scrolling through all of
   it, over the foot of the box while it is open. Esc or its close button closes it. */
function PastePreview({ paste, onClose }: { paste: Pasted; onClose(): void }) {
  const numbers = Array.from({ length: Math.max(1, paste.lines) }, (_, i) => i + 1).join("\n");
  return (
    <div
      role="dialog"
      aria-label={`Pasted text, ${plural(paste.lines, "line")}`}
      className="absolute bottom-full left-0 z-20 mb-2 flex max-h-[min(340px,45vh)] w-[min(760px,100%)] flex-col overflow-hidden rounded-[10px] border border-line-strong bg-field shadow-[0_12px_32px_rgba(0,0,0,0.28)]"
    >
      <header className="flex shrink-0 items-center gap-2 border-b border-line px-3 py-2">
        <TextLinesIcon size={14} className="shrink-0 text-ink-2" />
        <span className="text-[13px] font-semibold">Pasted text</span>
        <span className="font-mono text-[12.5px] text-ink-3">{plural(paste.lines, "line")} · {sized(paste.bytes)}</span>
        <span className="flex-1" />
        <button type="button" className={removeClass} aria-label="Close" onClick={onClose}>
          <CloseIcon size={12} />
        </button>
      </header>
      <div className="flex min-h-0 flex-1 overflow-auto py-2 font-mono text-[12.5px] leading-[19px]" tabIndex={0}>
        <pre aria-hidden className="sticky left-0 shrink-0 select-none bg-field pl-3 pr-4 text-right text-ink-3">{numbers}</pre>
        <pre className="pr-4 text-ink">{paste.text}</pre>
      </div>
    </div>
  );
}
