import { Fragment, type ReactNode } from "react";
import { EmojiText } from "../../emoji/Emoji";
import { chatPlainText, FENCE } from "../Knowledge/Markdown";

export function chatPreview(source: string) {
  const code: string[] = [];
  // Keep code identifiable while the plain-text projection removes its Markdown delimiters.
  let point = 0xF0000;
  while (source.includes(String.fromCodePoint(point))) point++;
  const marker = String.fromCodePoint(point);
  const protect = (text: string) => `${marker}${code.push(text) - 1}${marker}`;
  let fence: string | undefined;
  const protectedSource = source.split("\n").map((line) => {
    if (fence) {
      if (!line.trimStart().startsWith(fence)) return protect(line);
      fence = undefined;
      return "";
    }
    fence = FENCE.exec(line)?.[1];
    return fence ? "" : line;
  }).join("\n");
  const parts = chatPlainText(protectedSource, false, protect).split(marker)
    .map((part, index) => index % 2 ? { text: code[Number(part)], code: true } : { text: part, code: false });
  const text = parts.map((part) => part.text).join("");

  return {
    text,
    render(renderPlain?: (text: string) => ReactNode, shown = text, from = 0) {
      let offset = 0;
      // A shortened Inbox title is a prefix of the trimmed excerpt, with a final ellipsis.
      const clipped = !text.startsWith(shown, from);
      const end = from + shown.length - Number(clipped);
      return <>{parts.map((part, index) => {
        const start = offset;
        offset += part.text.length;
        if (offset <= from || start >= end) return null;
        const value = part.text.slice(Math.max(0, from - start), end - start);
        return <Fragment key={index}>{part.code ? renderPlain?.(value) ?? value : <EmojiText text={value} renderPlain={renderPlain} />}</Fragment>;
      })}{clipped && "…"}</>;
    },
  };
}
