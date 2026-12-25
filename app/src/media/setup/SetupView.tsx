import { useEffect, useRef, useState } from "react";
import { PageHeader } from "../../components/PageHeader";
import { ChevronDownIcon, ChevronRightIcon, CheckIcon, CloseIcon, PlusIcon } from "../../components/icons";
import { ConnectStatus } from "../connect/ConnectStatus";
import { NetworkButton } from "../connect/NetworkButton";
import { connectedLoginAccount, type ConnectSnapshot } from "../connect/officialConnect";
import { countText } from "../emoji/count";
import { EmojiButton } from "../emoji/EmojiButton";
import { ReturnIcon } from "../icons";
import { brandCardStyle, button, CARD, mainTone, PhotoBackdrop, PAGE_HEAD, PlatformMark, quiet, SectionHead, WorkspaceLogo } from "../parts";
import { PLATFORM_NAMES, type Platform } from "../types";
import { Segmented, Switch } from "./controls";
import { VOICES, type SavedSetup, type SetupAccount, type SetupData, type SetupSource, type Voice, type VoiceSample } from "./types";

/* Set up: the short first run. Connect an account, add a source, say how the voice sounds, and watch the first post
   come together beside it. The few settings most people never change are folded away under Advanced. */

const LIMITS: Record<Platform, number> = {
  x: 280, bluesky: 300, linkedin: 3000, instagram: 2200, facebook: 63206, youtube: 5000, tiktok: 2200,
};
const PLATFORMS: Platform[] = ["x", "bluesky", "linkedin"];
const FIELD = "min-h-[38px] w-full rounded-xl border border-line-strong bg-transparent px-3 py-2 text-sm leading-5 text-ink placeholder:text-ink-3 focus:border-ink-3 focus:outline-none";

/* What Set up hands back when it is finished: what the person connected and chose. */
export interface SetupResult {
  accounts: SetupAccount[];
  sources: SetupSource[];
  voice: Voice;
  samples: VoiceSample[];
  neverSay: string[];
  approve: boolean;
}

function AccountRow({ account, focus, busy, anotherSlot, onConnect, onAnother, login }: { account: SetupAccount; focus?: boolean; busy?: boolean; anotherSlot?: boolean; onConnect(): void; onAnother?(): void; login?: ConnectSnapshot }) {
  const row = useRef<HTMLLIElement>(null);
  useEffect(() => {
    if (focus) row.current?.scrollIntoView?.({ block: "nearest" });
  }, [focus]);
  const network = PLATFORM_NAMES[account.platform];
  const statusHandle = login?.phase === "connected" || (!account.connected && login?.target?.accountId === account.id)
    ? account.handle : undefined;
  return (
    <li ref={row} className={`flex min-h-[65px] items-center gap-s2 border-t border-line px-s2 first:border-t-0 ${login ? "py-1" : "py-[13px]"}`}>
      {login ? <ConnectStatus login={login} compact handle={statusHandle} /> : account.connected ? <>
        <span className="w-28 shrink-0 truncate text-sm font-medium">{account.name}</span>
        <span className="min-w-0 flex-1 truncate text-sm text-ink-2">{account.handle}</span>
      </> : <span className="min-w-0 flex-1 wrap-anywhere text-sm font-medium">{account.handle || network}</span>}
      {account.connected ? (
        <span data-state="connected" className="flex shrink-0 items-center gap-2 text-[13px] text-pass">
          <span aria-hidden className="size-1.5 rounded-full bg-pass" />Connected
        </span>
      ) : <NetworkButton platform={account.platform} compact disabled={busy} onClick={onConnect} />}
      {account.connected && anotherSlot && (!login || onAnother) && (
        <span className={`flex h-[38px] shrink-0 items-center justify-end ${login ? "" : "w-28"}`}>
          {onAnother && <button type="button" className={quiet} disabled={busy} aria-label={`Add another ${network} account`} onClick={onAnother}>Add another</button>}
        </span>
      )}
    </li>
  );
}

