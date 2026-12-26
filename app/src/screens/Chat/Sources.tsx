/* Where @brindle's answer came from. Internal links use the reader's access; a rule opens Team rules, and a
   learning has no page. HTTPS web sources open in the system browser. */

import { Fragment, type ReactElement } from "react";
import { openExternal } from "../../api/open";
import type { Route } from "../../routes";
import type { ChatSourceDTO } from "../../store/chat";
import { planCardRoute } from "../Library/libraryStages";

/* A message's id is `<conv>:<seq>`, a reply's `<conv>:<root>:<seq>`. */
function messageRoute(id: string): Route {
  const [conv, first, reply] = id.split(":");
  return reply ? { screen: "chat", conv, thread: Number(first), at: Number(reply) } : { screen: "chat", conv, at: Number(first) };
}

const linkStyle = "max-w-full text-left text-ink underline underline-offset-[3px]";

function httpsAddress(id: string): string | undefined {
  try {
    const url = new URL(id);
    if (url.protocol === "https:") return url.href;
  } catch {
    // An invalid address is shown as plain text.
  }
}

function WebSource({ source }: { source: ChatSourceDTO }) {
  const href = httpsAddress(source.id);
  return <>
    {href ? <a href={href} target="_blank" rel="noopener noreferrer" className={linkStyle}
      onClick={e => {
        e.preventDefault();
        void openExternal(href).catch(() => undefined);
      }}>{source.title}</a> : <span>{source.title}</span>}
    {source.detail && <span className="text-ink-3"> · {source.detail}</span>}
  </>;
}

export function SourcesLink({ sources, conv, navigate }: { sources?: ChatSourceDTO[]; conv?: string; navigate(route: Route): void }): ReactElement | null {
  const requests = sources?.filter(s => s.kind === "request") ?? [];
  const rows = sources?.filter(s => ["plan", "message", "web", "doc", "rule", "learning"].includes(s.kind)) ?? [];
  if (!requests.length && !rows.length) return null;

  function title(source: ChatSourceDTO) {
    const route = source.linked ? sourceRoute(source, conv) : undefined;
    return route ? (
      <button type="button" className={linkStyle} onClick={() => navigate(route)}>{source.title}</button>
    ) : <span>{source.title}</span>;
  }

  return (
    <div data-testid="sources" className="mt-0.5 text-xs leading-5 text-ink-3 [overflow-wrap:anywhere]">
      {requests.map(source => (
        <p key={source.id}>
          {title(source)}
          {source.linked && source.detail && <span> · {source.detail}</span>}
        </p>
      ))}
      {rows.length > 0 && <p>
        From {rows.map((s, i) => (
          <Fragment key={`${s.kind}:${s.id}`}>
            {i > 0 && (i === rows.length - 1 ? " and " : ", ")}
            {s.kind === "web" ? <WebSource source={s} /> : title(s)}
          </Fragment>
        ))}
      </p>}
    </div>
  );
}

function sourceRoute(source: ChatSourceDTO, conv?: string): Route | undefined {
  switch (source.kind) {
    case "request": return { screen: "chat-request", request: source.id };
    case "doc": return { screen: "shared-design", doc: source.id, title: source.title };
    case "plan": return planCardRoute(conv, source.id);
    case "message": return messageRoute(source.id);
    case "rule": return { screen: "knowledge", view: "rules" };
  }
}
