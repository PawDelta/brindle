import { productName } from "./agents";

const MARK: Record<string, string> = { claude: "bg-surface-2 text-ink", codex: "bg-ink text-surface", opencode: "bg-surface-2 text-ink-2", antigravity: "bg-line text-ink", native: "bg-here text-ink" };

/* A provider's small letter mark. */
export function Mark({ provider }: { provider: string }) {
  if (!provider) return null;
  return (
    <span className={`inline-flex size-4 shrink-0 items-center justify-center rounded-sm text-[10px] font-bold ${MARK[provider] ?? "bg-surface-2 text-ink-2"}`} aria-hidden>
      {productName(provider)[0]}
    </span>
  );
}
