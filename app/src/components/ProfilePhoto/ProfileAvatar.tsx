/* The person's photo in a circle, or `fallback` (their initials, Media's sphere) while they have none. */

import type { ReactNode } from "react";
import { verifiedChatAccount } from "../../store/chatAccount";
import { teamPhotoServed, usePhotoChat } from "./team";
import { useProfilePhoto } from "./store";

export function ProfileAvatar({ size, fallback, className = "" }: { size: number; fallback: ReactNode; className?: string }) {
  const chat = usePhotoChat();
  const account = teamPhotoServed(chat) ? verifiedChatAccount(chat) : null;
  const photo = useProfilePhoto(account ?? undefined);
  if (!photo) return <>{fallback}</>;
  return <img src={photo} alt="" data-avatar="photo" width={size} height={size} className={`shrink-0 rounded-full object-cover ${className}`} style={{ width: size, height: size }} />;
}
