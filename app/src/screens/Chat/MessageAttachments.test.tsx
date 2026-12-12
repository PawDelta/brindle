import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it } from "vitest";
import type { DaemonClient } from "../../api/client";
import type { ChatPostDTO } from "../../store/chat";
import { MessageAttachments } from "./MessageAttachments";

afterEach(cleanup);

it("marks the files the message says were masked, and no other", () => {
  const message = {
    text: "the env\n\n(env, prod.txt, keys.txt: secrets were masked before upload)",
    files: [
      { file: "f1", name: "env, prod.txt" },
      { file: "f2", name: "keys.txt" },
      { file: "f3", name: "notes.txt" },
    ],
  } as ChatPostDTO;
  render(<MessageAttachments message={message} client={{} as DaemonClient} navigate={() => undefined} />);

  expect(screen.getAllByTestId("chat-file").map((f) => !!f.querySelector('[data-field="masked"]')))
    .toEqual([true, true, false]);
});
