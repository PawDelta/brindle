import { Fragment, type ReactNode } from "react";
import { EmojiText } from "../../emoji/Emoji";
import { FENCE, chatPlainText, fenceEnd } from "../Knowledge/Markdown";

export function chatPreview(source: string) {
  const code: string[] = [];
  // Keep code identifiable while the plain-text projection removes its Markdown delimiters.
  let point = 0xF0000;
  while (source.includes(String.fromCodePoint(point))) point++;
  const marker = String.fromCodePoint(point);
  const held = new RegExp(`${marker}(\\d+)${marker}`, "g");   // a block between two stray backticks
  const protect = (text: string) => `${marker}${code.push(text.replace(held, (_, n) => code[Number(n)])) - 1}${marker}`;
  const lines = source.split(/(?<=\n|\r(?!\n))/);
  // A search snippet can begin inside a block, after a "…". A first fence that names no language may then be
  // that block's end or another's start, so the snippet stays as it was written.
  const first = source.startsWith("…") ? lines.find((line) => FENCE.test(line)) : undefined;
  const unsure = first !== undefined && /^\s*(`+|~+)\s*$/.test(first);
  let protectedSource = unsure ? protect(source) : "";
  for (let i = 0; !unsure && i < lines.length; i++) {
    const end = fenceEnd(lines, i);
    if (end === undefined) {
      protectedSource += lines[i];
      continue;
    }
    protectedSource += `\n${protect(lines.slice(i + 1, end).join(""))}${/[\r\n]$/.test(lines[end] ?? "") ? "\n" : ""}`;
    i = end;
  }
  const parts = chatPlainText(protectedSource, protect).split(marker)
    .map((part, index) => index % 2 ? { text: code[Number(part)], code: true } : { text: part, code: false });
  const text = parts.map((part) => part.text).join("");

  return {
    text,
    render(renderPlain?: (text: string, code?: boolean) => ReactNode, shown = text, from = 0) {
      let offset = 0;
      // A shortened Inbox title is a prefix of the trimmed excerpt, with a final ellipsis.
      const clipped = !text.startsWith(shown, from);
      const end = from + shown.length - Number(clipped);
      return <>{parts.map((part, index) => {
        const start = offset;
        offset += part.text.length;
        if (offset <= from || start >= end) return null;
        const value = part.text.slice(Math.max(0, from - start), end - start);
        return <Fragment key={index}>{part.code ? renderPlain?.(value, true) ?? value : <EmojiText text={value} renderPlain={renderPlain} />}</Fragment>;
      })}{clipped && "…"}</>;
    },
  };
}
