import { useState, type ComponentProps } from "react";
import { openExternal } from "../../api/open";
import { quiet } from "../../components/ui";
import { Prose } from "../Session/Native/Prose";

function openChatLink(href: string) {
  void openExternal(href, href.startsWith("mailto:") ? { allowMailto: true } : undefined).catch(() => {});
}

const PREVIEW_LINES = 20;

export function ChatProse({ text, renderText }: Pick<ComponentProps<typeof Prose>, "text" | "renderText">) {
  const [expandedText, setExpandedText] = useState<string>();
  const expanded = expandedText === text;
  const lines = text.trimEnd().split(/\r\n?|\n/);
  const long = lines.length > PREVIEW_LINES;
  const shown = long && !expanded ? lines.slice(0, PREVIEW_LINES).join("\n") : text;
  return <>
    <Prose text={shown} renderText={renderText} compact openChatLink={openChatLink} />
    {long && <button type="button" aria-expanded={expanded} className={`${quiet} mt-1 px-1 text-xs`}
      onClick={() => setExpandedText(expanded ? undefined : text)}>{expanded ? "Show less" : "Show more"}</button>}
  </>;
}
