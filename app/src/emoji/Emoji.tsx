import { memo, useEffect, useState } from "react";
import { emojiArt, isListedEmoji, loadEmojiArt } from "./art";
import "./emoji.css";

interface EmojiProps {
  emoji: string;
  /** A number is in pixels. Inline emoji inherit the surrounding font size. */
  size?: number | string;
}

export const Emoji = memo(function Emoji({ emoji, size = "1em" }: EmojiProps) {
  const [, refresh] = useState(false);
  const [failedEmoji, setFailedEmoji] = useState<string>();
  const art = emojiArt(emoji);
  const listed = isListedEmoji(emoji);
  useEffect(() => {
    if (art || listed === false) return;
    let active = true;
    void loadEmojiArt(emoji).then(() => {
      if (active) refresh((value) => !value);
    }, () => {
      if (active) setFailedEmoji(emoji);
    });
    return () => { active = false; };
  }, [emoji, art, listed]);

  if (listed === false || (!art && failedEmoji === emoji)) return <span style={{ fontSize: size }}>{emoji}</span>;
  return (
    <span className="brindle-emoji" role="img" aria-label={emoji} style={{ width: size, height: size }}>
      <span className="brindle-emoji-copy" aria-hidden="true">{emoji}</span>
      {art && <img alt="" draggable={false} src={`data:image/svg+xml,${encodeURIComponent(art)}`} />}
    </span>
  );
});

const segmenter = new Intl.Segmenter(undefined, { granularity: "grapheme" });
const candidate = /[\p{Extended_Pictographic}\p{Regional_Indicator}\p{Emoji_Modifier}\u20e3\u{1f9b0}-\u{1f9b3}]/u;

export function EmojiText({ text }: { text: string }) {
  if (!candidate.test(text)) return text;
  const parts = [];
  let start = 0;
  for (const { segment, index } of segmenter.segment(text)) {
    if (!candidate.test(segment)) continue;
    if (index > start) parts.push(text.slice(start, index));
    parts.push(<Emoji key={index} emoji={segment} />);
    start = index + segment.length;
  }
  if (start < text.length) parts.push(text.slice(start));
  return <>{parts}</>;
}
