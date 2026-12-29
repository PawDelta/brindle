/* The profile photo's sheet: choose an image (the file picker, or drop one on the window), drag and
   zoom it inside a round window, Save or Remove. The crop is kept as a 256px JPEG the engine stores
   (PUT /v1/profile/photo); the arithmetic is crop.ts's, the browser calls are image.ts's. */

import { useContext, useEffect, useLayoutEffect, useRef, useState, type DragEvent, type KeyboardEvent, type PointerEvent, type WheelEvent } from "react";
import type { DaemonClient } from "../../api/client";
import { verifiedChatAccount } from "../../store/chatAccount";
import { StoreContext } from "../../store/useStore";
import { button as mediaButton, main as mediaMain } from "../../media/parts";
import { plain } from "../../api/wording";
import { machine } from "../../lib/platform";
import { LoadingButton } from "../LoadingButton";
import { Sheet } from "../Sheet";
import { notice, danger, main, quiet } from "../ui";
import { MAX_ZOOM, MIN_ZOOM, VIEW, clampZoom, cropRect, frame, scaleOf, type Framing } from "./crop";
import { ACCEPTED, MAX_PICK_BYTES, loadPhoto, renderPhoto, type Picked } from "./image";
import { photoStoreOf, useProfilePhoto, useProfilePhotoLoaded } from "./store";
import { teamPhotoServed, usePhotoChat } from "./team";

const STEP = 12;
const START: Framing = { zoom: MIN_ZOOM, x: 0, y: 0 };
// Link and photo availability can change during a reconnect to the same account.
const photoIdentity = (chat: ReturnType<typeof usePhotoChat>) => JSON.stringify([chat.org, chat.me?.sub, chat.gen]);

