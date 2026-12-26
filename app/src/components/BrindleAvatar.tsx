import Logo from "./Logo";

export function BrindleAvatar({ small = false, quiet = false }: { small?: boolean; quiet?: boolean }) {
  const box = small ? (quiet ? "size-5" : "size-4") : (quiet ? "size-7" : "size-5");
  return (
    <span aria-hidden="true" data-avatar="brindle" className={`inline-grid flex-none place-items-center rounded-[5px] bg-canvas shadow-[inset_0_0_0_1px_var(--line-strong)] ${box}`}>
      <Logo mark className={`[&_svg]:h-auto! ${small ? "[&_svg]:w-[10.5px]!" : "[&_svg]:w-[18px]!"}`} />
    </span>
  );
}
