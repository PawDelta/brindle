import type { Platform } from "../types";
import type { Channel } from "./types";

/* Who sends it. brindle sends what the person has approved, except where the platform won't take it from
   software: a cold reply or message on X, and a cold message on Bluesky. Those the person sends themselves,
   from their own account, in one tap ("You send"). LinkedIn has no messages here. */
export function youSend(platform: Platform, channel: Channel, cold: boolean): boolean {
  if (!cold) return false;
  if (platform === "x") return true;
  return platform === "bluesky" && channel === "dm";
}

/* The platform's own page to send it from, so the person lands where they would write it. */
export function sendUrl(platform: Platform, handle: string, channel: Channel): string {
  const bare = handle.replace(/^@/, "");
  if (platform === "x") return channel === "dm" ? "https://x.com/messages" : `https://x.com/${bare}`;
  if (platform === "bluesky") return channel === "dm" ? "https://bsky.app/messages" : `https://bsky.app/profile/${bare}`;
  return "https://www.linkedin.com/feed/";
}
