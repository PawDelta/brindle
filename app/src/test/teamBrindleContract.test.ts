/* The server's @brindle and presence shapes (tests/fixtures/team_brindle) against the app's client types:
   each field the app reads is named by its type here (tsc fails when a type drops one) and is in the
   server's shape (the test fails when the server renames one). presence_heartbeat.json is the daemon's
   call: the app has no type for it. */

import { expect, it } from "vitest";
import bootstrap from "../../../tests/fixtures/team_brindle/bootstrap_features.json";
import answer from "../../../tests/fixtures/team_brindle/message_sources.json";
import person from "../../../tests/fixtures/team_brindle/person_ai.json";
import member from "../../../tests/fixtures/team_brindle/person_ai_member.json";
import present from "../../../tests/fixtures/team_brindle/person_presence.json";
import request from "../../../tests/fixtures/team_brindle/request_via.json";
import type { ChatOrgSettings } from "../api/client";
import type { ChatMemberDTO, ChatPostDTO, ChatPrincipalDTO, ChatRequestDTO, ChatSourceDTO, ChatStateDTO } from "../store/chat";

const read = <T>(...keys: (keyof T & string)[]) => keys;
const settings = read<ChatOrgSettings["settings"]>("brindle_in_channels", "git_locations");

it.each<[what: string, shape: object, keys: string[]]>([
  ["features", bootstrap, read<ChatStateDTO>("features")],
  ["settings", bootstrap.settings, settings],
  ["an answer", answer, read<ChatPostDTO>("sources", "kind", "by")],
  ...answer.sources.map((s): [string, object, string[]] => [`a ${s.kind} source`, s, read<ChatSourceDTO>("kind", "id", "title", "detail", "linked")]),
  ["@brindle in the picker", person, read<ChatPrincipalDTO>("sub", "handle", "name", "member", "ai")],
  ["@brindle among members", member, read<ChatMemberDTO>("sub", "handle", "name", "ai")],
  ["a person's presence", present, read<ChatPrincipalDTO>("sub", "handle", "name", "member", "presence")],
  ["a request passed on", request, read<ChatRequestDTO>("request", "kind", "state", "from", "to", "title", "about", "via")],
])("the server sends what the app reads: %s", (_what, shape, keys) => {
  expect(Object.keys(shape)).toEqual(expect.arrayContaining(keys));
});
