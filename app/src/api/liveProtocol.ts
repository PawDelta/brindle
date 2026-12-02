/* The live channel's close code when the daemon replaced the doc's text with the server relay's:
   whatever was loaded is gone, so open the channel again (pro/live_docs.py RELOAD). Its own
   module, so the doc reader loads without the daemon's client; api/client.ts re-exports it. */
export const LIVE_RELOAD = 4205;
