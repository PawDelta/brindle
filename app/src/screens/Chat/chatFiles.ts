import { resizePicture } from "../../media/composer/fit";

const FILE_MAX = 8 * 1024 * 1024; // daemon routes_chat.FILE_MAX
export const CHAT_FILENAME_LIMIT = 160;
/* The name the daemon keeps a file under (src/brindle/attachments.py safe_name). */
export const storedName = (name: string) => name.replace(/\\/g, "/").split("/").pop()!.replace(/[^A-Za-z0-9._-]/gu, "_")
  .replace(/^[._]+|[._]+$/g, "").slice(0, CHAT_FILENAME_LIMIT) || "attachment";
export const isChatImage = (type?: string) => type === "image/png" || type === "image/jpeg"
  || type === "image/gif" || type === "image/webp";

async function isStill(file: Blob): Promise<boolean> {
  if (file.type === "image/jpeg") return true;
  if (file.type === "image/webp") {
    const header = new Uint8Array(await file.slice(12, 21).arrayBuffer());
    // VP8X carries the animation flag. A simple VP8/VP8L image is always still.
    return String.fromCharCode(...header.subarray(0, 4)) !== "VP8X" || !(header[8] & 2);
  }
  if (file.type !== "image/png") return false;
  const bytes = new DataView(await file.arrayBuffer());
  // APNG places its animation control chunk before the first image data chunk.
  for (let offset = 8; offset + 12 <= bytes.byteLength; offset += 12 + bytes.getUint32(offset)) {
    const chunk = bytes.getUint32(offset + 4);
    if (chunk === 0x6163544c) return false; // acTL
    if (chunk === 0x49444154) return true;  // IDAT
  }
  return false;
}

export async function fitChatFile(file: File): Promise<File | null> {
  if (file.size <= FILE_MAX) return file;
  try {
    const type = file.type || ({ png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", webp: "image/webp" } as Record<string, string>)[file.name.split(".").pop()!.toLowerCase()];
    const source = file.type ? file : file.slice(0, file.size, type);
    if (!(await isStill(source))) return null;
    // Try full resolution first. Keep PNG screenshots lossless as dimensions come down.
    const copy = await resizePicture(source, false, { maxBytes: FILE_MAX + 1, maxSide: 4096, keepPng: type === "image/png" });
    if (!copy) return null;
    const extension = copy.type === "image/png" ? "png" : "jpg";
    const matching = extension === "png" ? /\.png$/i : /\.jpe?g$/i;
    const name = matching.test(file.name) ? file.name : `${file.name.replace(/\.[^.]+$/, "")}.${extension}`;
    return new File([copy], name, { type: copy.type, lastModified: file.lastModified });
  } catch {
    return null;
  }
}
