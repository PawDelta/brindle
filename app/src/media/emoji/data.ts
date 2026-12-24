/* The emoji the picker offers. The list is the emojibase-data 18 package (English, compact), MIT licensed, which
   ships its own licence. It is loaded the first time a picker opens, so it stays out of the app's main
   bundle. Skin-tone variants and the bare skin-tone swatches (the "components" group) are left out; a person who
   wants one can still type it. */

export interface EmojiEntry {
  emoji: string;
  label: string;
  group: number;
  tags: string[];
}

export const GROUPS: { id: number; name: string; icon: string }[] = [
  { id: 0, name: "Smileys & emotion", icon: "😀" },
  { id: 1, name: "People & body", icon: "👋" },
  { id: 3, name: "Animals & nature", icon: "🐻" },
  { id: 4, name: "Food & drink", icon: "🍔" },
  { id: 5, name: "Travel & places", icon: "✈️" },
  { id: 6, name: "Activities", icon: "⚽" },
  { id: 7, name: "Objects", icon: "💡" },
  { id: 8, name: "Symbols", icon: "🔣" },
  { id: 9, name: "Flags", icon: "🏁" },
];

interface Raw {
  unicode: string;
  label: string;
  group?: number;
  tags?: string[];
}

let loaded: Promise<EmojiEntry[]> | undefined;

export function loadEmoji(): Promise<EmojiEntry[]> {
  loaded ??= import("emojibase-data/en/compact.json").then((module) =>
    (module.default as Raw[])
      .filter((e) => e.group !== undefined && GROUPS.some((g) => g.id === e.group))
      .map((e) => ({ emoji: e.unicode, label: e.label, group: e.group!, tags: e.tags ?? [] })),
  );
  return loaded;
}

/* The entries whose name or tags contain every word of `query`. */
export function searchEmoji(all: EmojiEntry[], query: string): EmojiEntry[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  if (words.length === 0) return all;
  return all.filter((e) => {
    const hay = `${e.label} ${e.tags.join(" ")}`.toLowerCase();
    return words.every((w) => hay.includes(w));
  });
}
