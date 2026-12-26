import { useState } from "react";
import type { InboxRelatedDTO } from "../../api/schema";
import { FileIcon, TerminalIcon } from "../../components/icons";
import type { Route } from "../../routes";
import type { QueueContext } from "./InboxQueue";

export interface RelatedInfoProps {
  /** Targets include local plan reader IDs and Library plan document IDs. */
  results?: readonly InboxRelatedDTO[];
  onNavigate: QueueContext["onNavigate"];
}

/** An omitted result leaves the last search's documents in place. Plans and sessions need every refresh
    to confirm this person may still read them, so without one they go. */
export function useQuestionRelated(scope: string | null, results: RelatedInfoProps["results"]) {
  const seen = () => ({ scope, results, documents: results?.filter((r) => r.kind === "document") });
  const [last, setLast] = useState(seen);
  if (last.scope !== scope || (results && last.results !== results)) setLast(seen());
  return results ?? (last.scope === scope ? last.documents : undefined);
}

function destination({ target, title }: InboxRelatedDTO): Route | undefined {
  const repo = target.repo ?? undefined;
  switch (target.kind) {
    case "document":
      return { screen: "knowledge", view: "docs", doc: target.id, section: target.section ?? undefined, ...(repo && { repo }) };
    case "local_plan":
      return { screen: "shared-design", doc: String(target.id), title, repo, localPlan: true };
    case "shared_plan":
      return { screen: "shared-design", doc: String(target.id), title, repo };
    case "session":
      return repo ? { screen: "session", repo, root: String(target.id) } : undefined;
  }
}

/** Local search results in an open question or comment, with navigation owned by the screen. */
export function RelatedInfo({ results, onNavigate }: RelatedInfoProps) {
  if (!results?.length || !onNavigate) return null;
  const rows = results.flatMap((result) => {
    const route = destination(result);
    return route ? [{ result, route }] : [];
  });
  if (!rows.length) return null;
  return <section className="iq-related" aria-label="Related">
    <h3>Related</h3>
    <ul>
      {rows.map(({ result, route }) => (
        <li key={JSON.stringify([result.target.kind, result.target.id])} className="iq-related-row">
          <button type="button" className="iq-related-link" onClick={() => onNavigate(route)}>
            {result.target.kind === "session" ? <TerminalIcon size={14} /> : <FileIcon size={14} />}
            <span>{result.title}</span>
          </button>
          <p title={result.snippet}>{result.snippet}</p>
        </li>
      ))}
    </ul>
  </section>;
}
