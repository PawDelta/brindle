import { useEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { quiet } from "../../components/ui";
import { highlightCode } from "./codeHighlight";
import type { CodeHighlight } from "./codeHighlight.worker";

export function useNearCode(ref: RefObject<HTMLElement | null>, enabled = true): boolean {
  const [near, setNear] = useState(typeof IntersectionObserver === "undefined");
  useEffect(() => {
    const element = ref.current;
    if (!element || !enabled || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver((entries) => setNear(entries[entries.length - 1].isIntersecting),
      { root: element.closest('[role="log"]'), rootMargin: "800px 0px" });
    observer.observe(element);
    return () => observer.disconnect();
  }, [ref, enabled]);
  return near && enabled;
}

export function CodeCard({ text, name, language, download }: {
  text: string; name?: string; language: string; download?: ReactNode;
}) {
  const root = useRef<HTMLElement>(null);
  const near = useNearCode(root);
  const [expandedText, setExpandedText] = useState<string>();
  const expanded = expandedText === text;
  const normalized = text.replace(/\r\n?/g, "\n");
  const lines = normalized.replace(/\n$/, "").split("\n");
  const count = expanded ? lines.length : Math.min(12, lines.length);
  const shown = expanded || lines.length <= 12 ? normalized : lines.slice(0, count).join("\n");
  const [highlight, setHighlight] = useState<{ text: string; language: string; spans: CodeHighlight[] }>();
  const [copyState, setCopyState] = useState<{ text: string; failed: boolean }>();
  const prepared = highlight?.text === shown && highlight.language === language ? highlight : undefined;
  useEffect(() => {
    if (near && !prepared) return highlightCode(shown, language, (spans) => setHighlight({ text: shown, language, spans }));
  }, [near, prepared, shown, language]);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopyState({ text, failed: false });
    } catch {
      setCopyState({ text, failed: true });
    }
  };
  let offset = 0;
  const contents = prepared?.spans.map(([from, to, className]) => {
    const gap = shown.slice(offset, from);
    offset = to;
    return <span key={from}>{gap}<span className={className}>{shown.slice(from, to)}</span></span>;
  });
  return <section ref={root} aria-label={name || language || "Code"} data-testid="chat-code-card"
    className="my-1 min-w-0 overflow-hidden rounded-md border border-line bg-surface-2 text-ink">
    <header className="flex items-center gap-2 border-b border-line px-2 py-1 text-xs">
      <span className="min-w-0 flex-1 truncate font-mono">{name || language || "Code"}</span>
      <button type="button" className={quiet} onClick={() => void copy()}>Copy</button>
      {download}
      {copyState?.text === text && <span role={copyState.failed ? "alert" : "status"}>
        {copyState.failed ? "Copy failed" : "Copied"}
      </span>}
    </header>
    <div className="flex overflow-x-auto py-2 font-mono text-[12.5px] leading-5" tabIndex={0}>
      <div aria-hidden className="sticky left-0 shrink-0 select-none bg-surface-2 px-2 text-right whitespace-pre text-ink-3">
        {Array.from({ length: count }, (_, i) => i + 1).join("\n")}
      </div>
      <pre className="pr-3"><code>{contents}{shown.slice(offset)}</code></pre>
    </div>
    {lines.length > 12 && <button type="button" className={`${quiet} m-1 text-xs`} aria-expanded={expanded}
      onClick={() => setExpandedText(expanded ? undefined : text)}>
      {expanded ? "Show less" : `Show all ${lines.length} lines`}
    </button>}
  </section>;
}
