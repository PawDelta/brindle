/* A picture too large to post is made smaller before it is kept, so none is refused for its size: the tightest
   network takes 2 MB (Bluesky). */

const MAX_BYTES = 1_900_000;
const MAX_SIDE = 2048;
const QUALITIES = [0.9, 0.8, 0.7, 0.6, 0.5];

/* An iPhone's HEIC, which no network takes. Some systems give such a file no type, so its name says it then. */
export const HEIC_ACCEPT = "image/heic,image/heif,.heic,.heif";
export const isHeic = (file: Blob) =>
  file.type ? /^image\/hei[cf]/.test(file.type) : /\.hei[cf]$/i.test((file as Partial<File>).name ?? "");

const NO_HEIC = "This photo is HEIC, which can’t be converted here. Export it as JPEG.";

const encode = (canvas: HTMLCanvasElement, type: string, quality?: number) =>
  new Promise<Blob | null>((done) => canvas.toBlob(done, type, quality));

const seeThrough = (paint: CanvasRenderingContext2D, { width, height }: HTMLCanvasElement) => {
  const { data } = paint.getImageData(0, 0, width, height);
  for (let i = 3; i < data.length; i += 4) if (data[i] < 255) return true;
  return false;
};

/* A copy that fits: a JPEG, or a PNG where parts of a picture are see-through. Null where this window cannot make
   one. */
export async function resizePicture(file: Blob, heic: boolean, {
  maxBytes = MAX_BYTES, maxSide = MAX_SIDE, keepPng = false,
} = {}): Promise<Blob | null> {
  let bitmap: ImageBitmap;
  try {
    bitmap = await createImageBitmap(file, { imageOrientation: "from-image" });
  } catch {
    return null;
  }
  try {
    const canvas = document.createElement("canvas");
    const longest = Math.max(bitmap.width, bitmap.height);
    let png: boolean | undefined;
    // a PNG has no quality to give up, so it only fits by getting smaller
    for (let side = Math.min(maxSide, longest); side >= 1; side = Math.floor(side * 0.8)) {
      canvas.width = Math.max(1, Math.round((bitmap.width * side) / longest));
      canvas.height = Math.max(1, Math.round((bitmap.height * side) / longest));
      const paint = canvas.getContext("2d");
      if (!paint) return null;
      paint.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
      png ??= keepPng || (!heic && file.type !== "image/jpeg" && seeThrough(paint, canvas));
      for (const quality of png ? [undefined] : QUALITIES) {
        const blob = await encode(canvas, png ? "image/png" : "image/jpeg", quality);
        if (!blob) return null;
        if (blob.size < maxBytes) return blob;
      }
    }
    return null;
  } finally {
    bitmap.close();
  }
}

/* The file itself where it already fits or is not a still picture, else a copy that does. A HEIC is always copied,
   and refused in words where that cannot be done; any other picture goes as it is, for the engine or the network to
   say what is wrong with it. */
export async function fitPicture(file: Blob): Promise<Blob> {
  const heic = isHeic(file);
  // a GIF is left alone: a canvas would keep only its first frame
  if (!heic && (!file.type.startsWith("image/") || file.type === "image/gif" || file.size < MAX_BYTES)) return file;
  const copy = await resizePicture(file, heic);
  if (!copy && heic) throw new Error(NO_HEIC);
  return copy ?? file;
}
