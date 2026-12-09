/* The Inbox row for a Library access request or a supervisor's attachment that waits for its owner
   (Team chat card l2; docs/design/team-chat/spec.md, sections 5.8 and 5.9). */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { NotBuilt } from "../../chatStub";
import type { Route } from "../../routes";
import type { Row } from "./queue";

export interface LibraryRowsProps {
  row: Row;
  client: DaemonClient;
  navigate(route: Route): void;
}

export function LibraryRows(_props: LibraryRowsProps): ReactElement {
  throw new NotBuilt("l2", "LibraryRows");
}
