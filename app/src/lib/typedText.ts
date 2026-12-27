/* A change that put text in a box the person didn't key in: a paste, a drop, or an undo or redo, which can bring
   back either. Text holding any is not sent as words they typed. */
export function notKeyed(event: Event): boolean {
  return /^(?:insertFromPaste|insertFromDrop|historyUndo|historyRedo)$/.test((event as InputEvent).inputType);
}
