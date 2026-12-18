/* The daemon through the app's shell (src-tauri/src/daemon.rs). The shell
   reads ~/.brindle/daemon.json, starts `brindle daemon` when none runs, and
   talks to its Unix socket; the webview never sees the token. So a client
   made here has a placeholder base URL and an empty token: `tauriFetch` and
   `tauriSocket` carry the path to the shell, which adds the real ones. */

import { Channel, invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import { DaemonClient } from "./client";
import { DaemonError } from "./errors";
import type { DeepLinkSource } from "../lib/deeplink";
import type { WebSocketFactory, WebSocketLike } from "./events";

/* Never fetched: only its path and query reach the shell. */
const SHELL_URL = "http://brindle-daemon.invalid";

/* The running daemon, as the shell reports it. */
export interface EngineInfo {
  version: string;
  pid: number;
}

/* Find the daemon, starting it first when none runs. Rejects with the
   shell's reason (brindle isn't installed, the daemon didn't start ...). */
export function connectDaemon(): Promise<EngineInfo> {
  return invoke<EngineInfo>("daemon_connect");
}

interface Reply {
  status: number;
  body: string;
}

/* `fetch` for DaemonClient. A rejection (no answer at all) surfaces as the
   client's "unreachable" error, as a refused fetch would. */
export const tauriFetch: typeof fetch = async (input, init) => {
  const url = new URL(input instanceof Request ? input.url : String(input));
  const reply = await invoke<Reply>("daemon_request", {
    method: init?.method ?? "GET",
    path: url.pathname + url.search,
    body: typeof init?.body === "string" ? init.body : null,
  }).catch((error: unknown) => {
    const failure = error as { message?: unknown; not_sent?: unknown } | null;
    if (typeof failure?.message !== "string" || typeof failure.not_sent !== "boolean") throw error;
    const unreachable = new DaemonError("unreachable", failure.message, 0);
    unreachable.requestNotSent = failure.not_sent;
    throw unreachable;
  });
  return new Response(reply.body === "" ? null : reply.body, { status: reply.status });
};

/* What the shell sends for a socket: opened, a text frame, a binary frame
   (base64: a terminal's bytes), or the close code. */
type Frame = { kind: "open" } | { kind: "text"; data: string } | { kind: "binary"; data: string } | { kind: "close"; code: number };

/* A base64 frame as the bytes a WebSocket with binaryType "arraybuffer" delivers. */
export function decodeBinary(data: string): ArrayBuffer {
  const text = atob(data);
  const bytes = new Uint8Array(text.length);
  for (let i = 0; i < text.length; i++) bytes[i] = text.charCodeAt(i);
  return bytes.buffer;
}

/* A WebSocket for EventStream (api/events.ts), opened by the shell
   (daemon_stream_open), which sends the token as the first frame itself:
   the client's own first frame, its token, is dropped. Every frame after it
   goes to the daemon through daemon_stream_send, one after another in the
   order sent: each waits for the one before it (and the first for the
   stream's id), since two invokes in flight at once could reach the socket
   in either order. A close takes no more frames, and closes the stream once
   the ones sent before it have gone. */
export const tauriSocket: WebSocketFactory = (url) => {
  const { pathname, search } = new URL(url);
  let id: number | null = null;
  let closed = false;
  let tokenSent = false;
  const channel = new Channel<Frame>();
  const opened = invoke<number>("daemon_stream_open", { path: pathname + search, channel });
  // Sends queue on the open, then on each other.
  let sends: Promise<unknown> = opened.catch(() => {});
  const socket: WebSocketLike = {
    send(data) {
      if (!tokenSent) {
        tokenSent = true;
        return;
      }
      if (closed) return;
      sends = sends
        .then(() => (id === null ? undefined : invoke("daemon_stream_send", { id, data })))
        .catch(() => {
          // The stream is gone; its close frame says so.
        });
    },
    close() {
      if (closed) return;
      closed = true;
      sends = sends.then(() => (id === null ? undefined : invoke("daemon_stream_close", { id }))).catch(() => {});
    },
    onopen: null,
    onmessage: null,
    onclose: null,
    onerror: null,
  };
  channel.onmessage = (frame) => {
    if (frame.kind === "open") socket.onopen?.({});
    else if (frame.kind === "text") socket.onmessage?.({ data: frame.data });
    else if (frame.kind === "binary") socket.onmessage?.({ data: decodeBinary(frame.data) });
    else socket.onclose?.({ code: frame.code });
  };
  opened.then(
    (found) => {
      // Set before the queued sends (and a close) run: they wait on this same open.
      id = found;
    },
    // Refused outright (a route the shell won't carry); one that can't connect
    // closes 1006 on the channel instead.
    () => {
      socket.onerror?.({});
      socket.onclose?.({ code: 1006 });
    },
  );
  return socket;
};

/* What the shell's `install_cli` did (src-tauri/src/engine.rs CliLink): the
   link it made, `<dir>/brindle`, and the bundled engine's launcher it points at. */
export interface CliLink {
  path: string;
  target: string;
}

/* Put the `brindle` command on the person's PATH: the shell links its
   bundled engine's brindle into ~/.local/bin (the `install_cli` command of
   src-tauri/src/engine.rs). Rejects with the shell's reason: a build with no
   engine, an app run from the .dmg, something else already there. */
export function installCli(): Promise<CliLink> {
  return invoke<CliLink>("install_cli");
}

/* Settings' staff-only Update (owner decision; the only way a release
   candidate updates, src-tauri/src/updates.rs): `install` checks this build's
   feed and installs an update found, answering its version, or null when
   this is the latest; `restart` starts the app again on it. */
export interface AppUpdater {
  install: () => Promise<string | null>;
  restart: () => Promise<void>;
}

export const appUpdater: AppUpdater = {
  install: () => invoke<string | null>("app_update_install"),
  restart: () => invoke<void>("app_restart"),
};

/* App updates as the shell has them (src-tauri/src/updates.rs UpdateStatus):
   this build's version; whether it updates by itself (a release; not an rc
   or a staff build); an update installed and waiting for the restart; an
   update the last look found, not installed (its version and release notes),
   and whether the person set it aside ("Later"); the version this launch was
   updated to, until dismissed; when this machine last checked (seconds since
   the epoch); a check under way. */
export interface AppUpdateStatus {
  /* A dismissed Inbox card still leaves the installed update ready in Settings. */
  pending_dismissed?: boolean;
  version: string;
  automatic: boolean;
  pending: string | null;
  /* rollback: the feed was rolled back to this older release (app/README.md, "Rolling back"). */
  available: { version: string; notes: string | null; rollback?: boolean } | null;
  later: boolean;
  updated: string | null;
  last_checked: number | null;
  checking: boolean;
}

/* The shell's own updates, for the update banner, the Inbox and Settings'
   About: `status` now, `check` (Check now: look for an update and offer it,
   answering the status after), `updateNow` (install the update, telling
   `progress` how it goes, then the app restarts into it; answers its
   version, or null when there is nothing newer), `later` (set the offer
   aside until a newer one), `restart` into an installed update, `dismiss`
   its Inbox card, and `watch` each change the shell announces (a
   look in the background), resolving once it listens, to a function that
   stops watching. */
export interface AppUpdates {
  status: () => Promise<AppUpdateStatus>;
  check: () => Promise<AppUpdateStatus>;
  updateNow: (progress: (p: ReleaseProgress) => void) => Promise<string | null>;
  later: () => Promise<void>;
  restart: () => Promise<void>;
  dismiss: () => Promise<void>;
  watch: (on: (status: AppUpdateStatus) => void) => Promise<() => void>;
}

export const appUpdates: AppUpdates = {
  status: () => invoke<AppUpdateStatus>("app_update_status"),
  check: () => invoke<AppUpdateStatus>("app_update_check"),
  updateNow: (progress) => release("app_update_now", progress),
  later: () => invoke<void>("app_update_later"),
  restart: () => invoke<void>("app_restart"),
  dismiss: () => invoke<void>("app_update_dismiss"),
  watch: (on) => listen<AppUpdateStatus>("app-update", (e) => on(e.payload)),
};

/* brindle:// links the app is opened with (src-tauri/src/deep_links.rs): the shell keeps them until
   the page takes them, and its "deep-link" event only says some are waiting. */
export const deepLinks: DeepLinkSource = {
  take: () => invoke<string[]>("deep_link_take"),
  // Listens for the page's lifetime: the app has one inbox (lib/deeplink.ts DeepLinkInbox).
  subscribe: (nudge) => listen("deep-link", () => nudge()),
};

/* What's new in brindle `version`: its release notes on the site. */
export const releaseNotesUrl = (version: string) => `https://getbrindle.io/changelog/#${encodeURIComponent(version)}`;

/* How the shell's release-branch install goes (src-tauri/src/updates.rs
   ReleaseProgress): the build found, the bytes downloaded so far (of
   `total`, when known), installing. */
export type ReleaseProgress =
  | { kind: "found"; version: string }
  | { kind: "downloading"; downloaded: number; total: number | null }
  | { kind: "installing" };

/* Settings' staff-only "Install latest release-branch build"
   (app_release_build_install, src-tauri/src/updates.rs): `install` installs
   the release/desktop pipeline's latest build, telling `progress` how it
   goes, and answers its version, or null when this build is it already or
   newer; `restart` starts the app again on it. The shell picks the feed and
   checks staff itself; nothing here names a URL. */
export interface ReleaseBuildUpdater {
  install: (progress: (p: ReleaseProgress) => void) => Promise<string | null>;
  restart: () => Promise<void>;
  /* Staff on a release-branch build: install the stable feed's build over it
     (app_return_to_stable), checked against the production key; same answers. */
  /* The stable version it would install (app_stable_check), or null when
     there is none to return to; the person confirms that version, and the
     install (app_return_to_stable) refuses if the feed now names another. */
  checkStable: () => Promise<string | null>;
  returnToStable: (progress: (p: ReleaseProgress) => void, version: string) => Promise<string | null>;
}

function release(cmd: string, progress: (p: ReleaseProgress) => void, args: Record<string, unknown> = {}) {
  const onProgress = new Channel<ReleaseProgress>();
  onProgress.onmessage = progress;
  return invoke<string | null>(cmd, { onProgress, ...args });
}

export const releaseBuildUpdater: ReleaseBuildUpdater = {
  install: (progress) => release("app_release_build_install", progress),
  checkStable: () => invoke<string | null>("app_stable_check"),
  returnToStable: (progress, version) => release("app_return_to_stable", progress, { version }),
  restart: () => invoke<void>("app_restart"),
};

/* Settings' About (src-tauri/src/about.rs): the app's version and the license
   files the bundle carries, each null when this build has none (a dev build). */
export interface About {
  version: string;
  files: { name: string; text: string | null }[];
}

export function readAbout(): Promise<About> {
  return invoke<About>("about_read");
}

export function tauriClient(): DaemonClient {
  return new DaemonClient({ baseUrl: SHELL_URL, token: "", fetch: tauriFetch, connect: tauriSocket });
}
