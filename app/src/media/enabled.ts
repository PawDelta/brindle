/* The Media switch, as the app reads it. Off unless the person turned Media on. Until the screens read it
   from the daemon (Media's own setting, `brindle media on|off`), the app keeps the person's choice here. */
export const MEDIA_KEY = "brindle.media.on";

export function mediaEnabled(): boolean {
  try {
    return localStorage.getItem(MEDIA_KEY) === "1";
  } catch {
    return false;
  }
}
