import type { CSSProperties, ReactNode } from "react";
import { useAppTheme } from "../../components/useAppTheme";
import { X_PATH } from "../parts";
import type { Platform } from "../types";
import facebook from "./brand/facebook-white.png";
import instagram from "./brand/instagram.png";
import linkedin from "./brand/linkedin-sign-in.png";
import tiktokBlack from "./brand/tiktok-button-black.svg?raw";
import tiktokWhite from "./brand/tiktok-button-white.svg?raw";
import youtube from "./brand/youtube.svg";

function tiktokGlyph(asset: string) {
  // The glyph is the even-odd path in the supplied full-button SVG.
  const [, path, fill] = asset.match(/<path fill-rule="evenodd" clip-rule="evenodd" d="([^"]+)" fill="([^"]+)"\/>/)!;
  return (
    <svg aria-hidden="true" width={22} height={22} viewBox="10 10 24 24">
      <path fillRule="evenodd" clipRule="evenodd" d={path} fill={fill} />
    </svg>
  );
}

const outlined: CSSProperties = { backgroundColor: "#fff", color: "#1f1f1f", border: "1px solid #747775" };
const NETWORK_BUTTONS: Record<Platform, {
  label: string;
  style?: CSSProperties;
  darkStyle?: CSSProperties;
  logo?: ReactNode;
  darkLogo?: ReactNode;
  artwork?: string;
}> = {
  x: {
    label: "Sign in with X",
    style: { backgroundColor: "#000", color: "#fff" },
    darkStyle: { backgroundColor: "#fff", color: "#0f1419" },
    logo: <svg aria-hidden="true" width={17} height={17} viewBox="0 0 24 24"><path d={X_PATH} fill="currentColor" /></svg>,
  },
  bluesky: {
    label: "Continue with Bluesky",
    style: { backgroundColor: "#0560FF", color: "#fff" },
  },
  linkedin: {
    label: "Sign in with LinkedIn",
    artwork: linkedin,
  },
  facebook: {
    label: "Continue with Facebook",
    style: { backgroundColor: "#1877F2", color: "#fff" },
    logo: <img src={facebook} alt="" width={20} height={20} />,
  },
  instagram: {
    label: "Continue with Instagram",
    style: outlined,
    logo: <img src={instagram} alt="" width={20} height={20} />,
  },
  youtube: {
    label: "Continue with YouTube",
    style: outlined,
    logo: <img src={youtube} alt="" width={26} height={18} />,
  },
  tiktok: {
    label: "Continue with TikTok",
    style: { backgroundColor: "#121212", color: "#fff" },
    darkStyle: { backgroundColor: "#fff", color: "#161823" },
    logo: tiktokGlyph(tiktokBlack),
    darkLogo: tiktokGlyph(tiktokWhite),
  },
};

const BUTTON = "inline-flex shrink-0 items-center justify-center focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-branch disabled:cursor-not-allowed";
const WITH_LABEL = "gap-[10px] whitespace-nowrap rounded-[8px] font-semibold";

export function NetworkButton({ platform, compact, disabled, onClick }: {
  platform: Platform;
  compact?: boolean;
  disabled?: boolean;
  onClick(): void;
}) {
  const theme = useAppTheme();
  const { label, style, darkStyle, logo, darkLogo, artwork } = NETWORK_BUTTONS[platform];
  if (artwork) {
    return (
      <button type="button" className={BUTTON} disabled={disabled} onClick={onClick}>
        <img src={artwork} alt={label} width={215} height={41} />
      </button>
    );
  }

  const size = compact ? "h-[36px] w-[214px] text-[13.5px]" : "h-[40px] w-[236px] text-[14.5px]";
  return (
    <button type="button" className={`${BUTTON} ${WITH_LABEL} ${size}`}
      style={theme === "dark" ? darkStyle ?? style : style} disabled={disabled} onClick={onClick}>
      {theme === "dark" ? darkLogo ?? logo : logo}
      {label}
    </button>
  );
}
