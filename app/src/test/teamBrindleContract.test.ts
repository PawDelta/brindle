/* The server's @brindle shapes (tests/fixtures/team_brindle) against the app's client types:
   each field the app reads is there under the app's name and holds the kind of value the app's type says.
   tsc is what checks that (`tsc -b`): a renamed field, or a string where the app reads a boolean or a list,
   fails to compile. */

import { expect, it } from "vitest";
import bootstrap from "../../../tests/fixtures/team_brindle/bootstrap_features.json";
import answer from "../../../tests/fixtures/team_brindle/message_sources.json";
import present from "../../../tests/fixtures/team_brindle/member_presence.json";
import person from "../../../tests/fixtures/team_brindle/person_ai.json";
import member from "../../../tests/fixtures/team_brindle/person_ai_member.json";
import request from "../../../tests/fixtures/team_brindle/request_via.json";
import type { ChatOrgSettings } from "../api/client";
import type { ChatConvDTO, ChatMemberDTO,ChatPostDTO, ChatPrincipalDTO, ChatRequestDTO, ChatSourceDTO, ChatStateDTO } from "../store/chat";

/* A JSON import types "work" as any string, so the app's unions of strings are widened to match. */
type Widened<T> = T extends string ? string : T extends boolean ? boolean : T extends number ? number
  : T extends object ? { [K in keyof T]: Widened<T[K]> } : T;
type Sent<T, K extends keyof T> = Widened<Required<Pick<T, K>>>;

bootstrap satisfies Sent<ChatStateDTO, "features">;
bootstrap.conversations satisfies Widened<Pick<ChatConvDTO, "conv" | "type" | "company">>[];    // absent: an ordinary channel
bootstrap.settings satisfies Sent<ChatOrgSettings["settings"], "brindle_in_channels" | "git_locations">;
answer satisfies Sent<ChatPostDTO, "sources" | "kind" | "by">;
answer.sources satisfies Sent<ChatSourceDTO, "kind" | "id" | "title" | "detail" | "linked">[];
person satisfies Sent<ChatPrincipalDTO, "sub" | "handle" | "name" | "member" | "ai">;
member satisfies Sent<ChatMemberDTO, "sub" | "handle" | "name" | "ai">;
present satisfies Sent<ChatMemberDTO, "sub" | "handle" | "name" | "presence">;
request satisfies Sent<ChatRequestDTO, "request" | "kind" | "state" | "from" | "to" | "title" | "about" | "via">;

it("the server's answer shows a source the reader can open and one they can't", () => {
  expect(new Set(answer.sources.map((s) => s.linked))).toEqual(new Set([true, false]));
});
