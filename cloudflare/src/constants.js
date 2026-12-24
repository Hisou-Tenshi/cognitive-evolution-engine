/**
 * Worker protocol constants shared by the entrypoint and its pure-Node tests.
 *
 * These live outside `index.js` because Cloudflare Workers treats every named export of the
 * entrypoint module as a callable handler. Exporting a string or number there passes Node's
 * unit tests but prevents the isolated workerd runtime from starting.
 */

export const SESSION_COOKIE = 'cee_session';
export const STATE_COOKIE = 'cee_oauth_state';
export const SESSION_TTL_SECONDS = 7 * 24 * 60 * 60; // 7 days
export const STATE_TTL_SECONDS = 10 * 60; // 10 minutes
export const MAX_FEEDBACK_BYTES = 16 * 1024;
export const MAX_DISPATCH_BYTES = 4 * 1024;
