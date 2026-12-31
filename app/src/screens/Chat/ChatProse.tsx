import { useState, type ReactNode } from "react";
import { openExternal } from "../../api/open";
import { quiet } from "../../components/ui";
import { EmojiText, isShortEmojiMessage } from "../../emoji/Emoji";
import { FENCE, closesFence } from "../Knowledge/Markdown";
import { Prose } from "../Session/Native/Prose";
import { CodeCard } from "./CodeCard";

function openChatLink(href: string) {
  void openExternal(href, href.startsWith("mailto:") ? { allowMailto: true } : undefined).catch(() => {});
}

const PREVIEW_LINES = 20;

export function ChatProse({ text, renderText }: {
  text: string;
  renderText?(text: string, key: string, emojiSize?: number): ReactNode;
}) {
  const [expandedText, setExpandedText] = useState<string>();
  const expanded = expandedText === text;
  const lines = text.trimEnd().split(/\r\n?|\n/);
  let end = PREVIEW_LINES;
  let fence: string | undefined;
  for (let i = 0; i < Math.min(end, lines.length); i++) {
    if (fence) {
      if (closesFence(lines[i], fence)) fence = undefined;
    } else {
      fence = FENCE.exec(lines[i])?.[1];
    }
    if (fence && i + 1 === end) end++;
  }
  const long = lines.length > end;
  const shown = long && !expanded ? lines.slice(0, end).join("\n") : text;
  const emojiSize = isShortEmojiMessage(text) ? 32 : undefined;
  return <>
    <Prose text={shown} renderText={(plain, key) => renderText ? renderText(plain, key, emojiSize) : <EmojiText text={plain} size={emojiSize} />}
      renderCode={(body, language, key) => <CodeCard key={key} text={body} language={language} />}
      compact openChatLink={openChatLink} />
    {long && <button type="button" aria-expanded={expanded} className={`${quiet} mt-1 px-1 text-xs`}
      onClick={() => setExpandedText(expanded ? undefined : text)}>{expanded ? "Show less" : "Show more"}</button>}
  </>;
}
