/* Document-wide awareness and the author's version controls. Section editors own their carets.
   Who else is in the doc shows as faces where this sits (the reader's toolbar); the strip under
   the toolbar (DocFreeze.tsx) says whether the text is live or locked, and holds Freeze and
   Reopen. The reader hands over the element to draw the strip into (`stripHost`); without one it
   is drawn here, after the faces. */
import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { EphemeralStore, LoroDoc } from "loro-crdt";
import { getUserEphemeralKey, type EphemeralState, type UserState } from "loro-codemirror";
import type { LiveChannel, LiveDocState, LiveRefusal } from "../../../api/client";
import { fromBase64 } from "../../../api/base64";
import { LIVE_RELOAD } from "../../../api/liveProtocol";
import { mask } from "../../../lib/redact";
import type { LiveClient } from "./DocEditor";
import { LiveStrip, LockStrip, OfflineStrip } from "./DocFreeze";
import { Avatar, personName } from "./PlanCards";
import { PRESENCE_TTL, peerClass } from "./docAwareness";

export type LiveCapability = "unknown" | "live" | "unsupported";

export interface LiveReviewState {
  state: LiveDocState;
  frozenTexts: Map<string, string> | null;
}

function readFrozenTexts(encoded: string): Map<string, string> | null {
  try {
    const snapshot = new LoroDoc();
    snapshot.import(fromBase64(encoded));
    const entries = Object.entries(snapshot.toJSON() as Record<string, unknown>);
    return new Map(entries.filter((entry): entry is [string, string] => typeof entry[1] === "string")
      .map(([section, text]) => [section, mask(text)]));
  } catch {
    return null;
  }
}

