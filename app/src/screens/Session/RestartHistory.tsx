/* Earlier CLI sessions are read-only text above the current live terminal.
   The daemon owns their persistent order and marks each restart boundary. */
import { useContext, useEffect, useRef, useState } from "react";
import type { Transcript, TranscriptMessage } from "../../api/client";
import { DaemonContext } from "../../api/context";
import { providerLabel } from "../../api/providers";
import { BrindleAvatar } from "../../components/BrindleAvatar";
import { answerWithin } from "../../lib/answerWithin";

export function RestartHistory({ id, revision, showHistory }: { id: string; revision: string; showHistory: boolean }) {
  const client = useContext(DaemonContext);
  const cursor = useRef("0");
  const [messages, setMessages] = useState<TranscriptMessage[]>([]);
  const [providerSwitch, setProviderSwitch] = useState<Transcript["provider_switch"]>();
  const [failed, setFailed] = useState(false);
  const [visible, setVisible] = useState(() => !document.hidden);
  useEffect(() => {
    const onVisibility = () => setVisible(!document.hidden);
    document.addEventListener("visibilitychange", onVisibility);
    return () => document.removeEventListener("visibilitychange", onVisibility);
  }, []);
  useEffect(() => {
    if (!client || !visible) return;
    let current = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const read = () => {
      void answerWithin(client.transcript(id, cursor.current)).then((data) => {
        if (!current) return;
        cursor.current = data.cursor;
        const earlier = data.messages.filter((m) => m.history);
        if (data.reset || earlier.length) {
          setMessages((old) => data.reset ? earlier : [...old, ...earlier]);
        }
        setProviderSwitch(data.provider_switch);
        setFailed(false);
      }, () => {
        if (!current) return;
        setFailed(true);
        timer = setTimeout(read, 5000);
      });
    };
    read();
    return () => {
      current = false;
      clearTimeout(timer);
    };
  }, [client, id, revision, visible]);

  const switchedTo = providerSwitch?.provider === "antigravity" ? "Gemini" : providerLabel(providerSwitch?.provider ?? "");
  return (
    <>
      {showHistory && (messages.length > 0 || failed) && (
        <details open className="max-h-[40%] shrink-0 overflow-auto border-b border-shell-line bg-canvas px-s3 py-s2" data-testid="restart-history">
          <summary className="cursor-pointer text-xs text-ink-3">Earlier conversation · read only</summary>
          {messages.map((message, i) => message.role === "restart"
            ? <div key={i} role="separator" className="my-s2 flex items-center justify-center gap-1 border-t border-shell-line pt-s1 text-xs text-ink-3"><BrindleAvatar small />brindle restarted</div>
            : <div key={i} className="my-s2 text-sm" data-role={message.role}>
                <span className="text-xs text-ink-3">{message.role === "user" ? "You" : "Assistant"}</span>
                <p className="whitespace-pre-wrap break-words">{message.text}</p>
              </div>)}
          {failed && <p role="status" className="text-xs text-ink-3">Earlier conversation could not be loaded.</p>}
        </details>
      )}
      {providerSwitch && (
        <div className="shrink-0 bg-canvas p-s2">
          <p className="w-fit rounded-lg border border-line px-s2 py-s1 text-xs text-ink-2" data-testid="provider-switched">
            <strong className="font-semibold text-ink">Switched to {switchedTo}</strong> · {providerSwitch.workers_moved} worker{providerSwitch.workers_moved === 1 ? "" : "s"} moved
          </p>
        </div>
      )}
    </>
  );
}
