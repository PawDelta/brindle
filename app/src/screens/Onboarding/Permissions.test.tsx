import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { connectDaemon } from "../../test/harness";
import { FakeDaemon } from "../../test/fakeDaemon";
import { Permissions } from "./Permissions";

afterEach(cleanup);

it("applies the selected permission level", async () => {
  const daemon = new FakeDaemon();
  const { client } = connectDaemon(daemon);
  const onNext = vi.fn();
  render(<Permissions client={client} onNext={onNext} />);
  const row = (await screen.findByRole("rowheader", { name: /Edit and commit/ })).closest("tr")!;
  fireEvent.click(within(row).getAllByRole("cell")[2]);
  fireEvent.click(screen.getByRole("button", { name: "Continue with Standard" }));
  await waitFor(() => expect(onNext).toHaveBeenCalledOnce());
  expect(daemon.data.policy.preset).toBe("standard");
});
