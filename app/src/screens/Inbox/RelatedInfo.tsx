import type { InboxRelatedDTO } from "../../api/schema";
import type { Route } from "../../routes";
import type { QueueContext } from "./InboxQueue";
import { ItemActionLink } from "./ItemLinks";

export interface RelatedInfoProps {
  /** Targets include local plan reader IDs and Library plan document IDs. */
  results?: readonly InboxRelatedDTO[];
  onNavigate: QueueContext["onNavigate"];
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
          <ItemActionLink label={result.title} onOpen={() => onNavigate(route)} />
          <p title={result.snippet}>{result.snippet}</p>
        </li>
      ))}
    </ul>
  </section>;
}
