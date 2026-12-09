/* A short reason, typed and sent: asking for access to a Library document, rejecting a work
   request (Team chat card l2; docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import { NotBuilt } from "../chatStub";

export interface ReasonFormProps {
  label: string;
  placeholder?: string;
  required?: boolean;
  max?: number;
  onSubmit(reason: string): void;
  onCancel(): void;
}

export function ReasonForm(_props: ReasonFormProps): ReactElement {
  throw new NotBuilt("l2", "ReasonForm");
}
