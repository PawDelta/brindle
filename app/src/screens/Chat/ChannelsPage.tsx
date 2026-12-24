import type { ReactElement } from "react";

export function ChannelsPage(): ReactElement {
  return (
    <section className="flex min-h-0 flex-1 flex-col" aria-label="Channels">
      <header className="flex min-h-[52px] shrink-0 items-center border-b border-line px-7">
        <h1 className="text-base font-semibold text-ink">Channels</h1>
      </header>
    </section>
  );
}
