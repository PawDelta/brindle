type ArtGroup = [dictionary: string[], entries: Record<string, string>];
const groups = import.meta.glob<ArtGroup>(["./art/[0-9].json", "./art/1[0-9].json"], { import: "default" });
const pending = new Map<number, Promise<ArtGroup>>();
const ready = new Map<string, string>();
let index: Record<string, number> | undefined;
let loadingIndex: Promise<Record<string, number>> | undefined;

export function emojiKey(emoji: string): string {
  return emoji.replaceAll("\ufe0f", "");
}

export function emojiArt(emoji: string): string | undefined {
  return ready.get(emojiKey(emoji));
}

export function isListedEmoji(emoji: string): boolean | undefined {
  return index && Object.hasOwn(index, emojiKey(emoji));
}

function loadIndex() {
  loadingIndex ??= import("./art/index.json").then(({ default: data }) => (index = data))
    .catch((error: unknown) => {
      loadingIndex = undefined;
      throw error;
    });
  return loadingIndex;
}

function loadGroup(group: number) {
  let load = pending.get(group);
  if (!load) {
    load = groups[`./art/${group}.json`]()
      .catch((error: unknown) => {
        pending.delete(group);
        throw error;
      });
    pending.set(group, load);
  }
  return load;
}

export async function loadEmojiArt(emoji: string): Promise<string | undefined> {
  const key = emojiKey(emoji);
  const group = (await loadIndex())[key];
  if (typeof group !== "number") return undefined;
  const [dictionary, entries] = await loadGroup(group);
  const cached = ready.get(key);
  if (cached) return cached;
  const art = entries[key]?.replace(/~([0-9a-z]+)~/g, (_, token) => dictionary[parseInt(token, 36)]);
  if (art) ready.set(key, art);
  return art;
}
