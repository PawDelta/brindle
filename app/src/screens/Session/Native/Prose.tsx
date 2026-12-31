/* What an agent or a person said, as Markdown at the drawn view's reading size
   (15/24, paragraphs 12px apart). The grammar is the Library's (Knowledge/Markdown):
   React elements only. Chat opts into underline and links opened outside the app. */

import { Fragment, type ReactNode } from "react";
import { BULLET, FENCE, HEADING, NUMBERED, RULE, inline } from "../../Knowledge/Markdown";

/* Inline code sits with 15px prose at 13px, on a 4px radius. */
export const code = "rounded-[4px] bg-[color-mix(in_srgb,var(--surface-2)_80%,transparent)] px-1 py-px font-mono text-[13px] text-ink";

export function Prose({ text, tail, renderText, renderCode, compact = false, openChatLink }: {
  text: string;
  tail?: ReactNode;
  renderText?(text: string, key: string): ReactNode;
  renderCode?(text: string, language: string, key: string): ReactNode;
  compact?: boolean;
  openChatLink?(href: string): void;
}) {
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
  let end = lines.length;
  while (end > 0 && !lines[end - 1].trim()) end--;
  const blocks: ReactNode[] = [];
  let i = 0;
  const key = () => `b${blocks.length}`;
  const span = (text: string, key: string, atEnd: boolean) => inline(text, key, code, !!tail && atEnd,
    openChatLink ? (plain, k) => plain.split("\n").map((line, i) => (
      <Fragment key={`${k}.${i}`}>{i > 0 && <br />}{renderText ? renderText(line, `${k}.${i}`) : line}</Fragment>
    )) : renderText, openChatLink);
  const separator = openChatLink ? "\n" : " ";
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i++;
      continue;
    }
    const fence = FENCE.exec(line);
    if (fence) {
      const body: string[] = [];
      for (i++; i < lines.length && !lines[i].trim().startsWith(fence[1]); i++) body.push(lines[i]);
      i++;
      blocks.push(
        renderCode?.(body.join("\n"), line.slice(fence[0].length).trim().split(/\s+/)[0], key()) ??
        <pre key={key()} className="overflow-x-auto rounded-ctl bg-field px-3 py-2 font-mono text-[12.5px] leading-[20px] text-ink">
          {body.join("\n")}
        </pre>,
      );
      continue;
    }
    const heading = HEADING.exec(line);
    if (heading) {
      i++;
      blocks.push(<p key={key()} className="font-semibold">{span(heading[2], key(), i === end)}</p>);
      continue;
    }
    if (RULE.test(line)) {
      blocks.push(<hr key={key()} className="border-line" />);
      i++;
      continue;
    }
    const list = BULLET.test(line) ? BULLET : NUMBERED.test(line) ? NUMBERED : null;
    if (list) {
      const items: string[] = [];
      for (; i < lines.length && list.test(lines[i]); i++) items.push(list.exec(lines[i])![1]);
      const k = key();
      const kids = items.map((it, j) => <li key={j}>{span(it, `${k}.${j}`, i === end && j === items.length - 1)}</li>);
      blocks.push(
        list === BULLET ? (
          <ul key={k} className="ml-5 list-disc space-y-1 marker:text-ink-3">{kids}</ul>
        ) : (
          <ol key={k} className="ml-5 list-decimal space-y-1 marker:text-ink-3">{kids}</ol>
        ),
      );
      continue;
    }
    if (line.trimStart().startsWith(">")) {
      const quoted: string[] = [];
      for (; i < lines.length && lines[i].trimStart().startsWith(">"); i++) quoted.push(lines[i].trimStart().replace(/^>\s?/, ""));
      blocks.push(<blockquote key={key()} className="border-l-2 border-line-strong pl-3 text-ink-2">{span(quoted.join(separator), key(), i === end)}</blockquote>);
      continue;
    }
    const para: string[] = [];
    for (; i < lines.length && lines[i].trim() && !FENCE.test(lines[i]) && !HEADING.test(lines[i]) && !BULLET.test(lines[i]) && !NUMBERED.test(lines[i]) && !lines[i].trimStart().startsWith(">"); i++) para.push(lines[i].trim());
    if (para.length === 0) para.push(lines[i++].trim());
    // The caret of a reply still arriving sits at the end of its last paragraph.
    const last = i === end;
    blocks.push(<p key={key()}>{span(para.join(separator), key(), last)}{last && tail}</p>);
    if (last) tail = undefined;
  }
  if (tail) blocks.push(<p key="tail">{tail}</p>);
  return <div className={`flex flex-col text-ink ${compact ? "gap-1.5 text-sm leading-[21px] [overflow-wrap:anywhere]" : "gap-3 text-[15px] leading-[24px]"}`}>{blocks}</div>;
}

/* The parts of a chat message shown as text, one a line: where its @names are. Read from the drawing itself, so
   that nobody is notified by code, an address or a name the message doesn't show as one. */
export function chatMentionText(text: string): string {
  const shown: string[] = [];
  Prose({ text, compact: true, openChatLink: () => {}, renderText: (part) => { shown.push(part); return part; } });
  return shown.join("\n");
}
