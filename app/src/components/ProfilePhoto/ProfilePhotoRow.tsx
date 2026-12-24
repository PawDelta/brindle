/* Settings' "Profile photo" row: the avatar as it shows now, and the way into the sheet. */

import { useState, type ReactNode } from "react";
import type { DaemonClient } from "../../api/client";
import { button } from "../ui";
import { ProfilePhotoSheet } from "./ProfilePhotoSheet";

export function ProfilePhotoRow({ client, avatar }: { client: DaemonClient; avatar: ReactNode }) {
  const [editing, setEditing] = useState(false);
  return (
    <div className="flex items-center gap-s2" data-testid="profile-photo-row">
      {avatar}
      <span className="flex-1 text-sm">Profile photo</span>
      <button type="button" className={button} onClick={() => setEditing(true)}>
        Change
      </button>
      {editing && <ProfilePhotoSheet client={client} onClose={() => setEditing(false)} />}
    </div>
  );
}