/* `media` draws the buttons as Media's; the sheet's surface follows from Media's root (media/palette.css). */
export function ProfilePhotoSheet({ client, onClose, media = false }: { client: DaemonClient; onClose(): void; media?: boolean }) {
  const chat = usePhotoChat();
  const store = useContext(StoreContext);
  const identity = photoIdentity(chat);
  const identityCurrent = () => !store || photoIdentity(store.getState().chat) === identity;
  const [openedFor] = useState(identity);
  const teamOn = teamPhotoServed(chat);
  const account = teamOn ? verifiedChatAccount(chat) : null;
  const kept = useProfilePhoto(account ?? undefined);
  const accountPhotoLoaded = useProfilePhotoLoaded(account ?? undefined);
  const localKept = useProfilePhoto();
  // After an account change, Save requires a new selection instead of sharing the stored photo.
  const canShareKept = !!(account && accountPhotoLoaded && kept === null && localKept && openedFor === identity);
  const shownKept = canShareKept ? localKept : kept;
  const { org, sub } = account ?? {};
  const accountKey = account ? identity : null;
  const input = useRef<HTMLInputElement>(null);
  const drag = useRef<{ pointer: number; from: { x: number; y: number }; at: Framing } | null>(null);
  const [picked, setPicked] = useState<Picked | null>(null);
  const [framing, setFraming] = useState<Framing>(START);
  const [over, setOver] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  // The latest file chosen: an earlier one still being read when a newer is chosen is dropped when it lands.
  const selection = useRef(0);
  const [reading, setReading] = useState(false);
  // Save and Remove share one guard: while either is out, the other (and a second press) does nothing.
  const sending = useRef(false);
  const [busy, setBusy] = useState(false);
  const [pendingFor, setPendingFor] = useState<string | null>(null);
  const [unsharedFor, setUnsharedFor] = useState<string | null>(null);
  const [unsharedEdit, setUnsharedEdit] = useState(false);
  const unshared = unsharedEdit || (accountKey !== null && unsharedFor === accountKey);
  const changes = useRef(0);

  useLayoutEffect(() => {
    setPicked(null);
    setFraming(START);
    setReading(false);
    setOver(false);
    setProblem(null);
    setUnsharedEdit(false);
    drag.current = null;
    return () => { selection.current++; };
  }, [identity]);

  useEffect(() => {
    if (!accountKey || !org || !sub) return;
    const began = changes.current;
    let current = true;
    void client.profilePhoto({ org, sub }).then(({ team_pending, team_unshared }) => {
      if (!current || sending.current || began !== changes.current) return;
      setPendingFor(team_pending ? accountKey : null);
      setUnsharedFor(team_unshared ? accountKey : null);
    }, () => undefined);
    return () => { current = false; };
  }, [client, org, sub, accountKey, chat.avatarRevision]);

  const choose = async (file: File | undefined) => {
    if (!file || !identityCurrent()) return;
    const mine = ++selection.current;
    if (!ACCEPTED.includes(file.type) || file.size > MAX_PICK_BYTES) {
      setReading(false);
      return setProblem(ACCEPTED.includes(file.type) ? "That image is too big." : "Pick a PNG, JPEG or WebP image.");
    }
    setReading(true);
    const current = () => mine === selection.current && identityCurrent();
    try {
      const next = await loadPhoto(file);
      if (!current()) return;
      setPicked(next);
      setFraming(START);
      setProblem(null);
    } catch (e) {
      if (current()) setProblem(plain(e instanceof Error ? e.message : String(e)));
    } finally {
      if (current()) setReading(false);
    }
  };

  const send = async (action: () => ReturnType<DaemonClient["saveProfilePhoto"]>, removing = false) => {
    if (sending.current || !identityCurrent()) return;
    sending.current = true;
    changes.current += 1;
    setBusy(true);
    setProblem(null);
    try {
      const { photo, team_pending, team_unshared } = await action();
      if (removing && account) photoStoreOf(client).set(null);
      photoStoreOf(client, account ?? undefined).set(photo);
      if (!identityCurrent()) return;
      if (team_pending || team_unshared) {
        setPicked(null);
        setPendingFor(team_pending ? accountKey : null);
        setUnsharedFor(null);
        setUnsharedEdit(!!team_unshared);
      } else onClose();
    } catch (e) {
      if (identityCurrent()) setProblem(plain(e instanceof Error ? e.message : String(e)));
    } finally {
      sending.current = false;
      setBusy(false);
    }
  };

  const move = (next: Partial<Framing>) => picked && setFraming((was) => frame(picked, { ...was, ...next }));

  const onDrop = (e: DragEvent) => {
    e.preventDefault();
    setOver(false);
    void choose(e.dataTransfer.files[0]);
  };
  const onPointerDown = (e: PointerEvent<HTMLDivElement>) => {
    if (!picked) return;
    drag.current = { pointer: e.pointerId, from: { x: e.clientX, y: e.clientY }, at: framing };
    e.currentTarget.setPointerCapture?.(e.pointerId);
  };
  const onPointerMove = (e: PointerEvent<HTMLDivElement>) => {
    const d = drag.current;
    if (d && d.pointer === e.pointerId) move({ x: d.at.x + e.clientX - d.from.x, y: d.at.y + e.clientY - d.from.y });
  };
  const onPointerEnd = (e: PointerEvent<HTMLDivElement>) => {
    if (drag.current?.pointer === e.pointerId) drag.current = null;
  };
  const onWheel = (e: WheelEvent) => picked && move({ zoom: clampZoom(framing.zoom - e.deltaY / 400) });
  const onArrow = (e: KeyboardEvent) => {
    const by = { ArrowLeft: [STEP, 0], ArrowRight: [-STEP, 0], ArrowUp: [0, STEP], ArrowDown: [0, -STEP] }[e.key];
    if (!picked || !by) return;
    e.preventDefault();
    move({ x: framing.x + by[0], y: framing.y + by[1] });
  };

  const save = () => {
    if (reading) return;
    if (picked) void send(() => client.saveProfilePhoto(renderPhoto(picked, cropRect(picked, framing)), account ?? undefined));
    else if (canShareKept) void send(() => client.saveProfilePhoto(localKept, account));
  };
  const remove = () => send(() => client.removeProfilePhoto(account ?? undefined), true);

  const scale = picked ? scaleOf(picked, framing.zoom) : 1;
  return (
    <Sheet
      label="Profile photo"
      title="Profile photo"
      fixed
      centered={teamOn && !media}
      testId="profile-photo-sheet"
      onClose={onClose}
      footer={
        <>
          <LoadingButton className={media ? mediaMain : main} disabled={(!picked && !canShareKept) || reading || busy} busy={busy} onClick={save}>
            Save
          </LoadingButton>
          {kept && (
            <LoadingButton className={media ? danger : quiet} disabled={busy} busy={busy} onClick={remove}>
              Remove
            </LoadingButton>
          )}
        </>
      }
    >
      <div
        className="flex flex-1 flex-col items-center justify-center gap-s2"
        data-state={picked || canShareKept ? "editing" : "empty"}
        onDragOver={(e) => {
          e.preventDefault();
          setOver(true);
        }}
        onDragLeave={() => setOver(false)}
        onDrop={onDrop}
      >
        <div
          role="group"
          aria-label="Crop"
          tabIndex={picked || canShareKept ? 0 : -1}
          data-testid="photo-crop"
          className={`relative touch-none select-none overflow-hidden rounded-full bg-surface-2 outline-offset-4 ${picked ? "cursor-grab active:cursor-grabbing" : ""} ${over ? "ring-2 ring-ink" : "ring-1 ring-line-strong"}`}
          style={{ width: VIEW, height: VIEW }}
          onPointerDown={onPointerDown}
          onPointerMove={onPointerMove}
          onPointerUp={onPointerEnd}
          onPointerCancel={onPointerEnd}
          onWheel={onWheel}
          onKeyDown={onArrow}
        >
          {picked ? (
            <img
              src={picked.src}
              alt=""
              draggable={false}
              className="pointer-events-none absolute left-1/2 top-1/2 max-w-none"
              style={{ width: picked.width * scale, height: picked.height * scale, transform: `translate(calc(-50% + ${framing.x}px), calc(-50% + ${framing.y}px))` }}
            />
          ) : shownKept ? (
            <img src={shownKept} alt="" className="size-full object-cover" />
          ) : (
            <svg aria-hidden="true" viewBox="0 0 24 24" className="size-full p-[72px] text-ink-3" fill="none" stroke="currentColor" strokeWidth="1.2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M12 4a4 4 0 1 0 0 8 4 4 0 0 0 0-8M5 21v-2a7 7 0 0 1 14 0v2" />
            </svg>
          )}
        </div>
        {picked && (
          <input
            type="range"
            aria-label="Zoom"
            min={MIN_ZOOM}
            max={MAX_ZOOM}
            step={0.01}
            value={framing.zoom}
            onChange={(e) => move({ zoom: Number(e.target.value) })}
            className="w-[min(240px,100%)] accent-[var(--pass)]"
          />
        )}
        <input
          ref={input}
          type="file"
          accept={ACCEPTED.join(",")}
          aria-label="Choose image"
          className="sr-only"
          onChange={(e) => {
            void choose(e.target.files?.[0]);
            e.target.value = "";
          }}
        />
        <button type="button" className={media ? mediaButton : quiet} onClick={() => input.current?.click()}>
          {picked ? "Choose another" : "Choose image"}
        </button>
        {teamOn && <p className="text-center text-xs text-ink-2">Your team sees this in Team chat, the Inbox and plans.</p>}
        {(unshared || (accountKey && pendingFor === accountKey)) && (
          <p role="status" className={notice}>
            {kept
              ? unshared ? `Saved on this ${machine()}. The new photo wasn’t shared with your team.` : `Saved on this ${machine()}. Your team can’t see the new photo yet.`
              : unshared
                ? `Removed from this ${machine()}. Your team may still see the old photo.`
                : `Removed from this ${machine()}. Removal from Team chat is pending.`}
          </p>
        )}
        {problem && (
          <p role="alert" className={notice}>
            {problem}
          </p>
        )}
      </div>
    </Sheet>
  );
}
