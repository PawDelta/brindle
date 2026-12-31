export const CHAT_TEXT_MAX = 16384;
const utf8 = new TextEncoder();

export const byteCount = (text: string) => utf8.encode(text).length;
export const chatBytesLeft = (text: string) => CHAT_TEXT_MAX - byteCount(text);

const AT_NAMES = /\b(?:https?:\/\/|www\.)[^\s<>]+|(?<![\p{L}\p{N}_@])@([\p{L}\p{N}_.-]+)(?![\p{L}\p{N}_.@-])/giu;

/* The @names of a text that `known` (given one in lower case) knows, and where each stands with its @. Sending and
   showing a message both use it, so that whoever is notified is also shown as mentioned. */
export function* namesIn(text: string, known: (name: string) => boolean): Generator<{ name: string; from: number; to: number }> {
  for (const match of text.matchAll(AT_NAMES)) {
    let name = match[1]?.toLowerCase();
    if (!name) continue;
    // A final period can belong to a name.
    while (name.endsWith(".") && !known(name)) name = name.slice(0, -1);
    if (known(name)) yield { name, from: match.index, to: match.index + 1 + name.length };
  }
}

export function chatBudgetLabel(remaining: number) {
  return remaining < 0
    ? `Shorten your message by ${(-remaining).toLocaleString()} UTF-8 bytes.`
    : `${remaining.toLocaleString()} UTF-8 bytes left`;
}
