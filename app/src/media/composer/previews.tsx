import { createContext, useContext, type ReactNode } from "react";
import { CommentGlyph, HeartGlyph, RepostGlyph, ShareGlyph, BookmarkGlyph } from "../launch/icons";
import { ImageIcon, LinkGlyph } from "../icons";
import { PlatformMark } from "../parts";
import type { Platform } from "../types";
import type { FormatId } from "./formats";
import { LikeGlyph, PlayIcon, SendIcon, ViewsGlyph } from "./glyphs";
import type { Attached, NetworkRules } from "./rules";

/* How a post looks on each network, one component per network in a registry. A network the engine adds without a
   component here is drawn by the generic preview from its rules (a media area where it takes media, a title field
   where it has one), so a new network is previewable before anyone draws it. */

export interface PreviewProps {
  platform: string;
  rules: NetworkRules;
  account: { name: string; handle?: string; followers?: number };
  /* The words, already drawn as editable text. */
  body: ReactNode;
  link: string;
  /* The linked page's title, where it is known. */
  linkTitle?: string;
  /* What this network will post: empty where it takes none. */
  media: Attached[];
  title: string;
  onTitle?(title: string): void;
  /* A picture the surface supplies itself (the review's release tile). */
  extra?: ReactNode;
  onAttach?(): void;
  /* The shape to draw it in (formats.ts); each network has a usual one. */
  format?: FormatId;
  /* What the post still lacks for that shape, said where the picture or card would be. */
  need?: { message: string; attach: boolean } | null;
}

export type PreviewComponent = (props: PreviewProps) => ReactNode;