function SourceRow({ source, added, onAdd }: { source: SetupSource; added: boolean; onAdd(): void }) {
  return (
    <li className="flex items-center gap-s2 border-t border-line px-s2 py-[11px] first:border-t-0">
      <span className="min-w-0 flex-1">
        <span className="block truncate text-sm font-medium">{source.name}</span>
        <span className="block truncate text-[13px] text-ink-2">{source.detail}</span>
      </span>
      {added ? (
        <span data-state="added" className="flex items-center gap-1.5 text-[13px] text-pass"><CheckIcon size={14} />Added</span>
      ) : (
        <button type="button" className={button} aria-label={`Add ${source.name}`} onClick={onAdd}>Add</button>
      )}
    </li>
  );
}

/* A past post that shows how the person sounds; Edit changes its words in place. */
function SampleRow({ sample, onSave }: { sample: VoiceSample; onSave(text: string): void }) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(sample.text);
  const field = useRef<HTMLInputElement>(null);
  const save = () => {
    const text = draft.trim();
    if (text) onSave(text);
    setEditing(false);
  };
  return (
    <li className="mb-1.5 flex items-center gap-s2 rounded-2xl bg-surface-2/60 px-4 py-2.5">
      {editing ? (
        <form className="flex min-w-0 flex-1 items-center gap-s1" onSubmit={(e) => { e.preventDefault(); save(); }}>
          <input ref={field} aria-label="Edit this post" autoFocus value={draft} onChange={(e) => setDraft(e.target.value)} onKeyDown={(e) => { if (e.key === "Escape") { e.preventDefault(); setEditing(false); } }} className={FIELD} />
          <EmojiButton field={field} value={draft} onChange={setDraft} label="Add an emoji to this post" />
          <button type="submit" className={button} disabled={!draft.trim()}>Save</button>
          <button type="button" className={quiet} onClick={() => setEditing(false)}>Cancel</button>
        </form>
      ) : (
        <>
          <span className="min-w-0 flex-1 truncate text-sm">{sample.text}</span>
          <span className="flex items-center gap-1.5 whitespace-nowrap text-[13px] text-ink-2">{sample.platform && <PlatformMark platform={sample.platform} size={14} />}{sample.date}</span>
          <button type="button" className={quiet} aria-label={`Edit ${sample.text}`} onClick={() => { setDraft(sample.text); setEditing(true); }}>Edit</button>
        </>
      )}
    </li>
  );
}

/* The first post as the platform would show it, in the voice chosen. With a real engine there is no post yet (no `preview`):
   the column says so, and holds only what the person writes themselves. */
function Preview({ preview: p, voice, own, platform, onPlatform, onOwn, onEdit }: {
  preview: SetupData["preview"]; voice: Voice; own: string | null; platform: Platform; onPlatform(p: Platform): void; onOwn(text: string): void; onEdit(): void;
}) {
  // `own` is the person's words once they write their own (or change a preset's), else the chosen voice's
  const text = own ?? p?.text[voice] ?? "";
  const limit = LIMITS[platform];
  const used = countText(platform, text);
  const field = useRef<HTMLTextAreaElement>(null);
  const writing = own !== null && (
    <>
      <textarea
        ref={field}
        aria-label="Write the first post"
        value={own}
        rows={5}
        placeholder="Write the post the way you would"
        onChange={(e) => onOwn(e.target.value)}
        className="mt-1 block w-full resize-none rounded-md border border-line-strong bg-transparent p-2 text-sm leading-[21px] placeholder:text-ink-3 focus:border-ink-3 focus:outline-none"
      />
      <div className="mt-1 flex justify-end"><EmojiButton field={field} value={own} onChange={onOwn} label="Add an emoji to the first post" /></div>
    </>
  );
  return (
    <aside aria-label="Preview" className="px-10 pb-s3 pt-7">
      <div className="flex items-center justify-between">
        <SectionHead>Preview</SectionHead>
        <Segmented
          label="Platform"
          value={platform}
          onChange={onPlatform}
          options={PLATFORMS.map((id) => ({ id, name: PLATFORM_NAMES[id], label: <PlatformMark platform={id} size={16} /> }))}
        />
      </div>
      {p ? (
        <article data-platform={platform} className={`${CARD} mt-s2 flex gap-s2 p-4`}>
          <WorkspaceLogo size={40} />
          <div className="min-w-0 flex-1">
            <p className="text-sm"><span className="font-semibold">{p.brand}</span> <span className="text-ink-2">{p.handle} · now</span></p>
            {writing || <p data-preview-text className="mt-1 whitespace-pre-wrap text-sm leading-[21px]">{text}</p>}
            <div data-card className="m-photo relative mt-s2 flex aspect-[1.9] flex-col justify-between gap-s2 rounded-2xl p-s3" style={brandCardStyle(p.card.photo)}>
              <PhotoBackdrop photo={p.card.photo} />
              <p className="relative flex items-center justify-between text-[13px]"><span className="flex items-center gap-2 font-semibold"><WorkspaceLogo size={18} />{p.brand}</span><span className="text-[11px] opacity-70">{p.card.kicker}</span></p>
              <p className="relative flex flex-wrap items-end justify-between gap-x-s2 gap-y-1">
                <span className="text-[72px] font-bold leading-[0.9] tracking-[-0.04em]">{p.card.big}</span>
                <span className="ml-auto text-right text-[12px] leading-[18px] opacity-80">{p.card.lines.map((l) => <span key={l} className="block">{l}</span>)}</span>
              </p>
            </div>
          </div>
        </article>
      ) : writing ? (
        <article data-platform={platform} className={`${CARD} mt-s2 p-4`}>{writing}</article>
      ) : (
        <div data-empty className={`${CARD} mt-s2 px-6 py-6 text-sm text-ink-2`}>The preview appears after your first draft.</div>
      )}
      {(p || own !== null) && (
        <p className="mt-s1 flex items-center justify-between px-1 text-[13px] text-ink-2">
          <span className="flex items-center gap-s2">
            {p?.when}
            {own === null && <button type="button" className={quiet} onClick={onEdit}>Edit</button>}
          </span>
          <span data-count data-over={used > limit || undefined} className="font-mono">{used} / {limit}</span>
        </p>
      )}
    </aside>
  );
}

