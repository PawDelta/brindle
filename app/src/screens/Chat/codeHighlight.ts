import type { CodeHighlight } from "./codeHighlight.worker";

export const CODE_PREVIEW_BYTES = 256 * 1024;

export function highlightCode(text: string, language: string, apply: (spans: CodeHighlight[]) => void): (() => void) | undefined {
  if (!language || text.length > CODE_PREVIEW_BYTES || typeof Worker === "undefined") return;
  try {
    const worker = new Worker(new URL("./codeHighlight.worker.ts", import.meta.url), { type: "module" });
    const stop = () => {
      window.clearTimeout(deadline);
      worker.onmessage = null;
      worker.terminate();
    };
    const deadline = window.setTimeout(stop, 1500);
    worker.onmessage = ({ data }: MessageEvent<CodeHighlight[]>) => {
      stop();
      apply(data);
    };
    worker.onerror = stop;
    worker.postMessage({ text, language });
    return stop;
  } catch { /* Plain text is already visible. */ }
}
