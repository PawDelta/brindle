/* Where @brindle's answer came from. Plans and messages use the reader's access.
   HTTPS web sources open in the system browser. */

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
  const rows = sources?.filter((s) => s.kind === "plan" || s.kind === "message" || s.kind === "web");
  if (!rows?.length) return null;
  return (
    <p data-testid="sources" className="mt-0.5 text-xs leading-5 text-ink-3 [overflow-wrap:anywhere]">
      From {rows.map((s, i) => (
        <Fragment key={`${s.kind}:${s.id}`}>
          {i > 0 && (i === rows.length - 1 ? " and " : ", ")}
          {s.kind === "web" ? <WebSource source={s} /> : s.linked ? (
            <button type="button" className={linkStyle}
              onClick={() => navigate(s.kind === "plan" ? planCardRoute(conv, s.id) : messageRoute(s.id))}>{s.title}</button>
          ) : <span>{s.title}</span>}
        </Fragment>
      ))}
    </p>
  );
}
