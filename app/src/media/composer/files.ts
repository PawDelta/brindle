import { useEffect, useReducer } from "react";
import type { DaemonClient } from "../../api/client";
import type { MediaAction } from "../serverSignIn";
import { fitPicture, HEIC_ACCEPT, isHeic } from "./fit";
import type { Attached } from "./rules";

/* Pictures and videos added from this computer. The engine keeps them and the post carries `brindle-file:<name>`;
   what is drawn is a blob of the same bytes. */

export const LOCAL = "brindle-file:";
export const isLocal = (url: string) => url.startsWith(LOCAL);

/* What the file picker offers: what the engine keeps, and HEIC, which is made a JPEG on the way. */
export const IMAGE_TYPES = `image/png,image/jpeg,image/gif,image/webp,${HEIC_ACCEPT}`;
export const VIDEO_TYPES = "video/mp4,video/quicktime";

export const isPictureOrVideo = (file: File) => /^(image|video)\//.test(file.type) || isHeic(file);

/* Each kept file's blob address, for as long as the app is open. */
const drawn = new Map<string, string>();
const draw = (blob: Blob) => (typeof URL.createObjectURL === "function" ? URL.createObjectURL(blob) : "");

/* Hands the file to the engine and answers what the post carries for it. */
export async function addFile(client: DaemonClient, file: Blob, { canWrite, acceptReply }: MediaAction): Promise<Attached | undefined> {
  const fitted = await fitPicture(file);
  if (!canWrite() && !(await acceptReply())) return;
  if (!canWrite()) throw new Error("That file could not be added.");
  const { url, kind } = await client.addMediaFile(fitted);
  if (!(await acceptReply())) return;
  drawn.set(url, draw(fitted));
  return { url, kind };
}

export const drawnAt = (url: string) => (isLocal(url) ? drawn.get(url) ?? "" : url);

/* The same attachments, each kept file with the address to draw it from (read from the engine where this window has
   not seen it: a saved post opened again). */
export function useDrawn(client: DaemonClient | null | undefined, media: Attached[]): Attached[] {
  const [, redraw] = useReducer((n: number) => n + 1, 0);
  const missing = media.filter((m) => isLocal(m.url) && !drawn.has(m.url)).map((m) => m.url).join(" ");
  useEffect(() => {
    if (!client || !missing) return;
    let current = true;
    for (const url of missing.split(" ")) {
      client.mediaFile(url.slice(LOCAL.length)).then((blob) => {
        drawn.set(url, draw(blob));
        if (current) redraw();
      }, () => {});
    }
    return () => { current = false; };
  }, [client, missing]);
  return media.map((m) => (isLocal(m.url) ? { ...m, src: drawnAt(m.url) } : m));
}
