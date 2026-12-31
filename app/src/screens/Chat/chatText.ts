export const CHAT_TEXT_MAX = 16384;
const utf8 = new TextEncoder();

export const byteCount = (text: string) => utf8.encode(text).length;
export const chatBytesLeft = (text: string) => CHAT_TEXT_MAX - byteCount(text);

export function chatBudgetLabel(remaining: number) {
  return remaining < 0
    ? `Shorten your message by ${(-remaining).toLocaleString()} UTF-8 bytes.`
    : `${remaining.toLocaleString()} UTF-8 bytes left`;
}