/* `saved` is what the engine already holds from an earlier Set up: it starts the choices where they were left. `onFinish`
   resolves once the engine has saved the result; until then nothing is shown as done, and a refusal stays on the page. */
export function SetupView({ data, saved, focusAccount, onFinish, onLater, onConnect, connecting, login, connectionWarning }: { data: SetupData; saved?: SavedSetup; focusAccount?: string; onFinish(result: SetupResult): Promise<void>; onLater(): void; onConnect?(account: SetupAccount): void; connecting?: boolean; login?: ConnectSnapshot; connectionWarning?: React.ReactNode }) {
  const kept = saved?.done ? saved : undefined;
  const [demoConnected, setDemoConnected] = useState<string[]>([]);
  const accounts = data.accounts.map((a) => !onConnect && demoConnected.includes(a.id) ? { ...a, connected: true } : a);
  const connected = accounts.filter((a) => a.connected);
  const loginTarget = login?.target?.view === "setup" ? login.target : undefined;
  const loginNetwork = loginTarget && accounts.filter((a) => a.platform === loginTarget.platform);
  const loginRow = loginTarget && (login?.account ? connectedLoginAccount(accounts, login.account)
    : loginNetwork?.find((a) => a.id === loginTarget.accountId)
      ?? loginNetwork?.find((a) => !a.connected));
  const detachedLogin = loginTarget && !login?.account && !loginRow;
  // a typed set up lists only what the engine already holds, so all of it is added
  const [added, setAdded] = useState<string[]>(data.sources.filter((s) => data.typed || kept?.sources.some((k) => k.name === s.name)).map((s) => s.id));
  const [mine, setMine] = useState<SetupSource[]>([]);
  const [address, setAddress] = useState("");
  const sources = [...data.sources, ...mine];
  const addAddress = () => {
    const name = address.trim();
    if (!name) return;
    const id = `typed-${mine.length}`;
    // the engine says whether it is a feed, a website or a GitHub repository, from what the address answers with
    setMine((m) => [...m, { id, name, detail: "", kind: "site" }]);
    setAdded((a) => [...a, id]);
    setAddress("");
  };
  const [voice, setVoice] = useState<Voice>(kept?.voice || "Plain");
  // "Write your own": the first post in the person's words. The engine keeps a voice from the presets, so `voice` stays
  // the one it started from and the words they wrote go with it as a sample of how they sound.
  const [useOwn, setUseOwn] = useState(false);
  const [ownText, setOwnText] = useState("");
  const [samples, setSamples] = useState<VoiceSample[]>(kept ? kept.samples.map((text, i) => ({ id: `saved-${i}`, text, date: "Saved" })) : data.samples);
  const [paste, setPaste] = useState("");
  const pasteField = useRef<HTMLInputElement>(null);
  const [platform, setPlatform] = useState<Platform>("x");
  const [advanced, setAdvanced] = useState(false);
  const [neverSay, setNeverSay] = useState<string[]>(kept ? kept.neverSay : data.neverSay);
  const [phrase, setPhrase] = useState("");
  const phraseField = useRef<HTMLInputElement>(null);
  const [approve, setApprove] = useState(kept?.approve ?? true);
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState(false);

  // "Write your own" needs words: an empty box must not quietly save the preset instead
  const canSave = connected.length > 0 || !!kept;
  const ready = canSave && !saving && !connecting && !(useOwn && !ownText.trim());
  const addSample = () => {
    const text = paste.trim();
    if (!text) return;
    setSamples((s) => [{ id: `own-${s.length}`, text, platform, date: "Now" }, ...s]);
    setPaste("");
  };
  const addPhrase = () => {
    const p = phrase.trim();
    if (p && !neverSay.includes(p)) setNeverSay((n) => [...n, p]);
    setPhrase("");
  };
  const editSample = (id: string, text: string) => setSamples((s) => s.map((x) => (x.id === id ? { ...x, text } : x)));
  const chooseVoice = (v: Voice | "own") => {
    if (v === "own") {
      if (!ownText) setOwnText(data.preview?.text[voice] ?? "");
      setUseOwn(true);
    } else {
      setVoice(v);
      setUseOwn(false);
    }
  };
  const finish = async () => {
    if (!ready) return;
    setSaving(true);
    setFailed(false);
    const written = useOwn ? ownText.trim() : "";
    const sounds = written ? [{ id: "own-first", text: written, platform, date: "Now" }, ...samples] : samples;
    try {
      await onFinish({ accounts: connected, sources: sources.filter((s) => added.includes(s.id)), voice, samples: sounds, neverSay, approve });
    } catch {
      setFailed(true);
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <PageHeader title="Set up">
          <button type="button" className={quiet} onClick={onLater}>Later</button>
          <button type="button" className={`${mainTone} px-4 py-2`} disabled={!ready} title={ready || saving || connecting ? undefined : !canSave ? "Add an account first" : "Write your first post first"} onClick={finish}>
            Start drafting <ReturnIcon size={14} />
          </button>
        </PageHeader>
      </div>
      {failed && <p role="alert" data-state="error" className="px-10 pt-s2 text-sm text-[var(--fail)]">Couldn't save. Nothing was changed, try again.</p>}
      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto min-[1280px]:grid min-[1280px]:grid-cols-[minmax(0,1.25fr)_minmax(0,1fr)] min-[1280px]:grid-rows-[minmax(0,1fr)] min-[1280px]:overflow-hidden">
        <div className="space-y-s4 px-10 pb-s4 pt-7 min-[1280px]:overflow-y-auto">
          <section aria-label="Accounts">
            <SectionHead>Accounts</SectionHead>
            {connectionWarning}
            {detachedLogin && login && <ConnectStatus login={login} compact />}
            <ul className={`${CARD} mt-s2 overflow-hidden`}>
              {accounts.map((a, i) => (
                <AccountRow key={a.id} account={a} busy={connecting || saving || (login?.phase === "waiting" &&
                  (a === loginRow || (detachedLogin && a.platform === loginTarget.platform)))} anotherSlot={data.typed} focus={a.id === focusAccount}
                  login={a === loginRow ? login : undefined}
                  onConnect={() => {
                    if (onConnect) onConnect(a);
                    else setDemoConnected((current) => [...current, a.id]);
                    if (PLATFORMS.includes(a.platform)) setPlatform(a.platform);
                  }}
                  onAnother={a.connected && onConnect && !accounts.slice(i + 1).some((b) => b.platform === a.platform && b.connected)
                    ? () => onConnect(a) : undefined} />
              ))}
            </ul>
          </section>

          <section aria-label="Sources">
            <SectionHead>Sources</SectionHead>
            <ul className={`${CARD} mt-s2 overflow-hidden`}>
              {sources.map((s) => (
                <SourceRow key={s.id} source={s} added={added.includes(s.id)} onAdd={() => setAdded((a) => [...a, s.id])} />
              ))}
              {data.typed && (
                <li className="border-t border-line px-s2 py-[11px] first:border-t-0">
                  <form className="flex items-center gap-s1" onSubmit={(e) => { e.preventDefault(); addAddress(); }}>
                    <input aria-label="Feed or website address" placeholder="Feed or website address" value={address} onChange={(e) => setAddress(e.target.value)} className={FIELD} />
                    <button type="submit" className={button} disabled={!address.trim()}>Add</button>
                  </form>
                </li>
              )}
            </ul>
          </section>

          <section aria-label="Voice">
            <SectionHead>Voice</SectionHead>
            <div className="mt-s1">
              <Segmented<Voice | "own">
                label="Voice"
                value={useOwn ? "own" : voice}
                onChange={chooseVoice}
                options={[...VOICES.map((v) => ({ id: v, label: v })), { id: "own" as const, label: "Write your own" }]}
              />
            </div>
            <h3 className="mb-1 mt-s3 text-[13px] font-medium text-ink-2">Sounds like</h3>
            <ul>
              {samples.map((s) => (
                <SampleRow key={s.id} sample={s} onSave={(text) => editSample(s.id, text)} />
              ))}
            </ul>
            <form className="mt-s1 flex gap-s1" onSubmit={(e) => { e.preventDefault(); addSample(); }}>
              <input ref={pasteField} aria-label="Paste a post of yours" placeholder="Paste a post of yours" value={paste} onChange={(e) => setPaste(e.target.value)} className={FIELD} />
              <EmojiButton field={pasteField} value={paste} onChange={setPaste} label="Add an emoji to the sample" />
              <button type="submit" className={button} disabled={!paste.trim()}>Add</button>
            </form>
          </section>

          <section aria-label="Advanced">
            <button type="button" aria-expanded={advanced} onClick={() => setAdvanced((a) => !a)} className="flex items-center gap-1.5 text-[13px] font-medium text-ink-2 hover:text-ink">
              {advanced ? <ChevronDownIcon size={14} /> : <ChevronRightIcon size={14} />}
              Advanced
            </button>
            {advanced && (
              <div className="mt-s2 space-y-s3">
                <div>
                  <h3 className="mb-1 text-[13px] font-medium text-ink-2">Never say</h3>
                  <ul className="flex flex-wrap items-center gap-s1">
                    {neverSay.map((n) => (
                      <li key={n} className="flex items-center gap-2 rounded-md bg-surface-2 px-3 py-1.5 text-sm">
                        {n}
                        <button type="button" aria-label={`Remove ${n}`} className="text-ink-3 hover:text-ink" onClick={() => setNeverSay((l) => l.filter((x) => x !== n))}><CloseIcon size={14} /></button>
                      </li>
                    ))}
                    <li>
                      <form className="flex items-center gap-1.5" onSubmit={(e) => { e.preventDefault(); addPhrase(); }}>
                        <PlusIcon size={14} className="text-ink-3" />
                        <input ref={phraseField} aria-label="Add a phrase" placeholder="Add" value={phrase} onChange={(e) => setPhrase(e.target.value)} className="w-24 bg-transparent text-sm placeholder:text-ink-3 focus:outline-none" />
                        <EmojiButton field={phraseField} value={phrase} onChange={setPhrase} label="Add an emoji to the phrase" />
                      </form>
                    </li>
                  </ul>
                </div>
                <div className={`${CARD} flex items-center justify-between gap-s2 px-5 py-4`}>
                  <span className="text-sm">Approve each post before it goes out</span>
                  <Switch on={approve} label="Approve each post" onChange={setApprove} />
                </div>
              </div>
            )}
          </section>
        </div>
        <div className="min-[1280px]:overflow-y-auto">
          <Preview
            preview={data.preview}
            voice={voice}
            own={useOwn ? ownText : null}
            platform={platform}
            onPlatform={setPlatform}
            onOwn={setOwnText}
            onEdit={() => { setOwnText(data.preview?.text[voice] ?? ""); setUseOwn(true); }}
          />
        </div>
      </div>
    </div>
  );
}
