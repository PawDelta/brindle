/* A doc as its agent wrote it, rendered safely: Markdown becomes React
   elements and nothing else. Raw HTML in the text stays text (React escapes
   it; there is no dangerouslySetInnerHTML here), so no script, style or
   iframe ever runs. An image is never fetched: it shows as its alt text. A
   link shows its text with the address beside it, never as something to
   click into the app's own window. Headings, paragraphs, lists, quotes,
   fenced code, tables and rules are understood; anything else is a paragraph. */

import { useLayoutEffect, useRef, type ReactNode } from "react";
import { mono } from "../../components/ui";

/* `code`, ![alt](src), [text](href), **strong**, *em* or _em_, in that order of precedence. */
export const INLINE = /(`+)([\s\S]*?[^`])\1(?!`)|!\[([^\]]*)\]\(([^)\s]*)[^)]*\)|\[([^\]]+)\]\(([^)\s]*)[^)]*\)|\*\*([\s\S]+?)\*\*|__([\s\S]+?)__|\*([^*\s][^*]*?)\*|\b_([^_\s][^_]*?)_\b/g;

/* In chat ***both*** is bold around italic, `__init__.py` is a file's name, and a label may hold paired brackets, or any after a \\. */
const CHAT_INLINE = new RegExp(INLINE.source.replace("__([\\s\\S]+?)__", String.raw`(?<!\w)(?!__\w+__\.\w)__([\s\S]+?)__`).replace(
  String.raw`\[([^\]]+)\]\(([^)\s]*)[^)]*\)`,
  String.raw`\[((?:\\[[\]\\]|[^[\]\\\n]|\\(?![[\]\\])|\[[^[\]\n]*\])+)\]\(((?:[^\s()]|\([^\s()]*\))+)\)`,
)
  .replace(String.raw`\*\*([\s\S]+?)\*\*`, String.raw`\*\*([\s\S]+?)\*\*(?!\*)`)
  + String.raw`|<u>(?<underline>[\s\S]+?)</u>|(?<html><\/?[a-z][\w-]*(?:[ \t][^<>\n]*?)?[ \t]*\/?>)|(?<bare>(?<![\w@])(?:[a-z][a-z0-9+.-]*:\/\/|mailto:|www\.)[^\s<>"\x60]+)`, "gi");

/* A link's label as it reads: a \ comes before a bracket with no pair, and before another \. */
export const linkLabel = (raw: string) => raw.replace(/\\([[\]\\])/g, "$1");

function chatHref(address: string): string | undefined {
  if (!/^(?:https?:\/\/|www\.|mailto:)/i.test(address) || /[\s<>"\\\x00-\x1f\x7f]/.test(address)) return;
  try {
    const url = new URL(/^www\./i.test(address) ? `https://${address}` : address);
    if (url.protocol !== "mailto:" || url.pathname) {
      // Only the characters the desktop's open_url takes (src-tauri/src/lib.rs): URL leaves a few others, {} among them.
      return url.href.replace(/[^\w\-.~:/?#[\]@!$&'()*+,;=%]/g, encodeURIComponent);
    }
  } catch { /* An invalid address stays text. */ }
}

function bareAddress(text: string): string {
  let address = text.replace(/[.,!?;:]+$/, "");
  const unpaired = (open: string, close: string) =>
    address.endsWith(close) && address.split(close).length > address.split(open).length;
  while (unpaired("(", ")") || unpaired("[", "]")) {
    address = address.slice(0, -1).replace(/[.,!?;:]+$/, "");
  }
  return address;
}

/* `forMentions` (chatMentionText): addresses are left out, and each formatted part stands apart from its neighbours,
   as it does on screen: **@**here names nobody. */
export function chatPlainText(text: string, forMentions = false, codeText = (text: string) => text): string {
  const edge = forMentions ? " " : "";
  let plain = "";
  let last = 0;
  for (const m of text.matchAll(CHAT_INLINE)) {
    plain += text.slice(last, m.index);
    const inner = m[3] ?? (m[5] === undefined ? undefined : linkLabel(m[5])) ?? m[7] ?? m[8] ?? m[9] ?? m[10] ?? m.groups?.underline;
    if (m[6] !== undefined && !chatHref(m[6])) {
      plain += forMentions ? "[" + m[5] + "] " : m[0];
    } else {
      plain += edge + (forMentions && m.groups?.bare ? "" : m[2] !== undefined ? codeText(m[2]) :
        inner === undefined ? m[0] : chatPlainText(inner, forMentions, codeText)) + edge;
    }
    last = m.index + m[0].length;
  }
  // Excerpts may cut off the start of a label or the end of its address.
  return (plain + text.slice(last)).replace(/<\/?u>/gi, edge)
    .replace(/^…([^\[\]\n]*)\]\((?:[^\s()]|\([^\s()]*\))+\)/, "…$1")
    .replace(/\[([^\]\n]+)\]\([^\s)]*…$/, "$1…");
}

/* The words of a chat message to look for @names in: those shown as text, so none of its code or addresses. */
export function chatMentionText(text: string): string {
  const blocks = [""];   // a span never runs from one block into the next
  let fence: string | undefined;
  for (const line of text.split(/\r\n?|\n/)) {
    if (fence) {
      if (line.trim().startsWith(fence)) fence = undefined;
      continue;
    }
    fence = FENCE.exec(line)?.[1];
    if (fence || !line.trim()) blocks.push("");
    else if ([HEADING, BULLET, NUMBERED].some((mark) => mark.test(line)) || line.trimStart().startsWith(">")) blocks.push(line, "");
    else blocks[blocks.length - 1] += `${line}\n`;
  }
  return blocks.map((block) => chatPlainText(block, true, () => "")).join("\n");
}

// A live reply can end inside an inline span, even before its first content arrives.
const OPEN_INLINE = /(?<![\\`])`+(?!`)(?<code>[\s\S]*)$|(?<![\\*])\*\*(?!\*)(?<strong>[\s\S]*)$|(?<!\\)\b_(?![_\s])(?<em>[^_]*)$/;
const PARTIAL_INLINE = new RegExp(`${INLINE.source}|${OPEN_INLINE.source}`, "g");

/* `codeClass`: how `code` looks, for a view with its own (the drawn session view's 13px code beside 15px prose). */
export function inline(text: string, key = "i", codeClass = `${mono} rounded bg-surface-2 px-1`, partial = false,
  renderText: (text: string, key: string) => ReactNode = (text) => text, openChatLink?: (href: string) => void, inLink = false): ReactNode[] {
  const out: ReactNode[] = [];
  let last = 0;
  let n = 0;
  for (const m of text.matchAll(openChatLink ? CHAT_INLINE : partial ? PARTIAL_INLINE : INLINE)) {
    if (m.index > last) out.push(renderText(text.slice(last, m.index), `${key}.text${n}`));
    const k = `${key}.${n++}`;
    const code = m[2] ?? m.groups?.code;
    const strong = m[7] ?? m[8] ?? m.groups?.strong;
    const nested = (value: string, streaming = false, linked = inLink) => inline(value, k, codeClass, streaming, renderText, openChatLink, linked);
    const bare = m.groups?.bare;
    const address = bare ? bareAddress(bare) : m[6];
    const href = openChatLink && !inLink && address && (!bare || !/^mailto:/i.test(bare)) ? chatHref(address) : undefined;
    const link = (href: string, children: ReactNode) => (
      <a key={k} className="underline decoration-line-strong" href={href} title={href}
        onClick={(event) => {
          event.preventDefault();
          openChatLink?.(href);
        }}>{children}</a>
    );
    if (code !== undefined) {
      if (code) {
        out.push(<code key={k} className={codeClass}>{code}</code>);
      }
    } else if (m[4] !== undefined) {
      out.push(
        <span key={k} className="text-ink-3" title={m[4]}>
          [image{m[3] ? `: ${m[3]}` : ""}]
        </span>,
      );
    } else if (bare) {
      out.push(href ? link(href, address) : address, bare.slice(address?.length));
    } else if (m.groups?.html) {
      out.push(m[0]);
    } else if (m.groups?.underline !== undefined) {
      out.push(<u key={k}>{nested(m.groups.underline)}</u>);
    } else if (href) {
      out.push(link(href, nested(linkLabel(m[5]), false, true)));
    } else if (m[6] !== undefined && openChatLink) {
      out.push(renderText("[" + m[5], k), m[0].slice(m[5].length + 1));
    } else if (m[6] !== undefined) {
      out.push(
        <span key={k} className="underline decoration-line-strong" title={m[6]}>
          {nested(m[5])}
        </span>,
      );
    } else if (strong !== undefined) {
      out.push(<strong key={k}>{nested(strong, m.groups?.strong !== undefined)}</strong>);
    } else {
      out.push(<em key={k}>{nested(m[9] ?? m[10] ?? m.groups?.em, m.groups?.em !== undefined)}</em>);
    }
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(renderText(text.slice(last), `${key}.text${n}`));
  return out;
}

const cells = (row: string) =>
  row
    .trim()
    .replace(/^\||\|$/g, "")
    .split("|")
    .map((c) => c.trim());

/* The block grammar, shared with the design doc's own renderer (Session/Visuals/DocText.tsx). */
export const HEADING = /^(#{1,6})\s+(.*?)\s*#*\s*$/;
export const FENCE = /^\s*(```|~~~)/;
export const BULLET = /^\s*[-*+]\s+(.*)$/;
export const NUMBERED = /^\s*\d+[.)]\s+(.*)$/;
export const RULE = /^\s*([-*_])(\s*\1){2,}\s*$/;
export const TABLE_SEP =/^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/;

const headingClass = ["text-lg font-semibold text-ink", "text-base font-semibold text-ink", "text-sm font-semibold text-ink"];

export function Markdown({ text, section }: { text: string; section?: string }) {
  const target = useRef<HTMLHeadingElement>(null);
  useLayoutEffect(() => {
    if (section) target.current?.scrollIntoView?.({ block: "start" });
  }, [section, text]);
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
  const blocks: ReactNode[] = [];
  const path: { level: number; title: string }[] = [];
  let found = false;
  let i = 0;
  const key = () => `b${blocks.length}`;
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
        <pre key={key()} className={`${mono} overflow-x-auto rounded-md border border-line bg-surface-2 px-s2 py-s1 text-ink-2`}>
          {body.join("\n")}
        </pre>,
      );
      continue;
    }
    const heading = HEADING.exec(line);
    if (heading) {
      const level = heading[1].length;
      const Tag = `h${Math.min(level + 2, 6)}` as "h3";
      let match = false;
      if (section && !found) {
        while (path.length && path[path.length - 1].level >= level) path.pop();
        path.push({ level, title: line.slice(level).trim() });
        match = path.map(({ title }) => title).join(" > ") === section;
        found = match;
      }
      blocks.push(
        <Tag key={key()} ref={match ? target : undefined} className={headingClass[Math.min(level, 3) - 1]}>
          {inline(heading[2], key())}
        </Tag>,
      );
      i++;
      continue;
    }
    if (RULE.test(line)) {
      blocks.push(<hr key={key()} className="border-line" />);
      i++;
      continue;
    }
    if (line.includes("|") && i + 1 < lines.length && TABLE_SEP.test(lines[i + 1])) {
      const head = cells(line);
      const rows: string[][] = [];
      for (i += 2; i < lines.length && lines[i].includes("|") && lines[i].trim(); i++) rows.push(cells(lines[i]));
      const k = key();
      blocks.push(
        <div key={k} className="overflow-x-auto">
          <table className="w-full border-collapse text-sm">
            <thead>
              <tr>
                {head.map((c, j) => (
                  <th key={j} className="border-b border-line-strong px-s1 py-1 text-left font-medium text-ink-3">
                    {inline(c, `${k}.h${j}`)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((r, ri) => (
                <tr key={ri}>
                  {r.map((c, j) => (
                    <td key={j} className="border-b border-line px-s1 py-1">
                      {inline(c, `${k}.${ri}.${j}`)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>,
      );
      continue;
    }
    const list = BULLET.test(line) ? BULLET : NUMBERED.test(line) ? NUMBERED : null;
    if (list) {
      const items: string[] = [];
      for (; i < lines.length && list.test(lines[i]); i++) items.push(list.exec(lines[i])![1]);
      const k = key();
      const kids = items.map((it, j) => <li key={j}>{inline(it, `${k}.${j}`)}</li>);
      blocks.push(
        list === BULLET ? (
          <ul key={k} className="flex list-disc flex-col gap-0.5 pl-s3">
            {kids}
          </ul>
        ) : (
          <ol key={k} className="flex list-decimal flex-col gap-0.5 pl-s3">
            {kids}
          </ol>
        ),
      );
      continue;
    }
    if (line.trimStart().startsWith(">")) {
      const quoted: string[] = [];
      for (; i < lines.length && lines[i].trimStart().startsWith(">"); i++) quoted.push(lines[i].trimStart().replace(/^>\s?/, ""));
      blocks.push(
        <blockquote key={key()} className="border-l-2 border-line-strong pl-s1 text-ink-2">
          {inline(quoted.join(" "), key())}
        </blockquote>,
      );
      continue;
    }
    const para: string[] = [];
    for (; i < lines.length && lines[i].trim() && !FENCE.test(lines[i]) && !HEADING.test(lines[i]) && !BULLET.test(lines[i]) && !NUMBERED.test(lines[i]) && !lines[i].trimStart().startsWith(">"); i++) para.push(lines[i].trim());
    if (para.length === 0) para.push(lines[i++].trim());
    blocks.push(<p key={key()}>{inline(para.join(" "), key())}</p>);
  }
  return <div className="flex flex-col gap-s1 text-sm leading-relaxed text-ink-2">{blocks}</div>;
}
