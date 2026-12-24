/* Dev-only (shots/media-composer-shots.mjs): Media's sidebar beside the post editor over a made-up coffee roaster,
   for setting the editor beside its approved renders. ?theme=light|dark  &scene=review|tweak|ask|new|change|menu|video|some|one */

import { createRoot } from "react-dom/client";
import { seedDemoEmail } from "../demo/mediaEmail";
import { applyTheme } from "../src/components/ThemeToggle";
import { MediaSidebar } from "../src/media";
import { BLEND_PICTURE } from "../src/media/art";
import { Composer } from "../src/media/composer/Composer";
import { Byline } from "../src/media/composer/chrome";
import { Starters } from "../src/media/composer/Starters";
import type { AccountOption, PostDoc } from "../src/media/composer/doc";
import type { Attached } from "../src/media/composer/rules";
import { FakeDaemon } from "../src/test/fakeDaemon";
import "../src/styles.css";

const params = new URLSearchParams(location.search);
applyTheme(params.get("theme") === "light" ? "light" : "dark");
const scene = params.get("scene") ?? "review";
const daemon = new FakeDaemon();
daemon.mediaOn = true;
seedDemoEmail(daemon);
const FULL = "Winter Blend is back on Thursday. Dark chocolate, roasted hazelnut and a little orange peel. We roast it in small batches, so it's here until it's gone. #WinterBlend";
const LONG = "Winter Blend is back on Thursday. Dark chocolate, roasted hazelnut and a little orange peel. We roast it in small batches, so it's here until it's gone. Order by Wednesday and it ships free anywhere in the UK, with thanks to @nightjarcollective for the label art. #WinterBlend";
// the approved renders post the picture on all three networks, so these shots do too
daemon.mediaNetworks = Object.fromEntries(["x", "bluesky", "linkedin"].map((id) => [id, { need: "optional", kinds: ["image"], maxItems: 4 }]));
daemon.mediaAsk = (text) => text
  .replace("Dark chocolate,", "Think dark chocolate,")
  .replace("#WinterBlend", "Come and smell it at our open day on Saturday. #WinterBlend");
const client = daemon.client();
// the starters under a new post are the roaster's own: a blog post, an event page and a product update
const base = { visibility: "public" as const, rule: "Quote freely" };
client.mediaSources = (async () => ({
  suggestions: [], neverUsed: [],
  sources: [
    { id: "blog", name: "Winter Blend is back", detail: "Your blog post, fernhill.coffee", kind: "site" as const, ...base },
    { id: "event", name: "Cupping night, 18 December", detail: "Your event page", kind: "feed" as const, ...base },
    { id: "update", name: "Gift boxes are in", detail: "Your product update", kind: "feed" as const, ...base },
  ],
})) as typeof client.mediaSources;

const PICTURE: Attached = { kind: "image", url: BLEND_PICTURE, width: 1200, height: 630, seconds: 0 };
// a made-up upright clip with no bytes behind it: the style below draws the roaster's picture as its frame
const CLIP: Attached = { kind: "video", url: "data:video/mp4,", width: 1080, height: 1920, seconds: 34 };
document.head.appendChild(document.createElement("style")).textContent = `video { background: url("${BLEND_PICTURE}") 27% center / cover }`;

const accounts: AccountOption[] = [
  { id: "x", platform: "x", handle: "@fernhillcoffee", name: "Fernhill Coffee" },
  { id: "bluesky", platform: "bluesky", handle: "@fernhill.bsky.social", name: "Fernhill Coffee" },
  { id: "linkedin", platform: "linkedin", handle: "Fernhill Coffee", name: "Fernhill Coffee" },
  { id: "instagram", platform: "instagram", handle: "@fernhill.coffee", name: "Fernhill Coffee" },
  { id: "facebook", platform: "facebook", handle: "Fernhill Coffee", name: "Fernhill Coffee" },
  { id: "youtube", platform: "youtube", handle: "@fernhillcoffee", name: "Fernhill Coffee" },
  { id: "tiktok", platform: "tiktok", handle: "@fernhill.coffee", name: "Fernhill Coffee" },
];
const target = (platform: AccountOption["platform"]) => ({ platform, on: true, accountId: platform, handle: accounts.find((a) => a.platform === platform)!.handle, name: "Fernhill Coffee", followers: 4812, date: "2026-12-16", time: "09:00" });
const doc = (text: string, more: Partial<PostDoc> = {}): PostDoc => ({
  text, link: "https://fernhill.coffee/winter-blend", edits: {}, media: [PICTURE], title: "", thread: [],
  targets: (["x", "bluesky", "linkedin", "instagram", "facebook"] as const).map(target), ...more,
});

const empty = scene === "new";
// in the tweak scene Bluesky has its own, shorter words, so only X is over
const initial = empty ? doc("", { link: "", media: [] })
  : scene === "tweak" ? doc(LONG, { edits: { bluesky: FULL } })
  : scene === "video" ? doc("Winter Blend, fresh out of the roaster. Back on Thursday. #WinterBlend", { link: "", media: [CLIP], title: "Roasting the Winter Blend", targets: (["youtube", "tiktok"] as const).map(target) })
  // a link and no picture: what a link card is drawn from
  : scene === "linkonly" ? doc(FULL, { media: [] })
  : doc(FULL);
// "some" and "one": only three networks or one connected, so the rest are offered to add
const few = scene === "some" ? 3 : scene === "one" ? 1 : 0;
const connected = few ? accounts.slice(0, few) : accounts;
const some = few ? { targets: initial.targets.slice(0, few) } : {};

function Shell() {
  return (
    <div style={{ display: "flex", width: "100vw", height: "100vh" }} className="bg-canvas text-ink">
      <MediaSidebar view={empty ? "drafts" : "today"} draftCount={3} onView={() => {}} onDev={() => {}} />
      <main data-media-root className="flex min-w-0 flex-1 flex-col">
        <Composer
          client={client}
          doc={{ ...initial, ...some }}
          accounts={connected}
          onAccounts={() => {}}
          brand="Fernhill Coffee"
          mode={empty ? "schedule" : "approve"}
          backLabel={empty ? "Drafts" : "Today"}
          onBack={() => {}}
          byline={empty ? undefined : <Byline from="your blog post" />}
          onSave={async () => {}}
          onDraftEmail={async (doc, account) => {
            const post = await client.saveMediaCalendarDraft({
              text: doc.text, link: doc.link, date: "2026-12-16", status: "draft", slots: [],
            });
            if (post.revision === undefined) throw new Error("The post could not be saved.");
            return client.draftMediaEmailVersion("post", account, post.id, post.revision);
          }}
          onPrimary={async () => {}}
          starters={(fill) => <Starters client={client} onDraft={fill} />}
          skipLabel={empty ? "Discard" : "Skip"}
          onSkip={() => {}}
          menu={{ onDuplicate: () => {}, onDelete: empty ? undefined : () => {} }}
        />
      </main>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<Shell />);
document.documentElement.dataset.ready = "1";
