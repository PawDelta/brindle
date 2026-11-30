import { invoke, isTauri } from "@tauri-apps/api/core";

export const libraryTimingEnabled = () => import.meta.env.VITE_BRINDLE_TIMING === "1";

const routes = [
  [/^\/v1\/analysis-docs$/, "library-list"],
  [/^\/v1\/analysis-docs\/scopes$/, "library-scopes"],
  [/^\/v1\/analysis-docs\/results$/, "library-results"],
  [/^\/v1\/analysis-docs\/[^/]+$/, "doc"],
  [/^\/v1\/plans\/[^/]+$/, "plan-record"],
  [/^\/v1\/plans\/[^/]+\/access$/, "plan-access"],
  [/^\/v1\/library\/designs\/[^/]+\/plan$/, "design-owner"],
  [/^\/v1\/shared-designs\/[^/]+$/, "shared-design"],
  [/^\/v1\/shared-designs\/[^/]+\/history$/, "design-history"],
  [/^\/v1\/shared-designs\/[^/]+\/revisions\/[^/]+\/changes$/, "design-revision"],
  [/^\/v1\/library\/designs\/[^/]+\/work-items$/, "design-work"],
  [/^\/v1\/library\/folders$/, "library-folders"],
  [/^\/v1\/library\/people$/, "library-people"],
  [/^\/v1\/library\/work-items$/, "library-work"],
] as const;

const postRoutes = [
  [/^\/v1\/plans\/[^/]+\/sync$/, "plan-sync"],
  [/^\/v1\/shared-designs\/[^/]+\/receipts$/, "design-receipts"],
] as const;

export function libraryReadLabel(url: string, method = "GET") {
  if (!libraryTimingEnabled() || (method !== "GET" && method !== "POST")) return;
  const path = new URL(url).pathname;
  return (method === "GET" ? routes : postRoutes).find(([pattern]) => pattern.test(path))?.[1];
}

type Label = typeof routes[number][1] | typeof postRoutes[number][1] | "plan-render" | "design-render";

export function libraryTiming(label: Label, started: number, elapsed: number, decode: number, status: number) {
  const startMs = performance.timeOrigin + started;
  if (isTauri()) {
    void invoke("app_library_timing", { label, startMs, elapsed, decode, status }).catch(() => {});
  } else {
    console.info(`brindle-library-timing app ${label} start=${startMs.toFixed(0)} ms=${elapsed.toFixed(2)} decode=${decode.toFixed(2)} status=${status}`);
  }
}
