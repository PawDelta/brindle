import { useLayoutEffect, useRef, type ComponentProps } from "react";
import { countEmoji, EmojiText } from "./Emoji";

/** Every keystroke draws the whole draft again, so a draft with more emoji than this, or longer than any
 *  message can be, keeps the system's. */
const MOST_DRAWN = 200, LONGEST_DRAWN = 16_384;

/**
 * A textarea whose emoji show brindle's art. A textarea can only draw the system's emoji, so while the
 * text has any, the same text is drawn over it with our art, and the field's own text is see-through.
 * Typing, selecting, undo and spelling stay the field's. `wrapperClass` holds its place in the
 * layout; without one it is a plain textarea (a session's draft goes to a terminal).
 */
export function EmojiTextarea({ wrapperClass, className = "", style, ...props }: ComponentProps<"textarea"> & {
  value: string;
  wrapperClass?: string;
}) {
  const overlay = useRef<HTMLDivElement>(null);
  const emoji = wrapperClass === undefined || props.value.length > LONGEST_DRAWN ? 0 : countEmoji(props.value);
  const drawn = emoji > 0 && emoji <= MOST_DRAWN;
  useLayoutEffect(() => {
    const copy = overlay.current;
    const field = copy?.previousElementSibling;
    if (!copy || !field) return;
    // Wrap where the field wraps (a classic scrollbar narrows it) and show the lines it shows.
    const follow = () => {
      copy.style.width = `${field.clientWidth}px`;
      copy.scrollTop = field.scrollTop;
    };
    follow();
    field.addEventListener("scroll", follow);
    const watcher = typeof ResizeObserver === "undefined" ? undefined : new ResizeObserver(follow);
    watcher?.observe(field);
    return () => {
      field.removeEventListener("scroll", follow);
      watcher?.disconnect();
    };
  }, [drawn, props.value]);
  if (wrapperClass === undefined) return <textarea {...props} className={className} style={style} />;
  return (
    <div className={`relative ${wrapperClass}`}>
      <textarea {...props} className={`${className} w-full ${drawn ? "brindle-typed" : ""}`} style={style} />
      {drawn && (
        <div ref={overlay} aria-hidden="true" data-testid="typed-emoji" className={`${className} brindle-typed-copy`}
          style={{ maskImage: style?.maskImage, WebkitMaskImage: style?.WebkitMaskImage }}>
          <EmojiText text={props.value} typed />{"\u200b"}
        </div>
      )}
    </div>
  );
}
