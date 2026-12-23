import { useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  ActivePingDeclineReadError, ActivePingDeclineUpgradeRequired, declineActivePingNotice, hasSavedActivePingDecline, migrateActivePingDecline, needsCountConsent,
  recordActivePingNotice, saveActivePingSettings, subscribeToActivePingSettings, type ActivePingStatus,
} from "../api/activePing";
import { DaemonError, type DaemonClient } from "../api/client";
import { privacyPolicy } from "../content/privacyPolicy";
import { UPGRADE_COMMAND } from "./EngineBanner";
import { button, quiet } from "./ui";

const NOTICE_EXPOSURE_MS = 3000;
const OVERLAYS = '[role="dialog"], [role="alertdialog"], dialog[open], [role="menu"], [role="listbox"], [popover], [data-popover]';

type NoticeError = { policyVersion: string } & (
  { kind: "wsl" | "turn-on" | "decline" } | { kind: "app"; message: string }
);

const declineError = "Couldn’t save your choice to keep the active-install count off.";

function noticeRefusal(cause: unknown, policyVersion: string): NoticeError | null {
  if (!(cause instanceof DaemonError)) return null;
  if (cause.code === "privacy_wsl_terminal_required") return { policyVersion, kind: "wsl" };
  if (cause.code === "privacy_app_unverified") return { policyVersion, kind: "app", message: cause.message };
  return null;
}

function isCovered(banner: HTMLElement): boolean {
  return Array.from(document.querySelectorAll(OVERLAYS)).some((dialog) => {
    if (dialog.closest('[hidden], [aria-hidden="true"]')) return false;
    const { display, visibility } = getComputedStyle(dialog);
    if (display === "none" || visibility === "hidden") return false;
    if (dialog.getAttribute("aria-modal") === "true" || (dialog.localName === "dialog" && dialog.matches(":modal"))) return true;
    const bounds = banner.getBoundingClientRect();
    const overlay = dialog.getBoundingClientRect();
    return overlay.top < bounds.bottom && overlay.bottom > bounds.top
      && overlay.left < bounds.right && overlay.right > bounds.left;
  });
}

