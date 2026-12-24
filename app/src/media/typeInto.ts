/* Puts words into a text field the way typing does, so ⌘Z undoes them: a value set from code is not in the field's
   undo history. False where the browser cannot, and the caller sets the value itself. */
export function typeInto(field: HTMLTextAreaElement | HTMLInputElement | null, text: string, start: number, end = start): boolean {
  if (!field || field.readOnly || typeof document.execCommand !== "function") return false;
  field.focus();
  field.setSelectionRange(start, end);
  return document.execCommand("insertText", false, text);
}