const handleOf = (a: PreviewProps["account"]) => a.handle ?? "";
const host = (link: string) => link.replace(/^https?:\/\//, "").split("/")[0];
const bare = (link: string) => link.replace(/^https?:\/\//, "");

export function Avatar({ name, size = 44, square }: { name: string; size?: number; square?: boolean }) {
  return (
    <span
      aria-hidden
      data-avatar="account"
      className={`inline-grid shrink-0 place-items-center bg-[var(--m-brand)] font-serif italic text-[var(--m-brand-ink)] ${square ? "rounded-[var(--m-r-xs)]" : "rounded-full"}`}
      style={{ width: size, height: size, fontSize: size * 0.5 }}
    >
      {(name.trim()[0] ?? "·").toUpperCase()}
    </span>
  );
}

/* Where a picture or video can be taken off the post, from the picture itself: set by the editor, not drawn by a
   network, so every preview shows it the same way. */
export const RemoveMedia = createContext<((url: string) => void) | undefined>(undefined);

export function MediaBlock({ item, ratio = "aspect-[16/10]", className = "" }: { item: Attached; ratio?: string; className?: string }) {
  const remove = useContext(RemoveMedia);
  return (
    <div data-media-item={item.kind} className={`group/media relative overflow-hidden bg-surface-2 ${ratio} ${className}`}>
      {remove && (
        <button
          type="button"
          onClick={() => remove(item.url)}
          aria-label={`Remove ${item.kind}`}
          className="absolute right-2 top-2 z-10 grid size-7 place-items-center rounded-full bg-black/55 text-[15px] leading-none text-white opacity-0 transition-opacity hover:bg-black/75 focus-visible:opacity-100 group-hover/media:opacity-100"
        >
          ×
        </button>
      )}
      {item.kind === "video"
        ? <video src={item.src ?? item.url} muted preload="metadata" aria-label={item.alt || "Video"} className="size-full object-cover" />
        : <img src={item.src ?? item.url} alt={item.alt ?? ""} className="size-full object-cover" />}
      {item.kind === "video" && <span aria-hidden className="absolute inset-0 grid place-items-center text-white/90"><span className="grid size-12 place-items-center rounded-full bg-black/45"><PlayIcon size={22} /></span></span>}
      {item.alt && <span className="absolute bottom-2 right-2 rounded-md bg-black/65 px-1.5 py-0.5 text-[11px] font-bold tracking-wide text-white">ALT</span>}
    </div>
  );
}

const nounOf = (rules: NetworkRules) => (rules.kinds.length === 1 ? (rules.kinds[0] === "video" ? "a video" : "a picture") : "a picture or video");

/* Where a shape needs something the post does not have: said in words, with the way to add it, never an empty frame. */
function NeedNote({ need, rules, onAttach, className = "" }: { need: { message: string; attach: boolean }; rules: NetworkRules; onAttach?(): void; className?: string }) {
  return (
    <div data-need className={`rounded-xl border border-dashed border-line-strong px-4 py-6 text-center text-[14px] leading-5 text-ink-2 ${className}`}>
      <p>{need.message}</p>
      {need.attach && onAttach && (
        <button type="button" onClick={onAttach} className="mt-3 inline-flex items-center gap-2 rounded-lg bg-surface-2 px-3 py-1.5 text-sm text-ink hover:bg-[var(--m-press)]">
          <ImageIcon size={15} />
          Add {nounOf(rules)}
        </button>
      )}
    </div>
  );
}

/* Where a network that needs a picture or video has none yet: the way to add one. */
function MediaSlot({ rules, onAttach, ratio }: { rules: NetworkRules; onAttach?(): void; ratio: string }) {
  const noun = nounOf(rules);
  return (
    <button type="button" onClick={onAttach} disabled={!onAttach} title={onAttach ? undefined : "The picture can't be changed here"} className={`flex w-full items-center justify-center gap-2 rounded-xl border border-dashed border-line-strong text-sm text-ink-2 hover:text-ink ${ratio}`}>
      <ImageIcon size={16} />
      Add {noun}
    </button>
  );
}

function LinkCard({ link, title }: { link: string; title?: string }) {
  return (
    <div data-link-card className="overflow-hidden rounded-xl border border-line bg-surface-2/60 px-3 py-2.5">
      <p className="truncate text-[14px] font-medium text-ink">{title || bare(link)}</p>
      <p className="truncate text-[13px] text-ink-3">{host(link)}</p>
    </div>
  );
}

/* The large card a network draws from a link. The picture on it comes from the page itself. */
function BigLinkCard({ link }: { link: string }) {
  return (
    <div data-link-card className="overflow-hidden rounded-2xl border border-line">
      <div aria-hidden className="flex aspect-[1.91/1] flex-col items-center justify-center gap-2 bg-surface-2 text-[13px] text-ink-3">
        <LinkGlyph size={26} />
        The page’s own picture
      </div>
      <div className="px-3 py-2.5">
        <p className="truncate text-[13px] text-ink-3">{host(link)}</p>
        <p className="truncate text-[15px] font-medium text-ink">{bare(link)}</p>
      </div>
    </div>
  );
}

/* A link sent as words, where the network draws no card from it. */
const LinkLine = ({ link }: { link: string }) => <p className="break-all text-[var(--post-link)]">{bare(link)}</p>;

/* A whole phone screen: a Reel, a Short, a Story or a TikTok, with the words over the video. */
function Upright({ item, account, children, label }: { item: Attached; account: PreviewProps["account"]; children: ReactNode; label?: string }) {
  return (
    <div data-upright className="mx-auto w-full max-w-[300px]">
      <div className="relative overflow-hidden rounded-2xl bg-black">
        <MediaBlock item={item} ratio="aspect-[9/16]" />
        {label && <p className="absolute left-3 top-3 text-[15px] font-semibold text-white drop-shadow">{label}</p>}
        <div aria-hidden data-actions className="absolute bottom-28 right-2.5 flex flex-col items-center gap-4 text-white drop-shadow">
          <HeartGlyph size={24} /><CommentGlyph size={24} /><SendIcon size={24} />
        </div>
        <div className="absolute inset-x-0 bottom-0 bg-gradient-to-t from-black/80 to-transparent p-3 pr-12 text-[14px] leading-5 text-white [&_*:not(textarea)]:!text-white [&_textarea]:!caret-white">
          <p className="mb-1.5 flex items-center gap-2 font-semibold"><Avatar name={account.name} size={24} />{handleOf(account) || account.name}</p>
          {children}
        </div>
      </div>
    </div>
  );
}

const Row = ({ children, className = "" }: { children: ReactNode; className?: string }) => (
  <div aria-hidden data-actions className={`flex items-center justify-between text-ink-3 ${className}`}>{children}</div>
);

function TitleField({ title, rules, onTitle }: { title: string; rules: NetworkRules; onTitle?(t: string): void }) {
  if (!rules.titleMax) return null;
  const over = title.trim().length > rules.titleMax;
  return (
    <label className="block">
      <span className="sr-only">{rules.name} title</span>
      <input
        value={title}
        readOnly={!onTitle}
        placeholder="Add a title"
        onChange={(e) => onTitle?.(e.target.value)}
        onKeyDown={(e) => { if (e.key === "Enter") e.currentTarget.blur(); }}
        className="w-full border-0 bg-transparent p-0 text-[17px] font-semibold leading-6 text-ink outline-none placeholder:text-ink-3"
      />
      <span data-title-count className={`text-xs ${over ? "text-fail" : "text-ink-3"}`}>{title.trim().length} / {rules.titleMax}</span>
    </label>
  );
}

/* The card under a post's picture, where the linked page's title is known. */
function TitledLink({ link, title, className }: { link: string; title: string; className: string }) {
  return (
    <div data-link-card className={`border-line bg-surface-2/60 px-4 py-2.5 ${className}`}>
      <p className="truncate text-[15px] font-semibold text-ink">{title}</p>
      <p className="truncate text-[13px] text-ink-3">{host(link)}</p>
    </div>
  );
}

/* When the post on screen went out. Not set for one still to go, which reads as posted now. */
export const PostedAt = createContext<string | undefined>(undefined);
function PostedTime({ unsent = "now" }: { unsent?: string }) {
  return <>{useContext(PostedAt) ?? unsent}</>;
}

const XPreview: PreviewComponent = ({ account, body, link, linkTitle, media, extra, rules, format, need }) => {
  const card = format === "linkcard" && !need && !media[0];
  return (
    <div className="flex gap-3">
      <Avatar name={account.name} size={44} />
      <div className="min-w-0 flex-1 text-[17.5px] leading-[26px]">
        <p className="flex items-baseline gap-1.5 whitespace-nowrap text-[17px] leading-6">
          <span className="font-semibold text-ink">{account.name}</span>
          <span className="min-w-0 truncate text-ink-3">{handleOf(account)} · <PostedTime /></span>
        </p>
        <div className="mt-0.5">{body}</div>
        {link && !card && !linkTitle && <LinkLine link={link} />}
        {card && <div className="mt-3"><BigLinkCard link={link} /></div>}
        {media[0] && !card && <MediaBlock item={media[0]} ratio="aspect-video" className="mt-3 rounded-2xl" />}
        {link && !card && linkTitle && <TitledLink link={link} title={linkTitle} className="mt-2 rounded-2xl border" />}
        {extra && <div className="mt-3">{extra}</div>}
        <div aria-hidden data-actions className="mt-3 flex text-ink-3 [&>*]:max-w-[100px] [&>*]:flex-1"><span><CommentGlyph size={18} /></span><span><RepostGlyph size={18} /></span><span><HeartGlyph size={18} /></span><span><ViewsGlyph size={18} /></span><span><ShareGlyph size={18} /></span></div>
        {need && <NeedNote need={need} rules={rules} className="mt-3" />}
      </div>
    </div>
  );
};

const BlueskyPreview: PreviewComponent = ({ account, body, link, linkTitle, media, extra, rules, need }) => (
  <div className="flex gap-3">
    <Avatar name={account.name} size={44} />
    <div className="min-w-0 flex-1 text-[17px] leading-6">
      <p className="flex items-baseline gap-1.5 whitespace-nowrap text-[15px]">
        <span className="font-semibold text-ink">{account.name}</span>
        <span className="min-w-0 truncate text-ink-3">{handleOf(account)} · <PostedTime /></span>
      </p>
      <div className="mt-0.5">{body}</div>
      {link && !linkTitle && <LinkLine link={link} />}
      {media[0] && <MediaBlock item={media[0]} className="mt-3 rounded-2xl" />}
      {link && linkTitle && <TitledLink link={link} title={linkTitle} className="mt-2 rounded-2xl border" />}
      {extra && <div className="mt-3">{extra}</div>}
      <Row className="mt-3 pr-8"><CommentGlyph size={18} /><RepostGlyph size={18} /><HeartGlyph size={18} /><ShareGlyph size={18} /></Row>
      {need && <NeedNote need={need} rules={rules} className="mt-3" />}
    </div>
  </div>
);

const LinkedInPreview: PreviewComponent = ({ account, body, link, linkTitle, media, extra }) => (
  <div>
    <div className="flex gap-3">
      <Avatar name={account.name} size={48} square />
      <div className="leading-[19px]">
        <p className="text-[15px] font-semibold text-ink">{account.name}</p>
        {account.followers !== undefined && <p className="text-[13px] text-ink-3">{account.followers.toLocaleString("en-US")} followers</p>}
        <p className="text-[13px] text-ink-3"><PostedTime unsent="Now" /></p>
      </div>
    </div>
    <div className="mt-3 text-[16px] leading-6">{body}{link && !linkTitle && <LinkLine link={link} />}</div>
    {media[0] && <MediaBlock item={media[0]} ratio="aspect-[1.91/1]" className="mt-4 -mx-6" />}
    {link && linkTitle && <TitledLink link={link} title={linkTitle} className={`-mx-6 border-y !px-6 ${media[0] ? "" : "mt-4"}`} />}
    {extra && <div className="mt-4 -mx-6 [&_img]:rounded-none [&_[data-tile]]:rounded-none">{extra}</div>}
    <Row className="mt-4 border-t border-line pt-3 text-[14px] font-medium [&>span]:flex [&>span]:items-center [&>span]:gap-2">
      <span><LikeGlyph size={18} />Like</span><span><CommentGlyph size={18} />Comment</span><span><RepostGlyph size={18} />Repost</span><span><SendIcon size={18} />Send</span>
    </Row>
  </div>
);

const InstagramPreview: PreviewComponent = ({ account, body, media, rules, onAttach, format, need }) => {
  const name = handleOf(account).replace(/^@/, "") || account.name;
  if (!need && media[0] && (format === "reel" || format === "story")) {
    return <Upright item={media[0]} account={account} label={format === "reel" ? "Reels" : undefined}>{body}</Upright>;
  }
  const ratio = format === "portrait" ? "aspect-[4/5]" : "aspect-square";
  return (
    <div className="mx-auto w-full max-w-[470px]">
      <div className="flex items-center gap-3">
        <Avatar name={account.name} size={36} />
        <p className="text-[15px] font-semibold text-ink">{name}</p>
      </div>
      <div className="mt-3 overflow-hidden rounded-xl">
        {need ? <NeedNote need={need} rules={rules} onAttach={onAttach} />
          : media[0] ? <MediaBlock item={media[0]} ratio={ratio} /> : <MediaSlot rules={rules} onAttach={onAttach} ratio={ratio} />}
      </div>
      <Row className="mt-3"><span className="flex gap-4"><HeartGlyph size={22} /><CommentGlyph size={22} /><SendIcon size={22} /></span><BookmarkGlyph size={22} /></Row>
      <div className="mt-2 text-[15px] leading-[22px]">
        <span className="mr-1.5 font-semibold text-ink">{name}</span>
        <span className="inline">{body}</span>
      </div>
    </div>
  );
};

const FacebookPreview: PreviewComponent = ({ account, body, link, media, rules, onAttach, format, need }) => (
  <div>
    <div className="flex gap-3">
      <Avatar name={account.name} size={40} />
      <div className="leading-[19px]">
        <p className="text-[15px] font-semibold text-ink">{account.name}</p>
        <p className="text-[13px] text-ink-3"><PostedTime unsent="Just now" /></p>
      </div>
    </div>
    <div className="mt-3 text-[16px] leading-6">{body}</div>
    {need ? <NeedNote need={need} rules={rules} className="mt-3" />
      : format === "linkshare" ? <div className="mt-3 -mx-6 [&>[data-link-card]]:rounded-none [&>[data-link-card]]:border-x-0"><BigLinkCard link={link} /></div>
        : media[0] ? <MediaBlock item={media[0]} className="mt-3 -mx-6" />
          : link ? <div className="mt-3"><LinkCard link={link} /></div>
            : <div className="mt-3"><MediaSlot rules={rules} onAttach={onAttach} ratio="aspect-[16/7]" /></div>}
    <Row className="mt-3 border-t border-line pt-3 text-[14px] font-medium [&>span]:flex [&>span]:items-center [&>span]:gap-2">
      <span><LikeGlyph size={18} />Like</span><span><CommentGlyph size={18} />Comment</span><span><ShareGlyph size={18} />Share</span>
    </Row>
  </div>
);

const YouTubePreview: PreviewComponent = ({ account, body, media, rules, title, onTitle, onAttach, format, need }) => {
  if (!need && media[0] && format === "short") {
    return (
      <Upright item={media[0]} account={account} label="Shorts">
        <TitleField title={title} rules={rules} onTitle={onTitle} />
        <div className="mt-1">{body}</div>
      </Upright>
    );
  }
  return (
    <div>
      <div className="overflow-hidden rounded-xl">
        {need ? <NeedNote need={need} rules={rules} onAttach={onAttach} />
          : media[0] ? <MediaBlock item={media[0]} ratio="aspect-video" /> : <MediaSlot rules={rules} onAttach={onAttach} ratio="aspect-video" />}
      </div>
      <div className="mt-3"><TitleField title={title} rules={rules} onTitle={onTitle} /></div>
      <div className="mt-2 flex items-center gap-2 text-[13px] text-ink-3"><Avatar name={account.name} size={24} />{account.name}</div>
      <div className="mt-3 rounded-xl bg-surface-2 p-3 text-[14px] leading-5">{body}</div>
    </div>
  );
};

const TikTokPreview: PreviewComponent = ({ account, body, media, rules, onAttach, need }) => (
  !need && media[0] ? <Upright item={media[0]} account={account}>{body}</Upright> : (
    <div className="mx-auto w-full max-w-[360px]">
      {need ? <NeedNote need={need} rules={rules} onAttach={onAttach} /> : <MediaSlot rules={rules} onAttach={onAttach} ratio="aspect-[16/10]" />}
      <div className="mt-3 flex gap-2 text-[14px] leading-5">
        <Avatar name={account.name} size={32} />
        <div className="min-w-0 flex-1">
          <p className="font-semibold text-ink">{handleOf(account) || account.name}</p>
          {body}
        </div>
      </div>
    </div>
  )
);

/* Any other network, from what the engine says it takes. */
const GenericPreview: PreviewComponent = ({ account, body, link, media, rules, title, onTitle, onAttach, extra }) => (
  <div>
    <div className="flex items-center gap-3">
      <Avatar name={account.name} size={40} />
      <div className="leading-[19px]">
        <p className="text-[15px] font-semibold text-ink">{account.name}</p>
        <p className="text-[13px] text-ink-3">{rules.name} · <PostedTime /></p>
      </div>
    </div>
    {rules.titleMax > 0 && <div className="mt-3"><TitleField title={title} rules={rules} onTitle={onTitle} /></div>}
    <div className="mt-3 text-[16px] leading-6">{body}</div>
    {rules.need !== "none" && (
      <div className="mt-3 overflow-hidden rounded-xl">
        {media[0] ? <MediaBlock item={media[0]} /> : <MediaSlot rules={rules} onAttach={onAttach} ratio="aspect-[16/10]" />}
      </div>
    )}
    {extra && <div className="mt-3">{extra}</div>}
    {link && !media[0] && <div className="mt-3"><LinkCard link={link} /></div>}
  </div>
);

const REGISTRY: Record<string, PreviewComponent> = {
  x: XPreview, bluesky: BlueskyPreview, linkedin: LinkedInPreview,
  instagram: InstagramPreview, facebook: FacebookPreview, youtube: YouTubePreview, tiktok: TikTokPreview,
};

/* Adds or replaces a network's preview. */
export function registerPreview(platform: string, component: PreviewComponent): void {
  REGISTRY[platform] = component;
}

export const previewFor = (platform: string): PreviewComponent => REGISTRY[platform] ?? GenericPreview;
export const hasPreview = (platform: string): boolean => platform in REGISTRY;

/* A network's small mark, with a coloured dot beside its name for the tabs. */
export function NetworkMark({ platform, size = 16 }: { platform: string; size?: number }) {
  return <PlatformMark platform={platform as Platform} size={size} />;
}
