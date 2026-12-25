export const PRESENCE_TTL = 30_000;
export const PEER_COLOURS = ["--ink-2", "--group-3", "--group-1", "--group-5", "--group-6", "--ink", "--group-8", "--group-9", "--group-10"] as const;
export const peerClass = (name: string) => `loro-peer-${[...name].reduce((h, c) => (h * 31 + c.codePointAt(0)!) >>> 0, 7) % PEER_COLOURS.length}`;
