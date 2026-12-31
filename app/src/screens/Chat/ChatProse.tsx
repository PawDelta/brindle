import type { ComponentProps } from "react";
import { openExternal } from "../../api/open";
import { Prose } from "../Session/Native/Prose";

function openChatLink(href: string) {
  void openExternal(href, href.startsWith("mailto:") ? { allowMailto: true } : undefined).catch(() => {});
}

export function ChatProse(props: Pick<ComponentProps<typeof Prose>, "text" | "renderText">) {
  return <Prose {...props} compact openChatLink={openChatLink} />;
}
