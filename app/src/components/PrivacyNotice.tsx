import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { recordActivePingNotice } from "../api/activePing";
import type { DaemonClient } from "../api/client";
import { privacyPolicy } from "../content/privacyPolicy";
import { quiet } from "./ui";

const NOTICE_EXPOSURE_MS = 3000;
const DIALOGS = '[role="dialog"], [role="alertdialog"], dialog[open]';

function isCovered(banner: HTMLElement): boolean {
  return Array.from(document.querySelectorAll(DIALOGS)).some((dialog) => {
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

/* The notice shows while the count is on and the current policy is unseen.
   Measure exposure in the foreground, with the banner clear of overlays. */
export function PrivacyNotice({ client, onOpenPolicy, covered = false }: { client: DaemonClient; onOpenPolicy: () => void; covered?: boolean }) {
  const [notice, setNotice] = useState<{ client: DaemonClient } | null>(null);
  const displayed = useRef<typeof notice>(null);
  const banner = useRef<HTMLParagraphElement>(null);

  useEffect(() => {
    let live = true;
    setNotice(null);
    void client.activePing().read().then((status) => {
      if (live) setNotice(status.notice_seen || !status.enabled ? null : { client });
    }, () => undefined);
    return () => { live = false; };
  }, [client]);

  useLayoutEffect(() => {
    if (!notice || covered || notice.client !== client || displayed.current === notice) return;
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
      void recordActivePingNotice(client, privacyPolicy.version).catch(() => undefined);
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
  }, [client, notice, covered]);

  if (!notice || notice.client !== client) return null;
  const dismiss = () => setNotice(null);
  return (
    <p ref={banner} className="flex shrink-0 items-center justify-between gap-s2 border-b border-line px-s3 py-s1 text-xs text-ink-2" role="status">
      <span>
        The app and CLI can each send a random install ID once a day with the source, version, OS family,
        install age and signed-in state. The app can also send first-use steps. See our{" "}
        <a
          href="#privacy-policy"
          className="text-pass underline underline-offset-2"
          onClick={(event) => {
            event.preventDefault();
            dismiss();
            onOpenPolicy();
          }}
        >
          privacy policy
        </a>. Turn it off in Settings › Privacy.
      </span>
      <button
        type="button"
        aria-label="Dismiss"
        className={`${quiet} inline-flex size-6 shrink-0 items-center justify-center p-0`}
        onClick={dismiss}
      >
        ×
      </button>
    </p>
  );
}
