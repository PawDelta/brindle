/* The Inbox row for a work request addressed to the person (Team chat card a3;
   docs/design/team-chat/spec.md, sections 5.8 and 5.9). */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { NotBuilt } from "../../chatStub";
import type { Route } from "../../routes";
import type { Row } from "./queue";

export interface WorkRequestRowProps {
  row: Row;
  client: DaemonClient;
  navigate(route: Route): void;
}

export function WorkRequestRow(_props: WorkRequestRowProps): ReactElement {
  throw new NotBuilt("a3", "WorkRequestRow");
}