/* Measure exposure in the foreground, with the banner clear of overlays. */
export function PrivacyNotice({ client, onOpenPolicy, covered = false }: { client: DaemonClient; onOpenPolicy: () => void; covered?: boolean }) {
  const [notice, setNotice] = useState<{ client: DaemonClient; status: ActivePingStatus } | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<NoticeError | null>(null);
  const [migrationError, setMigrationError] = useState<{
    client: DaemonClient; state: "load-failed" | "save-failed" | "engine-upgrade-required";
  } | null>(null);
  const generation = useRef(0);
  const displayed = useRef<typeof notice>(null);
  const banner = useRef<HTMLDivElement>(null);
  const optIn = notice !== null && needsCountConsent(notice.status);

  useEffect(() => {
    const current = ++generation.current;
    let settingsChanges = 0;
    let reads = 0;
    let refreshOnForeground = false;
    setNotice(null);
    setSaving(false);
    setError(null);
    setMigrationError(null);
    const showStatus = (status: ActivePingStatus) => {
      const declined = status.consent !== "granted" && !status.enabled && status.active_ping !== true
        && hasSavedActivePingDecline(status.policy_version);
      const optIn = needsCountConsent(status);
      // A seen notice can still need an opt-in answer. Require an explicit
      // notice_due in that case so older engines keep their behavior, and the
      // engine's policy to be this app's: turnOn can't answer for another one.
      const unanswered = optIn && status.notice_seen && status.notice_due === true
        && status.policy_version === privacyPolicy.version;
      const show = !status.notice_in_terminal && !status.notice_held && !declined
        && (unanswered || (!status.notice_seen && (optIn ? status.notice_due !== false : status.enabled)));
      refreshOnForeground = status.notice_held === true || declined || (show && optIn);
      setNotice(show ? { client, status } : null);
    };
    const unsubscribe = subscribeToActivePingSettings(client, (status) => {
      settingsChanges += 1;
      setMigrationError(null);
      showStatus(status);
    });
    /* Only the latest read counts, and none that a settings save overtook. */
    const read = () => {
      const mine = ++reads;
      const changes = settingsChanges;
      const isCurrent = () => generation.current === current && mine === reads && changes === settingsChanges;
      const migration = migrateActivePingDecline(client);
      void (migration ?? client.activePing().read()).then((status) => {
        if (isCurrent()) {
          setMigrationError(null);
          showStatus(status);
        }
      }, (cause: unknown) => {
        if (isCurrent() && migration) {
          refreshOnForeground = true;
          const state = cause instanceof ActivePingDeclineUpgradeRequired ? "engine-upgrade-required"
            : cause instanceof ActivePingDeclineReadError ? "load-failed" : "save-failed";
          setMigrationError({ client, state });
        }
      });
    };
    /* On return to the app, the sign-in or a terminal privacy choice may
       have changed which notice is due. */
    const onForeground = () => {
      if (refreshOnForeground && document.visibilityState === "visible") read();
    };
    read();
    window.addEventListener("focus", onForeground);
    document.addEventListener("visibilitychange", onForeground);
    return () => {
      ++generation.current;
      unsubscribe();
      window.removeEventListener("focus", onForeground);
      document.removeEventListener("visibilitychange", onForeground);
    };
  }, [client]);

  useLayoutEffect(() => {
    if (!notice || optIn || covered || notice.client !== client || displayed.current === notice) return;
    let frame: number | undefined;
    let visibleSince: number | undefined;
    const isVisible = () => document.visibilityState === "visible" && document.hasFocus();
    const reset = () => {
      if (frame !== undefined) cancelAnimationFrame(frame);
      frame = undefined;
      visibleSince = undefined;
    };
    const measure = (now: number) => {
      frame = undefined;
      if (!isVisible()) {
        reset();
        return;
      }
      if (!banner.current || isCovered(banner.current)) {
        visibleSince = undefined;
        frame = requestAnimationFrame(measure);
        return;
      }
      visibleSince ??= now;
      if (now - visibleSince < NOTICE_EXPOSURE_MS) {
        frame = requestAnimationFrame(measure);
        return;
      }
      displayed.current = notice;
      const current = generation.current;
      void recordActivePingNotice(client, privacyPolicy.version).catch((cause: unknown) => {
        const refusal = noticeRefusal(cause, notice.status.policy_version);
        if (generation.current === current && refusal) setError(refusal);
      });
    };
    const onWindowChange = () => {
      reset();
      if (isVisible() && displayed.current !== notice) frame = requestAnimationFrame(measure);
    };
    window.addEventListener("focus", onWindowChange);
    window.addEventListener("blur", onWindowChange);
    document.addEventListener("visibilitychange", onWindowChange);
    onWindowChange();
    return () => {
      reset();
      window.removeEventListener("focus", onWindowChange);
      window.removeEventListener("blur", onWindowChange);
      document.removeEventListener("visibilitychange", onWindowChange);
    };
  }, [client, notice, optIn, covered]);

  if (!notice || notice.client !== client) {
    if (migrationError?.client !== client) return null;
    return (
      <div role="alert" data-state={migrationError.state} className="px-s3 py-s1 text-xs text-sap">
        {migrationError.state === "engine-upgrade-required" ? (
          <>Update the brindle engine to save your privacy choice. If you installed it with uv, run <code>{UPGRADE_COMMAND}</code>.
            Then quit the app, run <code>brindle daemon stop</code> in the terminal where brindle runs, and reopen the app.</>
        ) : migrationError.state === "load-failed" ? "Couldn’t load privacy settings." : declineError}
      </div>
    );
  }
  const policyVersion = notice.status.policy_version;
  const currentError = error?.policyVersion === policyVersion ? error : null;
  const dismiss = () => setNotice(null);
  const decline = async () => {
    const current = generation.current;
    setSaving(true);
    setError(null);
    try {
      await declineActivePingNotice(client, policyVersion);
    } catch {
      if (generation.current === current) setError({ policyVersion, kind: "decline" });
    } finally {
      if (generation.current === current) setSaving(false);
    }
  };
  const turnOn = async () => {
    const current = generation.current;
    setSaving(true);
    setError(null);
    try {
      const status = await saveActivePingSettings(client, { enabled: true },
        policyVersion === privacyPolicy.version ? { policyVersion, shown: true } : undefined);
      if (generation.current !== current) return;
      if (needsCountConsent(status)) {
        setError({ policyVersion, kind: "turn-on" });
      }
    } catch (cause) {
      if (generation.current === current) {
        setError(noticeRefusal(cause, policyVersion) ?? { policyVersion, kind: "turn-on" });
      }
    } finally {
      if (generation.current === current) setSaving(false);
    }
  };
  const policyLink = (
    <a
      href="#privacy-policy"
      className="text-pass underline underline-offset-2"
      onClick={(event) => {
        event.preventDefault();
        if (!optIn) dismiss();
        onOpenPolicy();
      }}
    >
      privacy policy
    </a>
  );
  const message = currentError?.kind === "wsl" ? (
    <span role="alert">Run <code>brindle privacy on</code> in your WSL terminal {optIn
      ? "to turn on the active-install count."
      : "to manage the active-install count. The notice is shown in your WSL terminal."}</span>
  ) : currentError?.kind === "app" ? (
    <span role="alert">{currentError.message}</span>
  ) : optIn ? "Anonymous counts are off unless you turn them on." : null;
  return (
    <div ref={banner} className="flex shrink-0 flex-wrap items-center justify-between gap-s2 border-b border-line px-s3 py-s1 text-xs text-ink-2" role="status">
      <span className="min-w-56 flex-1">
        {/* A person asked only for the missing opt-in has seen this policy: it hasn't changed. */}
        {optIn && notice.status.notice_seen
          ? <>{message} See brindle’s {policyLink}.</>
          : <>{"brindle’s "}{policyLink}{" has changed."} {message}</>}
      </span>
      {optIn ? (
        <div className="flex items-center gap-s1">
          {currentError?.kind === "turn-on" && <span role="alert">Couldn’t turn on the active-install count.</span>}
          {currentError?.kind === "decline" && <span role="alert">{declineError}</span>}
          <button type="button" className={button} disabled={saving} onClick={() => void turnOn()}>Turn on</button>
          <button type="button" className={button} disabled={saving} onClick={() => void decline()}>No thanks</button>
        </div>
      ) : (
        <button
          type="button"
          aria-label="Dismiss"
          className={`${quiet} inline-flex size-6 shrink-0 items-center justify-center p-0`}
          onClick={dismiss}
        >
          ×
        </button>
      )}
    </div>
  );
}
