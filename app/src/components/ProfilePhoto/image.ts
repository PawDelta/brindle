/* The photo editor's two browser calls: reading a chosen file as a picture, and drawing the cropped
   square at OUT px. Kept apart so the editor's tests stand in for them (jsdom decodes and draws nothing). */

import { OUT, type Crop, type Size } from "./crop";

/* What the engine keeps (profile_photo.py), and the most we will read before shrinking it. */
export const ACCEPTED = ["image/png", "image/jpeg", "image/webp"];
export const MAX_PICK_BYTES = 20 * 1024 * 1024;

export interface Picked extends Size {
  src: string;
  image: CanvasImageSource;
}

export function loadPhoto(file: File): Promise<Picked> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error("couldn't read that file"));
    reader.onload = () => {
      const src = String(reader.result);
      const image = new Image();
      image.onerror = () => reject(new Error("couldn't open that image"));
      image.onload = () => resolve({ src, image, width: image.naturalWidth, height: image.naturalHeight });
      image.src = src;
    };
    reader.readAsDataURL(file);
  });
}

/* The crop as a 256px JPEG data URL (white behind a transparent picture; the avatar is drawn round by CSS). */
export function renderPhoto(picked: Picked, crop: Crop): string {
  const canvas = document.createElement("canvas");
  canvas.width = OUT;
  canvas.height = OUT;
  const context = canvas.getContext("2d");
  if (!context) throw new Error("couldn't draw the photo");
  context.fillStyle = "#fff";
  context.fillRect(0, 0, OUT, OUT);
  context.imageSmoothingQuality = "high";
  context.drawImage(picked.image, crop.x, crop.y, crop.size, crop.size, 0, 0, OUT, OUT);
  return canvas.toDataURL("image/jpeg", 0.9);
}
