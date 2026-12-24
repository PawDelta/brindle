import { Component, type ReactNode } from "react";
import { PageHeader } from "../components/PageHeader";
import { button, CARD, EMPTY, PAGE_HEAD } from "./parts";

/* What a Media screen shows in place of its content, so none is ever a blank canvas: loading, nothing to show, or a
   load that failed. */
export function ScreenState({ title, failed, loading, onAgain, lead, children }: {
  title: string; failed?: boolean; loading?: boolean; onAgain?(): void; lead?: ReactNode; children?: ReactNode;
}) {
  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>{lead}<PageHeader title={title} /></div>
      <div className="px-10 pt-2">
        <div data-empty data-screen-state role={failed ? "alert" : loading ? "status" : undefined} className={`${EMPTY} flex flex-wrap items-center gap-3`}>
          <p>{failed ? "This didn't load." : loading ? "Loading…" : children}</p>
          {failed && onAgain && <button type="button" className={button} onClick={onAgain}>Try again</button>}
        </div>
      </div>
    </div>
  );
}

/* One screen failing to draw keeps the sidebar and the rest of Media. Going anywhere else (`resetKey`) clears it. */
export class ScreenBoundary extends Component<{ resetKey: string; onBack(): void; children: ReactNode }, { failed: boolean }> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  componentDidUpdate(before: { resetKey: string }) {
    if (before.resetKey !== this.props.resetKey && this.state.failed) this.setState({ failed: false });
  }
  render() {
    if (!this.state.failed) return this.props.children;
    const again = () => this.setState({ failed: false });
    return (
      <div className="flex min-w-0 flex-1 items-start justify-center px-10 pt-8">
        <div role="alert" className={`${CARD} w-full max-w-[680px] px-6 py-5`}>
          <h1 className="text-base font-semibold">This didn't open</h1>
          <div className="mt-s2 flex gap-s1">
            <button type="button" className={button} onClick={again}>Try again</button>
            <button type="button" className={button} onClick={() => { again(); this.props.onBack(); }}>Back</button>
          </div>
        </div>
      </div>
    );
  }
}
