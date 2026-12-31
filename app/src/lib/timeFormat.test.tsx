import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import type { DaemonClient } from "../api/client";
import { TimeFormatChoices } from "../components/TimeFormatChoices";
import { holdLine, whenLabel, type MadePost } from "../media/launch/made";
import { clockTime } from "../media/launch/model";
import { MessageList } from "../screens/Chat/MessageList";
import { MessageRow } from "../screens/Chat/MessageRow";
import type { ChatPostDTO } from "../store/chat";
import { setTimeFormat, TIME_FORMAT_KEY } from "./timeFormat";

afterEach(() => {
  act(() => setTimeFormat("system"));
  vi.restoreAllMocks();
});

test("changing the time format updates mounted chat clocks and their hover titles", () => {
  const toLocaleString = Date.prototype.toLocaleString;
  vi.spyOn(Date.prototype, "toLocaleString").mockImplementation(function (this: Date, _locales, options) {
    return toLocaleString.call(this, "en-US", options);
  });
  const messages: ChatPostDTO[] = [0, 12].map((hour, index) => ({
    seq: index + 1, kind: "message", at: new Date(2026, 5, 5, hour, 30).getTime() / 1000,
    text: "A message",
  }));
  render(<>
    <TimeFormatChoices />
    <MessageList messages={messages} pending={[]} more={false} readSeq={0} onOlder={vi.fn()} onEnd={vi.fn()}
      label="Chat" renderRow={(message, continued) => <MessageRow message={message} continued={continued}
        me="me" client={{} as DaemonClient} navigate={vi.fn()} />} />
  </>);
  const choices = within(screen.getByRole("group", { name: "Time format" }));
  const clocks = screen.getAllByTestId("message-row").map((row) => row.querySelector("time")!);
  const shown = () => clocks.map((clock) => clock.textContent);
  const titles = () => clocks.map((clock) => clock.title);

  fireEvent.click(choices.getByRole("button", { name: "24-hour" }));
  expect(shown()).toEqual(["00:30", "12:30"]);
  expect(titles()).toEqual(["6/5/2026, 00:30:00", "6/5/2026, 12:30:00"]);

  fireEvent.click(choices.getByRole("button", { name: "12-hour" }));
  expect(shown()).toEqual(["12:30 AM", "12:30 PM"]);
  expect(titles()).toEqual(["6/5/2026, 12:30:00 AM", "6/5/2026, 12:30:00 PM"]);

  fireEvent.click(choices.getByRole("button", { name: "24-hour" }));
  fireEvent.click(choices.getByRole("button", { name: "System" }));
  expect(shown()).toEqual(["12:30 AM", "12:30 PM"]);

  localStorage.setItem(TIME_FORMAT_KEY, "24-hour");
  act(() => window.dispatchEvent(new StorageEvent("storage", { key: TIME_FORMAT_KEY, storageArea: localStorage })));
  expect(shown()).toEqual(["00:30", "12:30"]);
});

test("Encore's launch times follow the time format", () => {
  const toLocaleString = Date.prototype.toLocaleString;
  vi.spyOn(Date.prototype, "toLocaleString").mockImplementation(function (this: Date, _locales, options) {
    return toLocaleString.call(this, "en-US", options);
  });
  const at = "2026-06-05T21:05:00";
  const shown = () => [whenLabel({ at } as MadePost, "2026-06-05T09:00:00"), holdLine({ hold: "time", holdUntil: at, pageUrl: null }),
    clockTime(new Date(at).getTime())];
  setTimeFormat("12-hour");
  expect(shown()).toEqual(["9:05 PM", "Fri 5 Jun, 9:05 PM", "9:05 PM"]);
  setTimeFormat("24-hour");
  expect(shown()).toEqual(["21:05", "Fri 5 Jun, 21:05", "21:05"]);
});
