/**
 * PS fork (#343): a gateway request URL without its query string or
 * fragment (`origin + pathname`).
 *
 * Provider handlers read object ids (files, batches, fine-tuning jobs) by
 * splitting the request URL on `/`. On the full URL a query string such
 * as `?x=/<another id>/y` would move the id they read away from the one
 * in the path, which is the one the gateway checked (virtual key object
 * isolation, middlewares/psVirtualKeys/objects.ts). Ids are read from
 * this instead.
 */
export function requestPath(url: string): string {
  try {
    const u = new URL(url);
    return `${u.origin}${u.pathname}`;
  } catch {
    return url.split(/[?#]/)[0];
  }
}
