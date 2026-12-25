import { useState, type ComponentPropsWithRef } from "react";

export interface InboxDraftKey {
  item: string;
  revision?: string | number | null;
}

interface InboxDraft {
  text: string;
  textarea: Pick<ComponentPropsWithRef<"textarea">, "value" | "onChange" | "onSelect" | "ref">;
  clear(): void;
}

/** One editor's existing text state. A key opts the editor into the Inbox draft contract. */
export function useInboxDraft(_key?: InboxDraftKey): InboxDraft {
  const [text, setText] = useState("");
  return {
    text,
    textarea: { value: text, onChange: (event) => setText(event.currentTarget.value) },
    // The current editor is discarded when its row settles.
    clear() {},
  };
}
