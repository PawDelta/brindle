/* The photo editor's arithmetic, apart from the screen. The picture sits in a round window VIEW px
   across, scaled so it covers the window (the short side fills it) times `zoom`; `x` and `y` say how far
   the picture's middle is from the window's, in window px. cropRect is the square of the picture, in its
   own pixels, that the window shows: what is kept (resized to OUT px by image.ts). */

export const VIEW = 240;
export const OUT = 256;
export const MIN_ZOOM = 1;
export const MAX_ZOOM = 4;

export interface Size {
  width: number;
  height: number;
}

export interface Framing {
  zoom: number;
  x: number;
  y: number;
}

export interface Crop {
  x: number;
  y: number;
  size: number;
}

/* Window px per picture px. */
export const scaleOf = ({ width, height }: Size, zoom: number): number => (VIEW / Math.min(width, height)) * zoom;

export const clampZoom = (zoom: number): number => Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, zoom));

/* The picture always covers the window: a pan can't pull an edge inside it. */
export function frame(natural: Size, next: Framing): Framing {
  const zoom = clampZoom(next.zoom);
  const scale = scaleOf(natural, zoom);
  const limitX = Math.max(0, (natural.width * scale - VIEW) / 2);
  const limitY = Math.max(0, (natural.height * scale - VIEW) / 2);
  return { zoom, x: Math.min(limitX, Math.max(-limitX, next.x)), y: Math.min(limitY, Math.max(-limitY, next.y)) };
}

export function cropRect(natural: Size, framing: Framing): Crop {
  const { zoom, x, y } = frame(natural, framing);
  const scale = scaleOf(natural, zoom);
  const size = VIEW / scale;
  return { x: natural.width / 2 - x / scale - size / 2, y: natural.height / 2 - y / scale - size / 2, size };
}
