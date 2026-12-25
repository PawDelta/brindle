import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { question } from "../../test/fixtures";
import { ItemLinks } from "./ItemLinks";

it.fails("opens the originating session from the question's context links", () => {
  const opened: string[] = [];
  render(<ItemLinks item={question} ctx={{
    goTo: (item) => () => opened.push(item.agent_id ?? ""),
    review: () => undefined, repo: () => null, sessionTitle: () => "Invites",
  }} />);

  fireEvent.click(screen.getByRole("button", { name: /Invites/ }));

  expect(opened).toEqual([question.agent_id]);
});
