/* Where @brindle's answer came from: a "Sources" link under the message that opens a sheet grouped by
   kind. A linked plan opens the Library board with that plan lit; a linked message opens in its
   conversation; a document opens in the Library, a request on its page, and a rule opens Team rules. A
   learning has no page, so it is only shown. A source the reader can't open is named, "Not shared with
   you", with no link. A kind this app doesn't know is left out. */

import { useState, type ReactElement } from "react";
import { Sheet } from "../../components/Sheet";
import { quiet } from "../../components/ui";
import type { Route } from "../../routes";
import type { ChatSourceDTO } from "../../store/chat";
import { planCardRoute } from "../Library/libraryStages";

const KINDS = [["plan", "Plan", "Plans"], ["message", "Message", "Messages"], ["doc", "Document", "Documents"],
  ["rule", "Team rule", "Team rules"], ["learning", "Learning", "Learnings"], ["request", "Request", "Requests"]] as const;

/* A message's id is `<conv>:<seq>`, a reply's `<conv>:<root>:<seq>`. */
function messageRoute(id: string): Route {
  const [conv, first, reply] = id.split(":");
  return reply ? { screen: "chat", conv, thread: Number(first), at: Number(reply) } : { screen: "chat", conv, at: Number(first) };
}

/* Where a source opens; null for a learning, which has no page. */
function sourceRoute({ kind, id }: ChatSourceDTO, conv?: string): Route | null {
  switch (kind) {
    case "plan": return planCardRoute(conv, id);
    case "message": return messageRoute(id);
    case "doc": return { screen: "knowledge", view: "docs", doc: id };
    case "rule": return { screen: "knowledge", view: "rules" };
    case "request": return { screen: "chat-request", request: id };
    default: return null;
  }
}

export function SourcesLink({ sources, conv, navigate }: { sources?: ChatSourceDTO[]; conv?: string; navigate(route: Route): void }): ReactElement | null {
  const [open, setOpen] = useState(false);
  const groups = KINDS.map(([kind, one, many]) => {
    const rows = (sources ?? []).filter((s) => s.kind === kind);
    return { kind, rows, heading: rows.length > 1 ? many : one };
  }).filter((g) => g.rows.length > 0);
  if (!groups.length) return null;
  const go = (route: Route) => {
    setOpen(false);
    navigate(route);
  };
  return (
    <>
      <button type="button" className={`${quiet} -ml-1.5 px-1.5 py-0.5 text-xs`} data-testid="sources-link" aria-haspopup="dialog" aria-expanded={open}
        onClick={() => setOpen(true)}>↳ Sources</button>
      {open && (
        <Sheet label="Sources" title="Sources" onClose={() => setOpen(false)} fixed testId="sources">
          {groups.map((group) => (
            <section key={group.kind} className="grid gap-1.5" data-source-kind={group.kind} aria-label={group.heading}>
              <h3 className="text-[11px] font-medium uppercase tracking-[0.07em] text-ink-3">{group.heading}</h3>
              <ul className="grid gap-2">
                {group.rows.map((s) => {
                  const route = s.linked ? sourceRoute(s, conv) : null;
                  return (
                    <li key={s.id} className="grid gap-0.5" data-testid="source" data-linked={s.linked}>
                      {route ? (
                        <button type="button" className="justify-self-start text-left text-[13.5px] text-ink underline underline-offset-[3px]"
                          onClick={() => go(route)}>{s.title} ↗</button>
                      ) : <span className="text-[13.5px] text-ink">{s.title}</span>}
                      <span className="text-[12px] text-ink-3">{s.linked ? s.detail : "Not shared with you"}</span>
                    </li>
                  );
                })}
              </ul>
            </section>
          ))}
        </Sheet>
      )}
    </>
  );
}
