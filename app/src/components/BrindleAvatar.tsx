import Logo from "./Logo";

export function BrindleAvatar({ small = false }: { small?: boolean }) {
  return (
    <span aria-hidden="true" data-avatar="brindle" className={`inline-grid flex-none place-items-center rounded-full bg-canvas text-ink-2 shadow-[inset_0_0_0_1px_var(--line-strong)] ${small ? "size-4" : "size-5"}`}>
      <Logo mark className={`[&_path]:stroke-current! [&_svg]:h-auto! ${small ? "[&_svg]:w-[10.5px]!" : "[&_svg]:w-[13px]!"}`} />
    </span>
  );
}
