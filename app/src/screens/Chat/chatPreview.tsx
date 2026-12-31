import { Fragment, type ReactNode } from "react";
import { EmojiText } from "../../emoji/Emoji";
import { chatPlainText } from "../Knowledge/Markdown";

const fenced = (end: string) => new RegExp(String.raw`^[ \t]*(\x60{3,}|~{3,})[ \t]*[^\s\x60~]*[ \t]*\r?\n([\s\S]*?)(?:^[ \t]*\1[ \t]*\r?$${end})`, "gm");
const closedFence = fenced("");
// As in the message, a fence with no end holds the rest. A search snippet can begin mid-block, after a "…":
// its lone fence may be a block's end, so only a pair counts there.
const openFence = fenced(String.raw`|$(?![\s\S])`);

export function chatPreview(source: string) {
  const code: string[] = [];
  // Keep code identifiable while the plain-text projection removes its Markdown delimiters.
  let point = 0xF0000;
  while (source.includes(String.fromCodePoint(point))) point++;
  const marker = String.fromCodePoint(point);
  const held = new RegExp(`${marker}(\\d+)${marker}`, "g");   // a block between two stray backticks
  const protect = (text: string) => `${marker}${code.push(text.replace(held, (_, n) => code[Number(n)])) - 1}${marker}`;
  const protectedSource = source.replace(source.startsWith("…") ? closedFence : openFence, (_, _fence, body: string) => `\n${protect(body)}`);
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
