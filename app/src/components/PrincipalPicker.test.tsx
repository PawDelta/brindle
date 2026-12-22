import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { ChatPrincipalDTO } from "../store/chat";
import { PrincipalPicker } from "./PrincipalPicker";

afterEach(cleanup);

function picker() {
  const replies: ((rows: ChatPrincipalDTO[]) => void)[] = [];
  const load = () => new Promise<ChatPrincipalDTO[]>((resolve) => replies.push(resolve));
  const onChange = vi.fn();
  render(<PrincipalPicker label="Members" value={[]} onChange={onChange} load={load} kinds={["person"]} />);
  return {
    reply: (index: number, sub: string) => act(async () => { replies[index]([{ sub }]); }),
    search: (value: string) => fireEvent.change(screen.getByRole("searchbox"), { target: { value } }),
    select: screen.getByRole<HTMLSelectElement>("combobox"),
    add: screen.getByRole<HTMLButtonElement>("button"),
    onChange,
  };
}

it("drops an unadded choice when the search changes", async () => {
  const { reply, search, select, add, onChange } = picker();
  await reply(0, "sam");
  fireEvent.change(select, { target: { value: "person:sam" } });
  expect(add.disabled).toBe(false);
  search("lee");
  const disabledDuringLoad = add.disabled;
  await reply(1, "lee");
  expect(select.value).toBe("");
  fireEvent.click(add);
  expect(onChange).not.toHaveBeenCalled();
  expect(disabledDuringLoad).toBe(true);
  search("");
  await reply(2, "sam");
  expect(select.value).toBe("");
});

it("ignores an older reply for a repeated search", async () => {
  const { reply, search, select } = picker();
  search("sam");
  search("");
  await reply(2, "lee");
  await reply(0, "sam");
  expect(Array.from(select.options, (option) => option.value)).toEqual(["", "person:lee"]);
});
