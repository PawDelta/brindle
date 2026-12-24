/** Let the daemon choose the Media store while it keeps the session in the keychain. */
export function mediaServerUrl(url: string): string {
  const target = new URL(url);
  const path = target.pathname;
  if (path.startsWith("/v1/media/") &&
      path !== "/v1/media/server/session" &&
      path !== "/v1/media/release-link" && !path.startsWith("/v1/media/release-link/")) {
    target.searchParams.set("_media_source", "server-if-connected");
    return target.href;
  }
  return url;
}