export function DocPresence({ client, visual, isAuthor, name, onState, onCapability, onText, refreshes = 0, mode = "editing", stripHost, reviewers = [], onHistory, onNewDraft, asBuilt, approvalNumber }: {
  client: LiveClient; visual: string; isAuthor: boolean; name: string;
  onState?(review: LiveReviewState | null): void;
  onCapability?(capability: LiveCapability): void;
  /* The doc's live text, each section's, as it stands now (everyone's typing included); null until known. */
  onText?(texts: Map<string, string> | null): void;
  /* Counts this person's changes to the review (a sign-off): each asks for the frozen version again. */
  refreshes?: number;
  /* The reader's mode: the live strip is for Editing (and for the author, who freezes). */
  mode?: "viewing" | "suggesting" | "editing";
  stripHost?: HTMLElement | null;
  /* Who signs a frozen version, by name: Freeze says it asks them. */
  reviewers?: string[];
  /* The plan's version was updated to match the code: its frozen text waits for no approval. */
  asBuilt?: boolean;
  /* The desktop author's approval label, when the plan reader owns the version picker. */
  approvalNumber?: number | null;
  /* Show what the frozen version changed (the reader's History tab). */
  onHistory?(): void;
  /* The plan's author on this machine: start a new draft from the frozen version through the plan
     route, which keeps its sign-offs. Without it the author's Reopen is the relay's, which withdraws them.
     Null: choosing Editing starts that draft, so the strip offers neither. */
  onNewDraft?: (() => void) | null;
}) {
  const channel = useRef<LiveChannel | null>(null);
  const [state, setState] = useState<LiveDocState | null>(null);
  const [connected, setConnected] = useState(false);
  const [peers, setPeers] = useState<UserState[]>([]);
  const [unsupported, setUnsupported] = useState(false);
  // The author's last Freeze or Reopen that didn't happen, and why (cleared by the next one).
  const [refused, setRefused] = useState<LiveRefusal | null>(null);
  // Bumped when the daemon replaced the text (LIVE_RELOAD): the channel opens again.
  const [opened, setOpened] = useState(0);
  const known = useRef({ client, visual, live: false });
  useEffect(() => {
    if (known.current.client !== client || known.current.visual !== visual) known.current = { client, visual, live: false };
    const confirm = () => { known.current.live = true; onCapability?.("live"); };
    const stores = new Map<string, EphemeralStore<EphemeralState>>();
    const identity = new LoroDoc();
    const userKey = getUserEphemeralKey(identity);
    const own = new EphemeralStore<EphemeralState>(PRESENCE_TTL);
    const refresh = () => {
      const people = new Map<string, UserState>();
      for (const store of stores.values()) for (const [key, value] of Object.entries(store.getAllStates())) {
        if (key.endsWith("-cm-user") && value && "name" in value && value.name !== name) people.set(value.name, value as UserState);
      }
      setPeers([...people.values()]);
    };
    // The live text, kept here for the reader: every window's changes arrive on this channel too.
    const text = new LoroDoc();
    const told = () => onText?.(new Map(Object.entries(text.toJSON() as Record<string, unknown>).filter((e): e is [string, string] => typeof e[1] === "string")));
    setState(null);
    onState?.(null);
    onText?.(null);
    onCapability?.(known.current.live ? "live" : "unknown");
    setUnsupported(false);
    setRefused(null);
    setConnected(false);
    setPeers([]);
    let stopRefresh = () => {};
    let previousSnapshot: string | undefined;
    let frozenTexts: Map<string, string> | null = null;
    const live = client.visualLive(visual, {
      onUpdate(bytes) {
        confirm();
        try {
          text.import(bytes);
          told();
        } catch {
          // Not a change this copy can take (its base is missing): the next snapshot brings it.
        }
      },
      onState(next) {
        confirm();
        setState(next);
        if (onState) {
          // Publish the signed text and its review state together. Sign-off refreshes
          // can update the state without changing the snapshot.
          const snapshot = next.lock === "sign_off" ? next.version?.snapshot : undefined;
          if (snapshot !== previousSnapshot) {
            frozenTexts = snapshot ? readFrozenTexts(snapshot) : null;
            previousSnapshot = snapshot;
          }
          onState({ state: next, frozenTexts });
        }
        setConnected(true);
      },
      onRefused(why) { setRefused(why); },
      onAwareness(section, bytes) {
        let store = stores.get(section);
        if (!store) {
          store = new EphemeralStore<EphemeralState>(PRESENCE_TTL);
          stores.set(section, store);
          store.subscribe(refresh);
        }
        store.apply(bytes);
      },
      onClose(code) {
        setConnected(false);
        onState?.(null);
        stopRefresh();
        if (code === LIVE_RELOAD) {
          setOpened((n) => n + 1);
          return;
        }
        // A missing initial document is definitive. A known live document stays locked on loss.
        if (code === 4404 && !known.current.live) {
          setUnsupported(true);
          onCapability?.("unsupported");
        }
      },
    });
    const off = own.subscribeLocalUpdates((bytes) => live.sendAwareness("__document__", bytes));
    const announce = () => own.set(userKey, { name, colorClassName: peerClass(name) });
    announce();
    const refreshing = setInterval(announce, PRESENCE_TTL / 3);
    stopRefresh = () => clearInterval(refreshing);
    channel.current = live;
    return () => {
      channel.current = null;
      stopRefresh();
      own.delete(userKey);
      off();
      own.destroy();
      live.close();
      for (const store of stores.values()) store.destroy();
    };
  }, [client, visual, name, onState, onCapability, onText, opened]);
  useEffect(() => {
    if (refreshes > 0) channel.current?.refresh();
  }, [refreshes]);
  if (unsupported) return null;
  const author = state?.author ?? "";
  const freeze = () => { setRefused(null); channel.current?.freeze(); };
  const reopen = () => { setRefused(null); channel.current?.reopen(); };
  const newDraft = onNewDraft === null ? null : onNewDraft && (() => { setRefused(null); onNewDraft(); });
  // Who is here, by first name: "You, Dana and Maya".
  const here = ["You", ...new Set(peers.map((p) => personName(p.name).split(" ")[0]))];
  // A lock whose version hasn't come in yet reads as an empty one.
  const lockedVersion = state?.version
    ? { ...state.version, approvalNumber: approvalNumber === undefined ? state.version.approvalNumber : approvalNumber }
    : { id: 0, writers: [], signOffs: [], snapshot: "" };
  const strip = state?.lock === "sign_off"
    ? <LockStrip version={lockedVersion} localDraft={approvalNumber === null} author={author} writers={lockedVersion.writers} isAuthor={isAuthor} connected={connected} refused={refused} onReopen={reopen} onNewDraft={newDraft} onHistory={onHistory} asBuilt={asBuilt} />
    : state?.lock === "author_offline"
      ? <OfflineStrip author={author} />
      : mode === "editing" || isAuthor || refused
        ? <LiveStrip isAuthor={isAuthor} author={author} here={here} reviewers={reviewers} editing={mode === "editing"} connected={connected} refused={refused} onFreeze={freeze} />
        : null;
  return (
    <>
      <ul aria-label="Others in this plan" className="m-0 flex list-none p-0" title={peers.length ? `${peers.map((p) => p.name).join(", ")} ${peers.length === 1 ? "is" : "are"} in this plan` : undefined}>
        {peers.map((peer, i) => (
          <li key={peer.name} className={`inline-flex rounded-full ${i ? "-ml-[5px] shadow-[0_0_0_1.5px_var(--canvas)]" : ""}`} data-peer={peer.name}>
            <Avatar who={peer.name} />
            <span aria-label="Caret colour" data-colour={peer.colorClassName} hidden />
          </li>
        ))}
      </ul>
      {strip && (stripHost ? createPortal(strip, stripHost) : stripHost === undefined ? strip : null)}
    </>
  );
}
