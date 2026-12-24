/* Where @brindle's answer came from. A linked plan opens on the Library board; a linked message
   opens in its conversation. A source the reader can't open is only named. */

import { Fragment, type ReactElement } from "react";
import type { Route } from "../../routes";
import type { ChatSourceDTO } from "../../store/chat";
import { planCardRoute } from "../Library/libraryStages";

/* A message's id is `<conv>:<seq>`, a reply's `<conv>:<root>:<seq>`. */
function messageRoute(id: string): Route {
  const [conv, first, reply] = id.split(":");
  return reply ? { screen: "chat", conv, thread: Number(first), at: Number(reply) } : { screen: "chat", conv, at: Number(first) };
}

export function SourcesLink({ sources, conv, navigate }: { sources?: ChatSourceDTO[]; conv?: string; navigate(route: Route): void }): ReactElement | null {
  const rows = sources?.filter((s) => s.kind === "plan" || s.kind === "message");
  if (!rows?.length) return null;
  return (
    <p data-testid="sources" className="mt-0.5 text-xs leading-5 text-ink-3 [overflow-wrap:anywhere]">
      From {rows.map((s, i) => (
        <Fragment key={`${s.kind}:${s.id}`}>
          {i > 0 && (i === rows.length - 1 ? " and " : ", ")}
          {s.linked ? (
            <button type="button" className="max-w-full text-left text-ink underline underline-offset-[3px]"
              onClick={() => navigate(s.kind === "plan" ? planCardRoute(conv, s.id) : messageRoute(s.id))}>{s.title}</button>
          ) : <span>{s.title}</span>}
        </Fragment>
      ))}
    </p>
  );
}
