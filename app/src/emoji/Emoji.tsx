import { Fragment, memo, useEffect, useState, type ReactNode } from "react";
import { emojiArt, isListedEmoji, loadEmojiArt } from "./art";
import "./emoji.css";

interface EmojiProps {
  emoji: string;
  /** A number is in pixels. Inline emoji inherit the surrounding font size. */
  size?: number | string;
  /** Drawn over a text field: takes exactly the room the system's emoji takes there. */
  typed?: boolean;
}

export const Emoji = memo(function Emoji({ emoji, size = "1em", typed }: EmojiProps) {
  const [, refresh] = useState(false);
  const art = emojiArt(emoji);
  const listed = isListedEmoji(emoji);
  useEffect(() => {
    if (art || listed === false) return;
    let active = true;
    void loadEmojiArt(emoji).then(() => {
      if (active) refresh((value) => !value);
    }, () => {});
    return () => { active = false; };
  }, [emoji, art, listed]);

  if (typed) {
    return (
      <span className="brindle-emoji-typed">
        {/* Hidden, not see-through: when our art arrives, the Mac's web view goes on painting the emoji it replaces. */}
        <span style={{ visibility: art ? "hidden" : undefined }}>{emoji}</span>{art && <img alt="" src={`data:image/svg+xml,${encodeURIComponent(art)}`} />}
      </span>
    );
  }
  if (listed === false) return <span style={{ fontSize: size }}>{emoji}</span>;
  return (
    <span className="brindle-emoji" role="img" aria-label={emoji} style={{ width: size, height: size }}>
      <span className="brindle-emoji-copy" aria-hidden="true" style={{ fontSize: size, opacity: art ? 0 : undefined }}>{emoji}</span>
      {art && <img alt="" draggable={false} src={`data:image/svg+xml,${encodeURIComponent(art)}`} />}
    </span>
  );
});

const segmenter = new Intl.Segmenter(undefined, { granularity: "grapheme" });
const candidate = /[\p{Extended_Pictographic}\p{Regional_Indicator}\p{Emoji_Modifier}\u20e3\u{1f9b0}-\u{1f9b3}]/u;

const candidates = new RegExp(candidate, "gu");

/** Emoji in `text`; one made of several (a family, a flag) counts each part. */
export const countEmoji = (text: string): number => text.match(candidates)?.length ?? 0;

export function isShortEmojiMessage(text: string): boolean {
  if (!candidate.test(text)) return false;
  let count = 0;
  for (const { segment } of segmenter.segment(text)) {
    if (!segment.trim()) continue;
    if (!candidate.test(segment) || ++count > 3) return false;
  }
  return count > 0;
}

export function EmojiText({ text, size, typed, renderPlain = (plain) => plain }: {
  text: string;
  size?: number | string;
  typed?: boolean;
  renderPlain?: (text: string) => ReactNode;
}) {
  if (!candidate.test(text)) return renderPlain(text);
  const parts = [];
  let start = 0;
  for (const { segment, index } of segmenter.segment(text)) {
    if (!candidate.test(segment)) continue;
    if (index > start) parts.push(<Fragment key={start}>{renderPlain(text.slice(start, index))}</Fragment>);
    parts.push(<Emoji key={index} emoji={segment} size={size} typed={typed} />);
    start = index + segment.length;
  }
  if (start < text.length) parts.push(<Fragment key={start}>{renderPlain(text.slice(start))}</Fragment>);
  return <>{parts}</>;
}
