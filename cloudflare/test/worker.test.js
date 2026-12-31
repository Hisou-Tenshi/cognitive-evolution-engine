/**
 * Unit tests for cee-horizons-feedback.
 *
 * Run with: node --test    (from cloudflare/, Node >= 22.14, no wrangler dev / network needed)
 *
 * globalThis.fetch is replaced by a scripted mock per test. All other Web APIs used by the Worker
 * (crypto.subtle, Request, Response, Headers, URL, AbortSignal, TextEncoder, atob/btoa) are the
 * real ones provided by Node 22, so the tests exercise the same code paths as the Workers runtime.
 */
import test from 'node:test';
import assert from 'node:assert/strict';

import worker, * as workerModule from '../src/index.js';
import {
  SESSION_COOKIE,
  STATE_COOKIE,
  SESSION_TTL_SECONDS,
  STATE_TTL_SECONDS,
  MAX_FEEDBACK_BYTES,
} from '../src/constants.js';
import {
  parseSiteOrigins,
  getConfig,
  parseCookies,
  hmacSign,
  hmacVerify,
  createSessionToken,
  verifySessionToken,
  createStateToken,
  verifyStateToken,
  generateState,
  safeReturnTo,
  dispatchRepositoryEvent,
  validateFeedbackSubmission,
  validateManualDispatchPayload,
  handleFetch,
  handleScheduled,
} from '../src/index.js';

test('entrypoint exports only callable handlers (Cloudflare rejects exported constants at startup)', () => {
  for (const [name, value] of Object.entries(workerModule)) {
    if (name === 'default') continue;
    assert.equal(typeof value, 'function', `entrypoint export ${name} must be callable`);
  }
  assert.equal(typeof worker.fetch, 'function');
  assert.equal(typeof worker.scheduled, 'function');
});

/* -------------------------------------------------------------------------- */
/* Fixtures and helpers                                                       */
/* -------------------------------------------------------------------------- */

const SITE_A = 'https://hisoutenshi.uk';
const SITE_B = 'https://hisou-tenshi.github.io';
const OWNER = 'Hisou-Tenshi';
const WORKER_ORIGIN = 'https://cee-horizons-feedback.example.workers.dev';
const REPO = 'Hisou-Tenshi/cognitive-evolution-engine';
const DISPATCH_URL = `https://api.github.com/repos/${REPO}/dispatches`;
const SECRET = 'unit-test-session-secret-0123456789-abcdefghijklmnopqrstuvwxyz';
const DISPATCH_TOKEN = 'ghp_unit_test_dispatch_token_do_not_leak';
const OAUTH_CLIENT_SECRET = 'unit_oauth_client_secret_value_do_not_leak';
const OAUTH_ACCESS_TOKEN = 'gho_unit_access_token_do_not_leak';
const OAUTH_CODE = 'unit_oauth_code_do_not_leak';

const env = {
  GITHUB_REPO: REPO,
  ALLOWED_GITHUB_LOGIN: OWNER,
  SITE_ORIGINS: `${SITE_A},${SITE_B}`,
  GITHUB_DISPATCH_TOKEN: DISPATCH_TOKEN,
  GITHUB_OAUTH_CLIENT_ID: 'Iv1.unitclientid',
  GITHUB_OAUTH_CLIENT_SECRET: OAUTH_CLIENT_SECRET,
  SESSION_SECRET: SECRET,
};

const OWNER_USER = { login: OWNER, avatar_url: 'https://avatars.githubusercontent.com/u/97383295?v=4', id: 97383295 };

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

function installFetch(t, handler) {
  const calls = [];
  const original = globalThis.fetch;
  globalThis.fetch = async (input, init = {}) => {
    const url = typeof input === 'string' ? input : input && input.url ? input.url : String(input);
    const call = {
      url,
      method: init.method || 'GET',
      headers: new Headers(init.headers || {}),
      body: init.body == null ? undefined : String(init.body),
      init,
    };
    calls.push(call);
    return handler(call, calls.length - 1);
  };
  t.after(() => {
    globalThis.fetch = original;
  });
  return calls;
}

function captureLogs(t) {
  const captured = { log: [], warn: [], error: [] };
  const original = { log: console.log, warn: console.warn, error: console.error };
  for (const level of ['log', 'warn', 'error']) {
    console[level] = (...args) => {
      captured[level].push(args.map((value) => String(value)).join(' '));
    };
  }
  t.after(() => {
    console.log = original.log;
    console.warn = original.warn;
    console.error = original.error;
  });
  return captured;
}

function githubHandler(options = {}) {
  const {
    user = OWNER_USER,
    tokenBody = { access_token: OAUTH_ACCESS_TOKEN, token_type: 'bearer', scope: 'read:user' },
    tokenStatus = 200,
    userStatus = 200,
    dispatchStatus = 204,
  } = options;
  return (call) => {
    if (call.url === 'https://github.com/login/oauth/access_token') {
      return jsonResponse(tokenBody, tokenStatus);
    }
    if (call.url === 'https://api.github.com/user') {
      return jsonResponse(user, userStatus);
    }
    if (call.url === DISPATCH_URL) {
      return new Response(null, { status: dispatchStatus });
    }
    throw new Error(`unexpected fetch: ${call.url}`);
  };
}

function setCookieList(response) {
  const headers = response.headers;
  if (typeof headers.getSetCookie === 'function') return headers.getSetCookie();
  const single = headers.get('set-cookie');
  return single ? [single] : [];
}

function findSetCookie(response, name) {
  return setCookieList(response).find((cookie) => cookie.startsWith(`${name}=`));
}

function cookiePair(setCookie) {
  assert.ok(setCookie, 'expected Set-Cookie header to be present');
  return setCookie.split(';')[0];
}

function assertCookieAttributes(setCookie, { path, maxAge } = {}) {
  const parts = setCookie.split(';').map((part) => part.trim());
  const attrs = new Map(parts.slice(1).map((part) => {
    const idx = part.indexOf('=');
    return idx < 0 ? [part.toLowerCase(), true] : [part.slice(0, idx).toLowerCase(), part.slice(idx + 1)];
  }));
  assert.equal(attrs.get('httponly'), true, 'HttpOnly missing');
  assert.equal(attrs.get('secure'), true, 'Secure missing');
  assert.equal(attrs.get('samesite'), 'None', 'SameSite=None missing');
  if (path !== undefined) assert.equal(attrs.get('path'), path, 'Path mismatch');
  if (maxAge !== undefined) assert.equal(attrs.get('max-age'), String(maxAge), 'Max-Age mismatch');
}

function apiRequest(path, { method = 'GET', origin, cookie, headers = {}, body } = {}) {
  const h = new Headers();
  for (const [key, value] of Object.entries(headers)) h.set(key, value);
  if (origin !== undefined && origin !== null) h.set('Origin', origin);
  if (cookie) h.set('Cookie', cookie);
  const init = { method, headers: h };
  if (body !== undefined) {
    init.body = typeof body === 'string' ? body : JSON.stringify(body);
    if (!h.has('Content-Type')) h.set('Content-Type', 'application/json');
  }
  return new Request(`${WORKER_ORIGIN}${path}`, init);
}

async function ownerCookie(login = OWNER) {
  const token = await createSessionToken(SECRET, { login, avatar_url: OWNER_USER.avatar_url });
  return `${SESSION_COOKIE}=${token}`;
}

async function beginLogin(returnTo = `${SITE_A}/cee/`, environment = env) {
  const query = returnTo === null ? '' : `?return_to=${encodeURIComponent(returnTo)}`;
  const response = await worker.fetch(new Request(`${WORKER_ORIGIN}/api/auth/login${query}`), environment);
  const location = response.headers.get('Location');
  const parsed = location ? new URL(location) : null;
  const stateCookie = findSetCookie(response, STATE_COOKIE);
  return {
    response,
    location,
    authorizeUrl: parsed,
    state: parsed ? parsed.searchParams.get('state') : null,
    stateCookie,
    stateCookiePair: stateCookie ? cookiePair(stateCookie) : null,
  };
}

function validSubmission() {
  return {
    format_version: 1,
    article_id: '20260115-what-is-a-horizon',
    exported_at: '2026-01-15T08:30:00.000Z',
    responses: [
      { question_id: 'q1', confidence_state: 'sure', selected_option_ids: ['o2'] },
      { question_id: 'q2', confidence_state: 'guessing', selected_option_ids: [] },
      { question_id: 'q3', confidence_state: 'unknown_unreadable' },
    ],
  };
}

/* -------------------------------------------------------------------------- */
/* Cron Trigger -> repository_dispatch daily-run                              */
/* -------------------------------------------------------------------------- */

test('cron: scheduled dispatches daily-run with exact payload, repo URL and GitHub headers', async (t) => {
  const logs = captureLogs(t);
  const calls = installFetch(t, () => new Response(null, { status: 204 }));
  const scheduledTime = Date.UTC(2026, 11, 25, 20, 0, 0);

  const result = await worker.scheduled({ cron: '0 20 * * *', scheduledTime }, env);

  assert.equal(calls.length, 1);
  const call = calls[0];
  assert.equal(call.url, DISPATCH_URL);
  assert.equal(call.method, 'POST');
  assert.equal(call.headers.get('Authorization'), `Bearer ${DISPATCH_TOKEN}`);
  assert.equal(call.headers.get('Accept'), 'application/vnd.github+json');
  assert.equal(call.headers.get('X-GitHub-Api-Version'), '2022-11-28');
  assert.ok(call.headers.get('User-Agent'), 'User-Agent header required by GitHub');
  assert.equal(call.headers.get('Content-Type'), 'application/json');
  assert.deepEqual(JSON.parse(call.body), {
    event_type: 'daily-run',
    client_payload: {
      source: 'cloudflare-cron',
      dry_run: false,
      live_llm: true,
      scheduled_for: '2026-12-25T20:00:00.000Z',
    },
  });
  assert.deepEqual(result, { ok: true, upstream_status: 204 });
  const logText = JSON.stringify(logs);
  assert.match(logText, /scheduled_dispatch_succeeded/);
  assert.ok(!logText.includes(DISPATCH_TOKEN), 'dispatch token must never be logged');
  assert.ok(!call.body.includes(DISPATCH_TOKEN), 'dispatch token must never be sent in the payload');
});

test('cron: scheduledTime 20:00 UTC renders the next calendar day at 04:00 Asia/Shanghai', async (t) => {
  const calls = installFetch(t, () => new Response(null, { status: 204 }));
  const scheduledTime = Date.UTC(2026, 11, 31, 20, 0, 0);

  await worker.scheduled({ cron: '0 20 * * *', scheduledTime }, env);

  const payload = JSON.parse(calls[0].body).client_payload;
  assert.equal(payload.scheduled_for, '2026-12-31T20:00:00.000Z');
  const shanghai = new Date(calls[0].body ? payload.scheduled_for : 0).toLocaleString('en-GB', {
    timeZone: 'Asia/Shanghai',
    hour12: false,
  });
  assert.equal(shanghai, '01/01/2027, 04:00:00');
});

test('cron: an ISO scheduledTime string is accepted and normalized to UTC ISO', async (t) => {
  const calls = installFetch(t, () => new Response(null, { status: 202 }));
  await worker.scheduled({ cron: '0 20 * * *', scheduledTime: '2026-12-24T20:00:00+00:00' }, env);
  assert.equal(JSON.parse(calls[0].body).client_payload.scheduled_for, '2026-12-24T20:00:00.000Z');
});

test('cron: uses GITHUB_REPO from env and defaults to Hisou-Tenshi/cognitive-evolution-engine', async (t) => {
  const calls = installFetch(t, () => new Response(null, { status: 204 }));

  await worker.scheduled({ scheduledTime: 1_800_000_000_000 }, { ...env, GITHUB_REPO: 'someone/other-repo' });
  assert.equal(calls[0].url, 'https://api.github.com/repos/someone/other-repo/dispatches');

  await worker.scheduled({ scheduledTime: 1_800_000_000_000 }, { GITHUB_DISPATCH_TOKEN: DISPATCH_TOKEN });
  assert.equal(calls[1].url, DISPATCH_URL);
  assert.equal(getConfig({}).allowedLogin, OWNER);
  assert.deepEqual(getConfig({}).siteOrigins, [SITE_A, SITE_B]);
});

test('cron: missing GITHUB_DISPATCH_TOKEN is reported as server_not_configured without any fetch', async (t) => {
  const logs = captureLogs(t);
  const calls = installFetch(t, () => {
    throw new Error('fetch must not be called');
  });

  const result = await handleScheduled({ scheduledTime: Date.UTC(2026, 0, 1, 20, 0, 0) }, { ...env, GITHUB_DISPATCH_TOKEN: '' });

  assert.equal(calls.length, 0);
  assert.deepEqual(result, { ok: false, error: 'server_not_configured' });
  assert.match(JSON.stringify(logs.error), /github_dispatch_not_configured/);
});

test('cron: upstream GitHub failure resolves gracefully, returns dispatch_failed and logs the status', async (t) => {
  const logs = captureLogs(t);
  installFetch(t, () => new Response('{"message":"Bad credentials"}', { status: 401 }));

  const result = await worker.scheduled({ cron: '0 20 * * *', scheduledTime: Date.UTC(2026, 0, 1, 20, 0, 0) }, env);

  assert.deepEqual(result, { ok: false, error: 'dispatch_failed', upstream_status: 401 });
  const errors = logs.error.join('\n');
  assert.match(errors, /github_dispatch_failed/);
  assert.match(errors, /"upstream_status":401/);
  assert.ok(!errors.includes(DISPATCH_TOKEN));
});

test('cron: network errors are caught and secrets are redacted from logs', async (t) => {
  const logs = captureLogs(t);
  installFetch(t, () => {
    throw new TypeError(`socket hang up while using ${DISPATCH_TOKEN} and ${OAUTH_CLIENT_SECRET}`);
  });

  const result = await worker.scheduled({ scheduledTime: Date.UTC(2026, 0, 1, 20, 0, 0) }, env);

  assert.deepEqual(result, { ok: false, error: 'dispatch_failed' });
  const errors = logs.error.join('\n');
  assert.match(errors, /github_dispatch_network_error/);
  assert.ok(!errors.includes(DISPATCH_TOKEN), 'dispatch token leaked into logs');
  assert.ok(!errors.includes(OAUTH_CLIENT_SECRET), 'client secret leaked into logs');
  assert.match(errors, /\[redacted\]/);
});

test('dispatchRepositoryEvent: returns server_not_configured without calling fetch when token missing', async (t) => {
  const calls = installFetch(t, () => {
    throw new Error('must not fetch');
  });
  const result = await dispatchRepositoryEvent({}, { eventType: 'daily-run', clientPayload: {} });
  assert.equal(calls.length, 0);
  assert.deepEqual(result, { ok: false, error: 'server_not_configured' });
});

/* -------------------------------------------------------------------------- */
/* OAuth: /api/auth/login                                                     */
/* -------------------------------------------------------------------------- */

test('oauth login: redirects to GitHub authorize with client_id, derived callback, state and signed state cookie', async (t) => {
  installFetch(t, () => {
    throw new Error('login must not call fetch');
  });

  const login = await beginLogin(`${SITE_B}/cee/?lang=zh`);

  assert.equal(login.response.status, 302);
  assert.equal(login.authorizeUrl.origin + login.authorizeUrl.pathname, 'https://github.com/login/oauth/authorize');
  assert.equal(login.authorizeUrl.searchParams.get('client_id'), 'Iv1.unitclientid');
  assert.equal(login.authorizeUrl.searchParams.get('redirect_uri'), `${WORKER_ORIGIN}/api/auth/callback`);
  assert.equal(login.authorizeUrl.searchParams.get('allow_signup'), 'false');
  assert.equal(login.authorizeUrl.searchParams.get('scope'), null, 'minimal OAuth scope (read:user public profile)');
  assert.match(login.state, /^[A-Za-z0-9_-]{43,}$/, 'state must be a 32-byte random base64url value');

  const stateCookie = login.stateCookie;
  assert.ok(stateCookie, 'state cookie missing');
  assertCookieAttributes(stateCookie, { path: '/api/auth', maxAge: STATE_TTL_SECONDS });
  // The state cookie is a signed, self-contained token binding state -> return_to; it is not a session.
  assert.ok(!stateCookie.startsWith(`${STATE_COOKIE}=v1.` + login.state + '.'), 'state cookie must be signed, not raw');
  const token = decodeURIComponent(cookiePair(stateCookie).slice(STATE_COOKIE.length + 1));
  const claims = await verifyStateToken(SECRET, token);
  assert.equal(claims.state, login.state);
  assert.equal(claims.returnTo, `${SITE_B}/cee/?lang=zh`);
  assert.ok(claims.exp > Math.floor(Date.now() / 1000));
  assert.ok(!login.response.headers.get('Set-Cookie').includes(SESSION_COOKIE), 'login must not set a session');
});

test('oauth login: two logins produce different random states', async (t) => {
  installFetch(t, () => {
    throw new Error('login must not call fetch');
  });
  const first = await beginLogin();
  const second = await beginLogin();
  assert.notEqual(first.state, second.state);
  assert.ok(generateState() !== generateState());
});

test('oauth login: OAUTH_REDIRECT_URI overrides the derived callback URL', async (t) => {
  installFetch(t, () => {
    throw new Error('login must not call fetch');
  });
  const login = await beginLogin(`${SITE_A}/`, { ...env, OAUTH_REDIRECT_URI: 'https://cee-api.hisoutenshi.uk/api/auth/callback' });
  assert.equal(login.authorizeUrl.searchParams.get('redirect_uri'), 'https://cee-api.hisoutenshi.uk/api/auth/callback');
});

test('oauth login: open redirects and foreign return_to values fall back to the default site origin', async (t) => {
  installFetch(t, () => {
    throw new Error('login must not call fetch');
  });
  const hostile = [
    'https://evil.example/steal',
    '//evil.example/steal',
    'https://hisoutenshi.uk.evil.example/cee/',
    'https://hisoutenshi.uk@evil.example/cee/',
    'javascript:alert(document.cookie)',
    'data:text/html,<script>alert(1)</script>',
    '/\\evil.example',
    '',
  ];
  for (const value of hostile) {
    const login = await beginLogin(value);
    const token = decodeURIComponent(cookiePair(login.stateCookie).slice(STATE_COOKIE.length + 1));
    const claims = await verifyStateToken(SECRET, token);
    assert.equal(claims.returnTo, `${SITE_A}/`, `hostile return_to ${JSON.stringify(value)} was not replaced`);
  }
});

test('oauth login: missing client id / weak or missing SESSION_SECRET redirects with auth_error and sets no state cookie', async (t) => {
  const logs = captureLogs(t);
  installFetch(t, () => {
    throw new Error('login must not call fetch');
  });

  const noClient = await beginLogin(`${SITE_A}/cee/`, { ...env, GITHUB_OAUTH_CLIENT_ID: '' });
  assert.equal(noClient.response.status, 302);
  assert.equal(new URL(noClient.location).searchParams.get('auth_error'), 'server_not_configured');
  assert.ok(new URL(noClient.location).toString().startsWith(`${SITE_A}/cee/?`));
  assert.equal(noClient.stateCookie, undefined);

  const weakSecret = await beginLogin(`${SITE_A}/cee/`, { ...env, SESSION_SECRET: 'too-short' });
  assert.equal(new URL(weakSecret.location).searchParams.get('auth_error'), 'server_not_configured');
  assert.equal(weakSecret.stateCookie, undefined);
  assert.equal(logs.log.length, 0, 'login should not log the happy path');
  assert.match(JSON.stringify(logs.error), /oauth_login_not_configured/);
  assert.ok(!JSON.stringify(logs).includes('too-short'));
});

/* -------------------------------------------------------------------------- */
/* OAuth: /api/auth/callback                                                  */
/* -------------------------------------------------------------------------- */

test('oauth callback: owner allow path exchanges code, fetches user, sets signed session cookie and redirects to return_to', async (t) => {
  const logs = captureLogs(t);
  const calls = installFetch(t, githubHandler());
  const login = await beginLogin(`${SITE_A}/cee/?tab=review`);

  const callback = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?code=${OAUTH_CODE}&state=${encodeURIComponent(login.state)}`, {
      headers: { Cookie: login.stateCookiePair },
    }),
    env,
  );

  assert.equal(callback.status, 302);
  const callbackLocation = new URL(callback.headers.get('Location'));
  assert.equal(`${callbackLocation.origin}${callbackLocation.pathname}${callbackLocation.search}`, `${SITE_A}/cee/?tab=review`);
  assert.equal(calls.length, 2);

  const exchange = calls[0];
  assert.equal(exchange.url, 'https://github.com/login/oauth/access_token');
  assert.equal(exchange.method, 'POST');
  assert.equal(exchange.headers.get('Accept'), 'application/json');
  assert.ok(exchange.headers.get('User-Agent'));
  assert.deepEqual(JSON.parse(exchange.body), {
    client_id: 'Iv1.unitclientid',
    client_secret: OAUTH_CLIENT_SECRET,
    code: OAUTH_CODE,
    redirect_uri: `${WORKER_ORIGIN}/api/auth/callback`,
  });

  const userCall = calls[1];
  assert.equal(userCall.url, 'https://api.github.com/user');
  assert.equal(userCall.method, 'GET');
  assert.equal(userCall.headers.get('Authorization'), `Bearer ${OAUTH_ACCESS_TOKEN}`);
  assert.equal(userCall.headers.get('Accept'), 'application/vnd.github+json');
  assert.equal(userCall.headers.get('X-GitHub-Api-Version'), '2022-11-28');
  assert.ok(userCall.headers.get('User-Agent'));

  const sessionSetCookie = findSetCookie(callback, SESSION_COOKIE);
  assert.ok(sessionSetCookie, 'session cookie must be set on success');
  assertCookieAttributes(sessionSetCookie, { path: '/', maxAge: SESSION_TTL_SECONDS });
  const clearedState = findSetCookie(callback, STATE_COOKIE);
  assert.ok(clearedState, 'state cookie must be cleared after callback');
  assert.match(clearedState, /Max-Age=0/);
  assertCookieAttributes(clearedState, { path: '/api/auth' });

  const sessionToken = decodeURIComponent(cookiePair(sessionSetCookie).slice(SESSION_COOKIE.length + 1));
  assert.equal(callbackLocation.hash, '');
  assert.ok(sessionToken.startsWith('v1.'), 'session token must be a versioned signed token');
  assert.ok(!sessionToken.includes(OAUTH_ACCESS_TOKEN), 'GitHub access token must never be stored in the cookie');
  const session = await verifySessionToken(SECRET, sessionToken);
  assert.equal(session.login, OWNER);
  assert.equal(session.avatar_url, OWNER_USER.avatar_url);
  assert.ok(session.exp > Math.floor(Date.now() / 1000));
  assert.ok(session.exp <= Math.floor(Date.now() / 1000) + SESSION_TTL_SECONDS + 1);

  // No code / token leaks into response headers or logs.
  const everything = `${JSON.stringify([...callback.headers])}\n${JSON.stringify(logs)}`;
  assert.ok(!everything.includes(OAUTH_CODE), 'OAuth code leaked');
  assert.ok(!everything.includes(OAUTH_ACCESS_TOKEN), 'GitHub access token leaked');
  assert.ok(!everything.includes(OAUTH_CLIENT_SECRET), 'client secret leaked');
  assert.match(logs.log.join('\n'), /oauth_login_succeeded/);
});

test('oauth callback: returning to the other allowlisted origin works and clears a stale auth_error param', async (t) => {
  installFetch(t, githubHandler());
  const login = await beginLogin(`${SITE_B}/cee/?auth_error=not_authorized&tab=1`);
  const callback = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?code=${OAUTH_CODE}&state=${encodeURIComponent(login.state)}`, {
      headers: { Cookie: login.stateCookiePair },
    }),
    env,
  );
  const callbackLocation = new URL(callback.headers.get('Location'));
  assert.equal(`${callbackLocation.origin}${callbackLocation.pathname}${callbackLocation.search}`, `${SITE_B}/cee/?tab=1`);
  assert.equal(callbackLocation.hash, '');
});

test('oauth: feedback fallback requires the initiating tab proof and site, without cookies', async (t) => {
  installFetch(t, githubHandler());
  const proof = 'a'.repeat(64);
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(proof));
  const challenge = Buffer.from(digest).toString('base64url');
  const login = await beginLogin(`${SITE_A}/cee/#cee_challenge=${challenge}`);
  const callback = await worker.fetch(apiRequest(
    `/api/auth/callback?code=${OAUTH_CODE}&state=${login.state}`, { cookie: login.stateCookiePair },
  ), env);
  const location = new URL(callback.headers.get('Location'));
  const ticket = new URLSearchParams(location.hash.slice(1)).get('cee_ticket');
  assert.ok(ticket);
  assert.equal(await verifySessionToken(SECRET, ticket), null);
  assert.ok(!location.href.includes(proof));
  const headers = { Authorization: `Bearer ${ticket}.${proof}` };
  const me = async (origin, value) => (await worker.fetch(apiRequest('/api/me', {
    origin, headers: { Authorization: value },
  }), env)).json();
  assert.equal((await me(SITE_A, headers.Authorization)).login, OWNER);
  assert.equal((await me(SITE_B, headers.Authorization)).authenticated, false);
  assert.equal((await me(SITE_A, `Bearer ${ticket}`)).authenticated, false);
  assert.equal((await me(SITE_A, `Bearer ${ticket}.${'b'.repeat(64)}`)).authenticated, false);
  const post = { method: 'POST', origin: SITE_A, headers, body: validSubmission() };
  assert.equal((await worker.fetch(apiRequest('/api/dispatch', post), env)).status, 401);
  assert.equal((await worker.fetch(apiRequest('/api/feedback', post), env)).status, 202);
});

test('oauth callback: state mismatch, missing or tampered state cookie is rejected without any fetch', async (t) => {
  const logs = captureLogs(t);
  const calls = installFetch(t, githubHandler());
  const login = await beginLogin(`${SITE_A}/cee/`);

  // 1. state parameter differs from the cookie.
  const wrongState = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?code=${OAUTH_CODE}&state=some-other-state-value`, {
      headers: { Cookie: login.stateCookiePair },
    }),
    env,
  );
  // 2. no state cookie at all.
  const noCookie = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?code=${OAUTH_CODE}&state=${encodeURIComponent(login.state)}`),
    env,
  );
  // 3. tampered signature.
  const tampered = `${login.stateCookiePair.slice(0, -4)}AAAA`;
  const tamperedResult = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?code=${OAUTH_CODE}&state=${encodeURIComponent(login.state)}`, {
      headers: { Cookie: `${STATE_COOKIE}=${tampered}` },
    }),
    env,
  );

  for (const response of [wrongState, noCookie, tamperedResult]) {
    assert.equal(response.status, 302);
    const location = new URL(response.headers.get('Location'));
    assert.equal(location.origin, SITE_A);
    assert.equal(location.searchParams.get('auth_error'), 'state_mismatch');
    assert.equal(findSetCookie(response, SESSION_COOKIE), undefined, 'no session may be issued');
    assert.match(findSetCookie(response, STATE_COOKIE), /Max-Age=0/);
    assert.equal(response.headers.get('Cache-Control'), 'no-store');
  }
  assert.equal(calls.length, 0, 'no GitHub call may happen for a failed state check');
  assert.ok(!JSON.stringify(logs).includes(OAUTH_CODE));
});

test('oauth callback: a state cookie signed with a different secret is rejected', async (t) => {
  const calls = installFetch(t, githubHandler());
  const forged = await createStateToken('another-secret-another-secret-another-secret-123', {
    state: 's'.repeat(43),
    returnTo: `${SITE_A}/`,
  });
  const response = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?code=${OAUTH_CODE}&state=${'s'.repeat(43)}`, {
      headers: { Cookie: `${STATE_COOKIE}=${forged}` },
    }),
    env,
  );
  assert.equal(new URL(response.headers.get('Location')).searchParams.get('auth_error'), 'state_mismatch');
  assert.equal(calls.length, 0);
});

test('oauth callback: an expired state cookie is rejected', async (t) => {
  const calls = installFetch(t, githubHandler());
  const state = generateState();
  const expired = await createStateToken(SECRET, { state, returnTo: `${SITE_A}/` }, Date.now() - (STATE_TTL_SECONDS + 5) * 1000);
  const response = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?code=${OAUTH_CODE}&state=${encodeURIComponent(state)}`, {
      headers: { Cookie: `${STATE_COOKIE}=${expired}` },
    }),
    env,
  );
  assert.equal(new URL(response.headers.get('Location')).searchParams.get('auth_error'), 'state_mismatch');
  assert.equal(calls.length, 0);
});

test('oauth callback: non-owner GitHub login is denied with not_authorized and no session cookie', async (t) => {
  const logs = captureLogs(t);
  const calls = installFetch(t, githubHandler({ user: { login: 'attacker', avatar_url: 'https://avatars.githubusercontent.com/u/666?v=4' } }));
  const login = await beginLogin(`${SITE_A}/cee/`);

  const callback = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?code=${OAUTH_CODE}&state=${encodeURIComponent(login.state)}`, {
      headers: { Cookie: login.stateCookiePair },
    }),
    env,
  );

  assert.equal(callback.status, 302);
  const location = new URL(callback.headers.get('Location'));
  assert.equal(location.origin, SITE_A);
  assert.equal(location.searchParams.get('auth_error'), 'not_authorized');
  assert.equal(findSetCookie(callback, SESSION_COOKIE), undefined, 'no session cookie for non-owner');
  assert.equal(calls.length, 2);
  const text = JSON.stringify([...callback.headers]) + JSON.stringify(logs);
  assert.ok(!text.includes(OAUTH_ACCESS_TOKEN));
  assert.ok(!text.includes('attacker'));
  assert.match(JSON.stringify(logs.warn), /not_authorized/);
});

test('oauth callback: ALLOWED_GITHUB_LOGIN is compared case-insensitively and is configurable', async (t) => {
  installFetch(t, githubHandler({ user: { login: 'hisou-tenshi', avatar_url: '' } }));
  const login = await beginLogin(`${SITE_A}/`);
  const callback = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?code=${OAUTH_CODE}&state=${encodeURIComponent(login.state)}`, {
      headers: { Cookie: login.stateCookiePair },
    }),
    env,
  );
  const sessionSetCookie = findSetCookie(callback, SESSION_COOKIE);
  assert.ok(sessionSetCookie, 'expected a session for the case-insensitive owner match');
  const token = decodeURIComponent(cookiePair(sessionSetCookie).slice(SESSION_COOKIE.length + 1));
  assert.equal((await verifySessionToken(SECRET, token)).login, 'hisou-tenshi');

  // Default login is Hisou-Tenshi: another configured owner must not be accepted by default.
  const other = await beginLogin(`${SITE_A}/`, { ...env, ALLOWED_GITHUB_LOGIN: 'someone-else' });
  installFetch(t, githubHandler());
  const denied = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?code=${OAUTH_CODE}&state=${encodeURIComponent(other.state)}`, {
      headers: { Cookie: other.stateCookiePair },
    }),
    { ...env, ALLOWED_GITHUB_LOGIN: 'someone-else' },
  );
  assert.equal(findSetCookie(denied, SESSION_COOKIE), undefined);
  assert.equal(new URL(denied.headers.get('Location')).searchParams.get('auth_error'), 'not_authorized');
});

test('oauth callback: GitHub access_denied error redirect carries auth_error and never echoes details', async (t) => {
  const calls = installFetch(t, githubHandler());
  const login = await beginLogin(`${SITE_A}/cee/`);
  const callback = await worker.fetch(
    new Request(
      `${WORKER_ORIGIN}/api/auth/callback?error=access_denied&error_description=${encodeURIComponent('The user has denied your application access.')}&state=${encodeURIComponent(login.state)}`,
      { headers: { Cookie: login.stateCookiePair } },
    ),
    env,
  );
  const location = new URL(callback.headers.get('Location'));
  assert.equal(location.searchParams.get('auth_error'), 'access_denied');
  assert.equal(location.searchParams.get('error_description'), null);
  assert.equal(calls.length, 0);
  assert.equal(findSetCookie(callback, SESSION_COOKIE), undefined);
});

test('oauth callback: missing code parameter fails safely with invalid_request and no fetch', async (t) => {
  const calls = installFetch(t, githubHandler());
  const login = await beginLogin(`${SITE_A}/`);
  const callback = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?state=${encodeURIComponent(login.state)}`, {
      headers: { Cookie: login.stateCookiePair },
    }),
    env,
  );
  assert.equal(new URL(callback.headers.get('Location')).searchParams.get('auth_error'), 'invalid_request');
  assert.equal(findSetCookie(callback, SESSION_COOKIE), undefined);
  assert.equal(calls.length, 0);
});

test('oauth callback: token exchange failure (GitHub error body) redirects oauth_exchange_failed without fetching /user', async (t) => {
  const logs = captureLogs(t);
  const calls = installFetch(t, githubHandler({ tokenBody: { error: 'bad_verification_code', error_description: `code ${OAUTH_CODE} is invalid` } }));
  const login = await beginLogin(`${SITE_A}/`);

  const callback = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?code=${OAUTH_CODE}&state=${encodeURIComponent(login.state)}`, {
      headers: { Cookie: login.stateCookiePair },
    }),
    env,
  );

  assert.equal(new URL(callback.headers.get('Location')).searchParams.get('auth_error'), 'oauth_exchange_failed');
  assert.equal(findSetCookie(callback, SESSION_COOKIE), undefined);
  assert.equal(calls.length, 1, 'must not call /user after a failed token exchange');
  const text = JSON.stringify([...callback.headers]) + JSON.stringify(logs);
  assert.ok(!text.includes(OAUTH_CODE));
  assert.ok(!text.includes(OAUTH_CLIENT_SECRET));
  assert.match(JSON.stringify(logs.warn), /bad_verification_code/);
});

test('oauth callback: HTTP error from the token endpoint or network error fails safely', async (t) => {
  const login = await beginLogin(`${SITE_A}/`);
  installFetch(t, () => new Response('oops', { status: 500 }));
  const first = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?code=${OAUTH_CODE}&state=${encodeURIComponent(login.state)}`, {
      headers: { Cookie: login.stateCookiePair },
    }),
    env,
  );
  assert.equal(new URL(first.headers.get('Location')).searchParams.get('auth_error'), 'oauth_exchange_failed');

  installFetch(t, () => {
    throw new TypeError(`network down for ${OAUTH_CLIENT_SECRET}`);
  });
  const second = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?code=${OAUTH_CODE}&state=${encodeURIComponent(login.state)}`, {
      headers: { Cookie: login.stateCookiePair },
    }),
    env,
  );
  assert.equal(new URL(second.headers.get('Location')).searchParams.get('auth_error'), 'oauth_exchange_failed');
});

test('oauth callback: /user fetch failure (HTTP error or non-JSON) yields oauth_user_failed and no session', async (t) => {
  const login = await beginLogin(`${SITE_A}/`);
  installFetch(t, githubHandler({ userStatus: 500 }));
  const first = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?code=${OAUTH_CODE}&state=${encodeURIComponent(login.state)}`, {
      headers: { Cookie: login.stateCookiePair },
    }),
    env,
  );
  assert.equal(new URL(first.headers.get('Location')).searchParams.get('auth_error'), 'oauth_user_failed');
  assert.equal(findSetCookie(first, SESSION_COOKIE), undefined);

  installFetch(t, (call) => {
    if (call.url === 'https://github.com/login/oauth/access_token') {
      return jsonResponse({ access_token: OAUTH_ACCESS_TOKEN });
    }
    return new Response('<html>not json</html>', { status: 200, headers: { 'Content-Type': 'text/html' } });
  });
  const second = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?code=${OAUTH_CODE}&state=${encodeURIComponent(login.state)}`, {
      headers: { Cookie: login.stateCookiePair },
    }),
    env,
  );
  assert.equal(new URL(second.headers.get('Location')).searchParams.get('auth_error'), 'oauth_user_failed');
  assert.equal(findSetCookie(second, SESSION_COOKIE), undefined);
});

test('oauth callback: non-GET methods are rejected with 405 and Allow header', async () => {
  const response = await worker.fetch(new Request(`${WORKER_ORIGIN}/api/auth/callback`, { method: 'POST' }), env);
  assert.equal(response.status, 405);
  assert.equal(response.headers.get('Allow'), 'GET');
  assert.equal((await response.json()).error, 'method_not_allowed');
});

/* -------------------------------------------------------------------------- */
/* Signed tokens / HMAC helpers                                               */
/* -------------------------------------------------------------------------- */

test('hmac: sign/verify round trip, deterministic output, tamper and wrong-key rejection', async () => {
  const a = await hmacSign(SECRET, 'hello-world');
  const b = await hmacSign(SECRET, 'hello-world');
  assert.equal(a, b);
  assert.match(a, /^[A-Za-z0-9_-]+$/);
  assert.equal(a.length, 43, 'HMAC-SHA256 is 32 bytes -> 43 base64url chars');
  assert.equal(await hmacVerify(SECRET, 'hello-world', a), true);
  assert.equal(await hmacVerify(SECRET, 'hello-worlD', a), false);
  assert.equal(await hmacVerify('another-secret-another-secret-another-secret-123', 'hello-world', a), false);
  assert.equal(await hmacVerify(SECRET, 'hello-world', 'not*a*valid*signature'), false);
  assert.equal(await hmacVerify(SECRET, 'hello-world', ''), false);
});

test('session token: verify returns login/avatar/exp, rejects tampering, wrong secret, expiry and short secrets', async () => {
  const now = Date.UTC(2026, 5, 1, 12, 0, 0);
  const token = await createSessionToken(SECRET, { login: OWNER, avatar_url: OWNER_USER.avatar_url }, now);
  assert.match(token, /^v1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/);

  const session = await verifySessionToken(SECRET, token, now);
  assert.equal(session.login, OWNER);
  assert.equal(session.avatar_url, OWNER_USER.avatar_url);
  assert.equal(session.exp, Math.floor(now / 1000) + SESSION_TTL_SECONDS);

  // Valid until the expiry second, invalid at the expiry second.
  assert.ok(await verifySessionToken(SECRET, token, now + (SESSION_TTL_SECONDS - 1) * 1000));
  assert.equal(await verifySessionToken(SECRET, token, now + SESSION_TTL_SECONDS * 1000), null);

  // Tampered payload (attacker switches login) must fail signature verification.
  const [version, payload, signature] = token.split('.');
  const claims = JSON.parse(Buffer.from(payload, 'base64url').toString('utf8'));
  claims.login = 'attacker';
  const forgedPayload = Buffer.from(JSON.stringify(claims)).toString('base64url');
  assert.equal(await verifySessionToken(SECRET, `${version}.${forgedPayload}.${signature}`, now), null);
  // Tampered signature / malformed tokens.
  assert.equal(await verifySessionToken(SECRET, `${version}.${payload}.${signature.slice(0, -2)}xx`, now), null);
  assert.equal(await verifySessionToken(SECRET, 'garbage', now), null);
  assert.equal(await verifySessionToken(SECRET, '', now), null);
  assert.equal(await verifySessionToken(SECRET, 'v1..' + signature, now), null);
  // Wrong key.
  assert.equal(await verifySessionToken('another-secret-another-secret-another-secret-123', token, now), null);
  // Short/empty secret never verifies.
  assert.equal(await verifySessionToken('short', token, now), null);
  // createSessionToken refuses weak secrets.
  assert.equal(await createSessionToken('short', { login: OWNER }, now), null);
});

test('session token: avatar_url is sanitized and non-https values are dropped before signing', async (t) => {
  const now = Date.UTC(2026, 5, 1, 12, 0, 0);
  const token = await createSessionToken(SECRET, { login: OWNER, avatar_url: 'javascript:alert(1)' }, now);
  assert.equal(await verifySessionToken(SECRET, token, now), null, 'unsafe avatar must not be verified');

  // The callback handler sanitizes the GitHub avatar before signing.
  installFetch(t, githubHandler({ user: { login: OWNER, avatar_url: 'javascript:alert(1)' } }));
  const login = await beginLogin(`${SITE_A}/`);
  const callback = await worker.fetch(
    new Request(`${WORKER_ORIGIN}/api/auth/callback?code=${OAUTH_CODE}&state=${encodeURIComponent(login.state)}`, {
      headers: { Cookie: login.stateCookiePair },
    }),
    env,
  );
  const tokenValue = decodeURIComponent(cookiePair(findSetCookie(callback, SESSION_COOKIE)).slice(SESSION_COOKIE.length + 1));
  const session = await verifySessionToken(SECRET, tokenValue);
  assert.equal(session.login, OWNER);
  assert.equal(session.avatar_url, '');
});

test('session token: issued-at in the future (beyond clock skew) is rejected', async () => {
  const now = Date.UTC(2026, 5, 1, 12, 0, 0);
  const token = await createSessionToken(SECRET, { login: OWNER }, now + 10 * 60 * 1000);
  assert.equal(await verifySessionToken(SECRET, token, now), null);
});

test('allowlisted return URLs: safeReturnTo accepts same-site absolute and relative URLs only', () => {
  const origins = [SITE_A, SITE_B];
  assert.equal(safeReturnTo(`${SITE_A}/cee/?a=1#x`, origins), `${SITE_A}/cee/?a=1#x`);
  assert.equal(safeReturnTo(`${SITE_B}/`, origins), `${SITE_B}/`);
  assert.equal(safeReturnTo('/cee/', origins), `${SITE_A}/cee/`);
  assert.equal(safeReturnTo('/cee/?lang=zh', origins), `${SITE_A}/cee/?lang=zh`);
  for (const hostile of [
    'https://evil.example/',
    '//evil.example/x',
    '/\\evil.example',
    'https://hisoutenshi.uk@evil.example/',
    'https://hisoutenshi.uk.evil.example/',
    'https://hisoutenshi.uk:8443/',
    'http://hisoutenshi.uk/',
    'http://evil.example/',
    'javascript:alert(1)',
    'data:text/html,hi',
    'https://evil.example/?next=https://hisoutenshi.uk/',
    '/cee/\r\nLocation: https://evil.example/',
  ]) {
    assert.equal(safeReturnTo(hostile, origins), null, `expected ${JSON.stringify(hostile)} to be rejected`);
  }
  assert.equal(safeReturnTo('', origins), null);
  assert.equal(safeReturnTo(null, origins), null);
  assert.equal(safeReturnTo(123, origins), null);
  assert.equal(safeReturnTo(`${SITE_A}/${'a'.repeat(3000)}`, origins), null);
  assert.equal(safeReturnTo('/cee/', []), null);
});

/* -------------------------------------------------------------------------- */
/* Config parsing                                                             */
/* -------------------------------------------------------------------------- */

test('config: parseSiteOrigins normalizes, de-duplicates and drops invalid/plain-http origins', () => {
  assert.deepEqual(parseSiteOrigins('https://a.example, https://b.example/ , https://a.example, http://insecure.example, not a url, ftp://c.example'), [
    'https://a.example',
    'https://b.example',
  ]);
  assert.deepEqual(parseSiteOrigins('http://localhost:3000,http://127.0.0.1:8787'), ['http://localhost:3000', 'http://127.0.0.1:8787']);
  assert.deepEqual(parseSiteOrigins(''), [SITE_A, SITE_B]);
  assert.deepEqual(parseSiteOrigins(undefined), [SITE_A, SITE_B]);
  assert.deepEqual(parseSiteOrigins('http://only-insecure.example'), [SITE_A, SITE_B]);
});

test('config: getConfig applies defaults, validates repo and ignores malformed OAUTH_REDIRECT_URI', () => {
  const defaults = getConfig({});
  assert.equal(defaults.githubRepo, REPO);
  assert.equal(defaults.allowedLogin, OWNER);
  assert.equal(defaults.sessionSecret, '');
  assert.equal(defaults.githubDispatchToken, '');
  assert.equal(defaults.oauthRedirectUri, '');

  const custom = getConfig({
    GITHUB_REPO: 'bad repo name with spaces',
    OAUTH_REDIRECT_URI: 'javascript:alert(1)',
    SESSION_SECRET: 'x'.repeat(32),
  });
  assert.equal(custom.githubRepo, REPO);
  assert.equal(custom.oauthRedirectUri, '');
  assert.equal(custom.sessionSecret, 'x'.repeat(32));
});

test('config: parseCookies handles multiple cookies, encoded values and duplicates safely', () => {
  const cookies = parseCookies('a=1; b=v1.eyJ.x-y_z; a=2; __proto__=polluted; c=bad%ZZ; empty=');
  assert.equal(cookies.a, '1');
  assert.equal(cookies.b, 'v1.eyJ.x-y_z');
  assert.equal(cookies.c, 'bad%ZZ');
  assert.equal(cookies.empty, '');
  assert.equal(Object.getPrototypeOf(cookies), null);
  assert.equal({}.polluted, undefined);
  assert.deepEqual(Object.keys(parseCookies(null)), []);
});

/* -------------------------------------------------------------------------- */
/* /api/me, CORS and security headers                                         */
/* -------------------------------------------------------------------------- */

test('me: unauthenticated request returns {authenticated:false} with CORS for allowlisted origins only', async (t) => {
  installFetch(t, () => {
    throw new Error('must not fetch');
  });
  for (const origin of [SITE_A, SITE_B]) {
    const response = await worker.fetch(apiRequest('/api/me', { origin }), env);
    assert.equal(response.status, 200);
    assert.equal(response.headers.get('Content-Type'), 'application/json; charset=utf-8');
    assert.equal(response.headers.get('Access-Control-Allow-Origin'), origin);
    assert.equal(response.headers.get('Access-Control-Allow-Credentials'), 'true');
    assert.equal(response.headers.get('Vary'), 'Origin');
    assert.equal(response.headers.get('Cache-Control'), 'no-store');
    assert.equal(response.headers.get('X-Content-Type-Options'), 'nosniff');
    assert.equal(response.headers.get('X-Frame-Options'), 'DENY');
    assert.equal(response.headers.get('Referrer-Policy'), 'no-referrer');
    assert.equal(response.headers.get('Strict-Transport-Security'), 'max-age=31536000; includeSubDomains');
    assert.match(response.headers.get('Content-Security-Policy'), /default-src 'none'/);
    const body = await response.json();
    assert.deepEqual(body, { authenticated: false });
    assert.ok(!('login' in body));
  }

  for (const origin of ['https://evil.example', 'https://hisoutenshi.uk.evil.example', 'http://hisoutenshi.uk', 'null']) {
    const response = await worker.fetch(apiRequest('/api/me', { origin }), env);
    assert.equal(response.status, 200);
    assert.equal(response.headers.get('Access-Control-Allow-Origin'), null, `must not reflect ${origin}`);
    assert.equal(response.headers.get('Access-Control-Allow-Credentials'), null);
  }
  const noOrigin = await worker.fetch(apiRequest('/api/me'), env);
  assert.deepEqual(await noOrigin.json(), { authenticated: false });
  assert.equal(noOrigin.headers.get('Access-Control-Allow-Origin'), null);
});

test('me: valid session cookie returns {authenticated:true, login, avatar_url}; tampered or expired cookies do not', async (t) => {
  installFetch(t, () => {
    throw new Error('must not fetch');
  });
  const cookie = await ownerCookie();

  const ok = await worker.fetch(apiRequest('/api/me', { origin: SITE_A, cookie }), env);
  assert.equal(ok.status, 200);
  assert.equal(ok.headers.get('Access-Control-Allow-Origin'), SITE_A);
  assert.equal(ok.headers.get('Access-Control-Allow-Credentials'), 'true');
  const body = await ok.json();
  assert.equal(body.authenticated, true);
  assert.equal(body.login, OWNER);
  assert.equal(body.avatar_url, OWNER_USER.avatar_url);
  assert.deepEqual(Object.keys(body).sort(), ['authenticated', 'avatar_url', 'login']);
  assert.equal(ok.headers.get('Set-Cookie'), null, '/api/me must not re-issue cookies');

  // Garbage cookie value.
  const garbage = await worker.fetch(apiRequest('/api/me', { cookie: `${SESSION_COOKIE}=v1.abc.def` }), env);
  assert.deepEqual(await garbage.json(), { authenticated: false });

  // Session signed for a different secret.
  const foreign = await createSessionToken('some-other-secret-some-other-secret-0123456789', { login: OWNER });
  const foreignRes = await worker.fetch(apiRequest('/api/me', { cookie: `${SESSION_COOKIE}=${foreign}` }), env);
  assert.deepEqual(await foreignRes.json(), { authenticated: false });

  // Expired session signed with the right secret.
  const expired = await createSessionToken(SECRET, { login: OWNER }, Date.now() - (SESSION_TTL_SECONDS + 10) * 1000);
  const expiredRes = await worker.fetch(apiRequest('/api/me', { cookie: `${SESSION_COOKIE}=${expired}` }), env);
  assert.deepEqual(await expiredRes.json(), { authenticated: false });

  // Missing secret in env disables auth even for a validly signed cookie.
  const unconfigured = await worker.fetch(apiRequest('/api/me', { cookie }), { ...env, SESSION_SECRET: '' });
  assert.deepEqual(await unconfigured.json(), { authenticated: false });
});

test('me: POST is rejected with 405 and Allow: GET', async () => {
  const response = await worker.fetch(apiRequest('/api/me', { method: 'POST', origin: SITE_A }), env);
  assert.equal(response.status, 405);
  assert.equal(response.headers.get('Allow'), 'GET');
  assert.equal((await response.json()).error, 'method_not_allowed');
});

test('cors: OPTIONS preflight is answered for allowlisted origins only', async () => {
  const ok = await worker.fetch(apiRequest('/api/feedback', { method: 'OPTIONS', origin: SITE_A, headers: { 'Access-Control-Request-Method': 'POST' } }), env);
  assert.equal(ok.status, 204);
  assert.equal(ok.headers.get('Access-Control-Allow-Origin'), SITE_A);
  assert.equal(ok.headers.get('Access-Control-Allow-Credentials'), 'true');
  assert.match(ok.headers.get('Access-Control-Allow-Methods'), /POST/);
  assert.match(ok.headers.get('Access-Control-Allow-Headers'), /Content-Type/);
  assert.match(ok.headers.get('Access-Control-Allow-Headers'), /Authorization/);
  assert.equal(ok.headers.get('Access-Control-Max-Age'), '86400');

  const bad = await worker.fetch(apiRequest('/api/feedback', { method: 'OPTIONS', origin: 'https://evil.example' }), env);
  assert.equal(bad.status, 403);
  assert.equal(bad.headers.get('Access-Control-Allow-Origin'), null);
  assert.equal((await bad.json()).error, 'origin_not_allowed');

  const none = await worker.fetch(apiRequest('/api/feedback', { method: 'OPTIONS' }), env);
  assert.equal(none.status, 403);
});

test('http: /healthz returns JSON ok with security headers and rejects non-GET', async () => {
  const response = await worker.fetch(apiRequest('/healthz', { origin: SITE_A }), env);
  assert.equal(response.status, 200);
  const body = await response.json();
  assert.equal(body.ok, true);
  assert.equal(body.service, 'cee-horizons-feedback');
  assert.ok(!Number.isNaN(Date.parse(body.time)));
  assert.equal(response.headers.get('X-Content-Type-Options'), 'nosniff');
  assert.equal(response.headers.get('Access-Control-Allow-Origin'), SITE_A);

  const posted = await worker.fetch(apiRequest('/healthz', { method: 'POST' }), env);
  assert.equal(posted.status, 405);
  assert.equal(posted.headers.get('Allow'), 'GET');
});

test('http: unknown routes return 404 JSON with CORS and security headers', async () => {
  const response = await worker.fetch(apiRequest('/api/does-not-exist', { origin: SITE_B }), env);
  assert.equal(response.status, 404);
  assert.equal(response.headers.get('Content-Type'), 'application/json; charset=utf-8');
  assert.equal(response.headers.get('Access-Control-Allow-Origin'), SITE_B);
  assert.equal(response.headers.get('X-Content-Type-Options'), 'nosniff');
  assert.equal(response.headers.get('X-Frame-Options'), 'DENY');
  const body = await response.json();
  assert.equal(body.ok, false);
  assert.equal(body.error, 'not_found');
  const evil = await worker.fetch(apiRequest('/nope', { origin: 'https://evil.example' }), env);
  assert.equal(evil.status, 404);
  assert.equal(evil.headers.get('Access-Control-Allow-Origin'), null);
});

/* -------------------------------------------------------------------------- */
/* Logout                                                                     */
/* -------------------------------------------------------------------------- */

test('logout: POST with allowlisted Origin clears the session cookie and returns JSON', async () => {
  const cookie = await ownerCookie();
  const response = await worker.fetch(apiRequest('/api/auth/logout', { method: 'POST', origin: SITE_A, cookie }), env);
  assert.equal(response.status, 200);
  assert.equal(response.headers.get('Access-Control-Allow-Origin'), SITE_A);
  assert.equal(response.headers.get('Access-Control-Allow-Credentials'), 'true');
  assert.deepEqual(await response.json(), { ok: true, authenticated: false });
  const cleared = findSetCookie(response, SESSION_COOKIE);
  assert.ok(cleared);
  assert.match(cleared, /^cee_session=;/);
  assert.match(cleared, /Max-Age=0/);
  assertCookieAttributes(cleared, { path: '/', maxAge: 0 });
});

test('logout: POST requires an allowlisted Origin (CSRF protection)', async () => {
  for (const origin of [undefined, 'https://evil.example']) {
    const response = await worker.fetch(apiRequest('/api/auth/logout', { method: 'POST', origin }), env);
    assert.equal(response.status, 403);
    assert.equal(response.headers.get('Set-Cookie'), null, 'no cookie mutation on rejected origin');
    assert.ok(['origin_required', 'origin_not_allowed'].includes((await response.json()).error));
  }
});

test('logout: GET with allowlisted Origin returns JSON and clears cookie; GET without Origin redirects safely', async () => {
  const cookie = await ownerCookie();
  const fetchLogout = await worker.fetch(apiRequest('/api/auth/logout', { origin: SITE_B, cookie }), env);
  assert.equal(fetchLogout.status, 200);
  assert.deepEqual(await fetchLogout.json(), { ok: true, authenticated: false });
  assertCookieAttributes(findSetCookie(fetchLogout, SESSION_COOKIE), { path: '/', maxAge: 0 });

  const nav = await worker.fetch(apiRequest('/api/auth/logout?return_to=%2Fcee%2F', { cookie }), env);
  assert.equal(nav.status, 302);
  assert.equal(nav.headers.get('Location'), `${SITE_A}/cee/`);
  assertCookieAttributes(findSetCookie(nav, SESSION_COOKIE), { path: '/', maxAge: 0 });

  const hostile = await worker.fetch(apiRequest('/api/auth/logout?return_to=https%3A%2F%2Fevil.example%2F', { cookie }), env);
  assert.equal(new URL(hostile.headers.get('Location')).origin, SITE_A);
  assert.equal(hostile.headers.get('Location'), `${SITE_A}/`);

  const badOrigin = await worker.fetch(apiRequest('/api/auth/logout', { origin: 'https://evil.example' }), env);
  assert.equal(badOrigin.status, 403);
  assert.equal(badOrigin.headers.get('Set-Cookie'), null);
});

test('logout: unsupported methods return 405', async () => {
  const response = await worker.fetch(apiRequest('/api/auth/logout', { method: 'DELETE', origin: SITE_A }), env);
  assert.equal(response.status, 405);
  assert.equal(response.headers.get('Allow'), 'GET, POST');
});

/* -------------------------------------------------------------------------- */
/* Feedback intake                                                            */
/* -------------------------------------------------------------------------- */

test('feedback: unauthenticated request is rejected with 401 and never calls GitHub', async (t) => {
  const calls = installFetch(t, () => {
    throw new Error('must not fetch');
  });
  const response = await worker.fetch(apiRequest('/api/feedback', { method: 'POST', origin: SITE_A, body: validSubmission() }), env);
  assert.equal(response.status, 401);
  assert.equal(response.headers.get('Access-Control-Allow-Origin'), SITE_A);
  assert.equal(response.headers.get('Access-Control-Allow-Credentials'), 'true');
  const body = await response.json();
  assert.equal(body.ok, false);
  assert.equal(body.error, 'not_authenticated');
  assert.equal(calls.length, 0);
});

test('feedback: missing Origin or non-allowlisted Origin is rejected with 403 even with a valid session', async (t) => {
  const calls = installFetch(t, () => {
    throw new Error('must not fetch');
  });
  const cookie = await ownerCookie();
  const missing = await worker.fetch(apiRequest('/api/feedback', { method: 'POST', cookie, body: validSubmission() }), env);
  assert.equal(missing.status, 403);
  assert.equal((await missing.json()).error, 'origin_required');

  for (const origin of ['https://evil.example', 'https://hisoutenshi.uk.evil.example', 'null', 'http://hisoutenshi.uk']) {
    const response = await worker.fetch(apiRequest('/api/feedback', { method: 'POST', origin, cookie, body: validSubmission() }), env);
    assert.equal(response.status, 403);
    const body = await response.json();
    assert.equal(body.error, 'origin_not_allowed');
    assert.equal(response.headers.get('Access-Control-Allow-Origin'), null);
  }
  assert.equal(calls.length, 0);
});

test('feedback: a session signed with a foreign secret is treated as unauthenticated', async (t) => {
  const calls = installFetch(t, () => {
    throw new Error('must not fetch');
  });
  const forged = await createSessionToken('attacker-secret-attacker-secret-0123456789abcdef', { login: OWNER });
  const response = await worker.fetch(
    apiRequest('/api/feedback', { method: 'POST', origin: SITE_A, cookie: `${SESSION_COOKIE}=${forged}`, body: validSubmission() }),
    env,
  );
  assert.equal(response.status, 401);
  assert.equal(calls.length, 0);
});

test('feedback: non-POST methods return 405 with Allow: POST', async () => {
  const response = await worker.fetch(apiRequest('/api/feedback', { origin: SITE_A }), env);
  assert.equal(response.status, 405);
  assert.equal(response.headers.get('Allow'), 'POST');
  assert.equal((await response.json()).error, 'method_not_allowed');
});

test('feedback: body parsing rejects wrong content type, malformed JSON and oversized bodies', async (t) => {
  const calls = installFetch(t, () => {
    throw new Error('must not fetch');
  });
  const cookie = await ownerCookie();

  const wrongType = await worker.fetch(
    apiRequest('/api/feedback', { method: 'POST', origin: SITE_A, cookie, headers: { 'Content-Type': 'text/plain' }, body: JSON.stringify(validSubmission()) }),
    env,
  );
  assert.equal(wrongType.status, 415);
  assert.equal((await wrongType.json()).error, 'unsupported_media_type');

  const malformed = await worker.fetch(apiRequest('/api/feedback', { method: 'POST', origin: SITE_A, cookie, body: '{"article_id": ' }), env);
  assert.equal(malformed.status, 400);
  assert.equal((await malformed.json()).error, 'invalid_json');

  const empty = await worker.fetch(apiRequest('/api/feedback', { method: 'POST', origin: SITE_A, cookie, body: '' }), env);
  assert.equal(empty.status, 400);

  const huge = validSubmission();
  huge.responses[0].selected_option_ids = ['o1'];
  huge.padding = 'x'.repeat(MAX_FEEDBACK_BYTES + 1000);
  const oversized = await worker.fetch(apiRequest('/api/feedback', { method: 'POST', origin: SITE_A, cookie, body: JSON.stringify(huge) }), env);
  assert.equal(oversized.status, 413);
  const oversizedBody = await oversized.json();
  assert.equal(oversizedBody.error, 'payload_too_large');
  assert.equal(oversizedBody.ok, false);

  assert.equal(calls.length, 0, 'invalid requests must never dispatch');
});

test('feedback: exactly-at-limit and over-limit Content-Length headers are handled', async (t) => {
  const calls = installFetch(t, () => new Response(null, { status: 204 }));
  const cookie = await ownerCookie();
  const payload = JSON.stringify(validSubmission());

  const advertisedTooBig = await worker.fetch(
    apiRequest('/api/feedback', {
      method: 'POST',
      origin: SITE_A,
      cookie,
      headers: { 'Content-Length': String(MAX_FEEDBACK_BYTES + 1) },
      body: payload,
    }),
    env,
  );
  assert.equal(advertisedTooBig.status, 413);
  assert.equal(calls.length, 0);

  const accepted = await worker.fetch(
    apiRequest('/api/feedback', {
      method: 'POST',
      origin: SITE_A,
      cookie,
      headers: { 'Content-Length': String(Buffer.byteLength(payload)) },
      body: payload,
    }),
    env,
  );
  assert.equal(accepted.status, 202);
  assert.equal(calls.length, 1);
});

test('feedback: extra/forged fields and unknown properties are rejected with 422 (is_correct, score, __proto__)', async (t) => {
  const calls = installFetch(t, () => {
    throw new Error('must not fetch');
  });
  const cookie = await ownerCookie();

  const forged = validSubmission();
  forged.is_correct = true;
  const forgedRes = await worker.fetch(apiRequest('/api/feedback', { method: 'POST', origin: SITE_A, cookie, body: forged }), env);
  assert.equal(forgedRes.status, 422);
  const forgedBody = await forgedRes.json();
  assert.equal(forgedBody.error, 'validation_failed');
  assert.ok(forgedBody.issues.some((issue) => issue.path === 'is_correct'));

  const forgedResponse = validSubmission();
  forgedResponse.responses[0].is_correct = true;
  forgedResponse.responses[0].score = 1;
  const forgedResponseRes = await worker.fetch(apiRequest('/api/feedback', { method: 'POST', origin: SITE_A, cookie, body: forgedResponse }), env);
  assert.equal(forgedResponseRes.status, 422);

  // Prototype-pollution style keys must be treated as unexpected own properties, never merged.
  const polluted = `{"__proto__":{"is_correct":true},"constructor":{"prototype":{"x":1}},"article_id":"20260115-what-is-a-horizon","exported_at":"2026-01-15T08:30:00Z","responses":[{"question_id":"q1","confidence_state":"sure","selected_option_ids":["o1"]}]}`;
  const pollutedRes = await worker.fetch(apiRequest('/api/feedback', { method: 'POST', origin: SITE_A, cookie, body: polluted }), env);
  assert.equal(pollutedRes.status, 422);
  const pollutedBody = await pollutedRes.json();
  assert.ok(pollutedBody.issues.some((issue) => issue.path === '__proto__'));
  assert.ok(pollutedBody.issues.some((issue) => issue.path === 'constructor'));
  assert.equal({}.is_correct, undefined);
  assert.equal({}.x, undefined);

  assert.equal(calls.length, 0);
});

test('feedback: forward both article difficulty ratings to ingestion and reject invalid pairs', async (t) => {
  const calls = installFetch(t, () => new Response(null, { status: 204 }));
  const cookie = await ownerCookie();
  const submit = (ratings) => worker.fetch(apiRequest('/api/feedback', {
    method: 'POST', origin: SITE_A, cookie, body: { ...validSubmission(), difficulty_ratings: ratings },
  }), env);

  for (const ratings of [
    { knowledge_difficulty: 3, language_difficulty: 3 },
    { knowledge_difficulty: 1, language_difficulty: 5 },
    null,
  ]) {
    assert.equal((await submit(ratings)).status, 202);
    const forwarded = JSON.parse(calls.at(-1).body).client_payload.submission;
    assert.deepEqual(forwarded.difficulty_ratings ?? null, ratings);
  }
  for (const ratings of [
    [], false, {}, { knowledge_difficulty: 3 }, { language_difficulty: 3 },
    { knowledge_difficulty: 3, language_difficulty: 3, score: 1 },
    ...[0, 6, 1.5, '3', true, null].map(value => ({ knowledge_difficulty: value, language_difficulty: 3 })),
  ]) {
    const response = await submit(ratings);
    assert.equal(response.status, 422);
    assert.ok((await response.json()).issues.some(issue => issue.path.startsWith('difficulty_ratings')));
  }
  assert.equal(calls.length, 3);
});

test('feedback: article_id must match the safe charset and the repo ART_RE pattern', async (t) => {
  const cookie = await ownerCookie();
  const calls = installFetch(t, () => new Response(null, { status: 204 }));
  for (const articleId of [
    '',
    '   ',
    '../etc/passwd',
    '20260115-what-is-a-horizon/../../x',
    '20260115-Upper-Case',
    '20260115_snake_case',
    '20260115-',
    '2026011-short-date',
    '20260115-what is a horizon',
    '20260115-<script>',
    'x'.repeat(200),
  ]) {
    const payload = validSubmission();
    payload.article_id = articleId;
    const response = await worker.fetch(apiRequest('/api/feedback', { method: 'POST', origin: SITE_A, cookie, body: payload }), env);
    assert.equal(response.status, 422, `article_id ${JSON.stringify(articleId)} must be rejected`);
    const body = await response.json();
    assert.ok(body.issues.some((issue) => issue.path === 'article_id'));
  }
  assert.equal(calls.length, 0);

  for (const articleId of ['20260115-a', '20260115-what-is-a-horizon-2', '  20260115-what-is-a-horizon  ']) {
    const payload = validSubmission();
    payload.article_id = articleId;
    const response = await worker.fetch(apiRequest('/api/feedback', { method: 'POST', origin: SITE_A, cookie, body: payload }), env);
    assert.equal(response.status, 202, `article_id ${JSON.stringify(articleId)} must be accepted`);
  }
});

test('feedback: successful submission dispatches feedback-submitted with normalized payload and returns 202', async (t) => {
  const logs = captureLogs(t);
  const calls = installFetch(t, () => new Response(null, { status: 204 }));
  const cookie = await ownerCookie();
  const submittedAtBefore = Date.now();

  // Whitespace around strings is stripped, mirroring pydantic str_strip_whitespace=True.
  const payload = validSubmission();
  payload.article_id = '  20260115-what-is-a-horizon  ';
  payload.format_version = undefined;
  delete payload.format_version;
  payload.responses[0].question_id = ' q1 ';
  payload.responses[0].selected_option_ids = [' o2 ', 'o3'];
  delete payload.responses[2].selected_option_ids;

  const response = await worker.fetch(apiRequest('/api/feedback', { method: 'POST', origin: SITE_B, cookie, body: payload }), env);

  assert.equal(response.status, 202);
  assert.equal(response.headers.get('Access-Control-Allow-Origin'), SITE_B);
  assert.equal(response.headers.get('Access-Control-Allow-Credentials'), 'true');
  assert.equal(response.headers.get('Cache-Control'), 'no-store');
  const body = await response.json();
  assert.equal(body.ok, true);
  assert.equal(body.queued, true);
  assert.equal(typeof body.message, 'string');
  assert.ok(body.message.length > 0);
  assert.deepEqual(Object.keys(body).sort(), ['message', 'ok', 'queued']);

  assert.equal(calls.length, 1);
  const call = calls[0];
  assert.equal(call.url, DISPATCH_URL);
  assert.equal(call.method, 'POST');
  assert.equal(call.headers.get('Authorization'), `Bearer ${DISPATCH_TOKEN}`);
  assert.equal(call.headers.get('Accept'), 'application/vnd.github+json');
  assert.equal(call.headers.get('X-GitHub-Api-Version'), '2022-11-28');
  assert.ok(call.headers.get('User-Agent'));
  const dispatch = JSON.parse(call.body);
  assert.equal(dispatch.event_type, 'feedback-submitted');
  // Integration contract: the feedback workflow requires top-level github_login === 'Hisou-Tenshi'.
  assert.deepEqual(Object.keys(dispatch.client_payload).sort(), ['github_login', 'submission', 'submitted_at', 'submitted_by']);
  assert.equal(dispatch.client_payload.github_login, OWNER);
  assert.equal(dispatch.client_payload.github_login, 'Hisou-Tenshi');
  assert.equal(dispatch.client_payload.submitted_by, OWNER);
  const submittedAt = Date.parse(dispatch.client_payload.submitted_at);
  assert.ok(submittedAt >= submittedAtBefore && submittedAt <= Date.now());
  assert.deepEqual(dispatch.client_payload.submission, {
    format_version: 1,
    article_id: '20260115-what-is-a-horizon',
    exported_at: '2026-01-15T08:30:00.000Z',
    responses: [
      { question_id: 'q1', confidence_state: 'sure', selected_option_ids: ['o2', 'o3'] },
      { question_id: 'q2', confidence_state: 'guessing', selected_option_ids: [] },
      { question_id: 'q3', confidence_state: 'unknown_unreadable', selected_option_ids: [] },
    ],
  });

  const surface = JSON.stringify(body) + JSON.stringify([...response.headers]) + JSON.stringify(logs);
  assert.ok(!surface.includes(DISPATCH_TOKEN), 'GitHub token must not be exposed');
  assert.ok(!surface.includes(OAUTH_CLIENT_SECRET));
  assert.ok(!call.body.includes(DISPATCH_TOKEN), 'raw GitHub token must not be placed in the payload');
  assert.match(logs.log.join('\n'), /github_dispatch_succeeded/);
});

test('feedback: upstream failure returns 502 dispatch_failed; missing token returns 503 server_not_configured', async (t) => {
  captureLogs(t);
  const cookie = await ownerCookie();

  installFetch(t, () => new Response('{"message":"Internal"}', { status: 500 }));
  const failed = await worker.fetch(apiRequest('/api/feedback', { method: 'POST', origin: SITE_A, cookie, body: validSubmission() }), env);
  assert.equal(failed.status, 502);
  const failedBody = await failed.json();
  assert.equal(failedBody.ok, false);
  assert.equal(failedBody.error, 'dispatch_failed');
  assert.equal(failedBody.message, '暂时无法提交反馈，请稍后重试');

  installFetch(t, () => {
    throw new Error('must not fetch without a token');
  });
  const missing = await worker.fetch(
    apiRequest('/api/feedback', { method: 'POST', origin: SITE_A, cookie, body: validSubmission() }),
    { ...env, GITHUB_DISPATCH_TOKEN: '' },
  );
  assert.equal(missing.status, 503);
  assert.equal((await missing.json()).error, 'server_not_configured');
});

test('feedback: rejected submissions never reach the dispatch endpoint', async (t) => {
  const calls = installFetch(t, () => new Response(null, { status: 204 }));
  const cookie = await ownerCookie();
  const cases = [
    { responses: [] },
    { responses: Array.from({ length: 9 }, (_, i) => ({ question_id: `q${(i % 8) + 1}`, confidence_state: 'sure' })) },
    { responses: [{ question_id: 'q9', confidence_state: 'sure' }] },
    { responses: [{ question_id: 'q1', confidence_state: 'certain' }] },
    { responses: [{ question_id: 'q1', confidence_state: 'sure' }, { question_id: 'q1', confidence_state: 'sure' }] },
    { responses: [{ question_id: 'q1', confidence_state: 'sure', selected_option_ids: ['o1', 'o2', 'o3', 'o4', 'o5', 'o6'] }] },
    { responses: [{ question_id: 'q1', confidence_state: 'sure', selected_option_ids: ['o1', 'o1'] }] },
    { responses: [{ question_id: 'q1', confidence_state: 'sure', selected_option_ids: ['x1'] }] },
    { responses: [{ question_id: 'q1', confidence_state: 'sure', selected_option_ids: 'o1' }] },
    { format_version: 2 },
    { exported_at: 'yesterday' },
    { exported_at: '2026-02-30T10:00:00Z' },
    { exported_at: '2026-01-15T25:00:00Z' },
    { exported_at: 12345 },
  ];
  for (const patch of cases) {
    const payload = { ...validSubmission(), ...patch };
    const response = await worker.fetch(apiRequest('/api/feedback', { method: 'POST', origin: SITE_A, cookie, body: payload }), env);
    assert.equal(response.status, 422, `expected 422 for ${JSON.stringify(patch)}`);
    const body = await response.json();
    assert.equal(body.error, 'validation_failed');
    assert.ok(Array.isArray(body.issues) && body.issues.length > 0);
  }
  assert.equal(calls.length, 0);
});

test('feedback: validateFeedbackSubmission is pure, normalizes output and accepts schema-equivalent inputs', () => {
  const minimal = {
    article_id: '20260115-a',
    exported_at: '2026-01-15 08:30:00',
    responses: [{ question_id: 'q8', confidence_state: 'unknown_unsolvable' }],
  };
  const result = validateFeedbackSubmission(minimal);
  assert.equal(result.ok, true);
  assert.deepEqual(result.value, {
    format_version: 1,
    article_id: '20260115-a',
    exported_at: '2026-01-15 08:30:00',
    responses: [{ question_id: 'q8', confidence_state: 'unknown_unsolvable', selected_option_ids: [] }],
  });
  // Input is not mutated.
  assert.equal(Object.prototype.hasOwnProperty.call(minimal.responses[0], 'selected_option_ids'), false);

  // Offsets and fractional seconds are valid ISO-8601 datetimes.
  for (const exportedAt of ['2026-01-15T08:30:00+08:00', '2026-01-15T08:30:00.123456Z', '2026-01-15T08:30Z', '2024-02-29T00:00:00Z']) {
    const res = validateFeedbackSubmission({ ...minimal, exported_at: exportedAt });
    assert.equal(res.ok, true, `expected exported_at ${exportedAt} to be accepted`);
  }
  // Rejects non-objects, arrays and missing/invalid pieces.
  for (const [input, expectedPath] of [
    [null, ''],
    [[], ''],
    ['str', ''],
    [{ responses: [{ question_id: 'q1', confidence_state: 'sure' }] }, 'article_id'],
    [{ article_id: '20260115-a', responses: [{ question_id: 'q1', confidence_state: 'sure' }] }, 'exported_at'],
    [{ article_id: '20260115-a', exported_at: '2026-01-15T08:30:00Z' }, 'responses'],
    [{ article_id: '20260115-a', exported_at: '2026-01-15T08:30:00Z', responses: ['nope'] }, 'responses[0]'],
    [{ article_id: '20260115-a', exported_at: '2026-01-15T08:30:00Z', responses: [{ question_id: 'q1' }] }, 'responses[0].confidence_state'],
    [{ article_id: 20260115, exported_at: '2026-01-15T08:30:00Z', responses: [] }, 'article_id'],
  ]) {
    const res = validateFeedbackSubmission(input);
    assert.equal(res.ok, false);
    assert.ok(res.issues.some((issue) => issue.path === expectedPath), `expected issue at ${JSON.stringify(expectedPath)} for ${JSON.stringify(input)}`);
  }
  // All eight confidence states/question ids/options pass.
  for (const confidence of ['sure', 'guessing', 'unknown_unreadable', 'unknown_unsolvable']) {
    for (const q of ['q1', 'q5', 'q8']) {
      const res = validateFeedbackSubmission({ ...minimal, responses: [{ question_id: q, confidence_state: confidence, selected_option_ids: ['o1', 'o2', 'o3', 'o4', 'o5'] }] });
      assert.equal(res.ok, true, `${q}/${confidence} should be valid`);
    }
  }
});

/* -------------------------------------------------------------------------- */
/* Manual dispatch (/api/dispatch)                                            */
/* -------------------------------------------------------------------------- */

const manualBody = { dry_run: true, live_llm: false };

test('manual dispatch: owner-only (401 unauthenticated, 403 missing/foreign Origin, 405 non-POST)', async (t) => {
  const calls = installFetch(t, () => {
    throw new Error('must not fetch');
  });
  const cookie = await ownerCookie();

  const unauth = await worker.fetch(apiRequest('/api/dispatch', { method: 'POST', origin: SITE_A, body: manualBody }), env);
  assert.equal(unauth.status, 401);
  assert.equal((await unauth.json()).error, 'not_authenticated');

  const noOrigin = await worker.fetch(apiRequest('/api/dispatch', { method: 'POST', cookie, body: manualBody }), env);
  assert.equal(noOrigin.status, 403);
  assert.equal((await noOrigin.json()).error, 'origin_required');

  const evilOrigin = await worker.fetch(apiRequest('/api/dispatch', { method: 'POST', origin: 'https://evil.example', cookie, body: manualBody }), env);
  assert.equal(evilOrigin.status, 403);
  assert.equal((await evilOrigin.json()).error, 'origin_not_allowed');
  assert.equal(evilOrigin.headers.get('Access-Control-Allow-Origin'), null);

  const get = await worker.fetch(apiRequest('/api/dispatch', { origin: SITE_A, cookie }), env);
  assert.equal(get.status, 405);
  assert.equal(get.headers.get('Allow'), 'POST');
  assert.equal(calls.length, 0);
});

test('manual dispatch: rejects malformed JSON, oversized bodies and invalid parameters without dispatching', async (t) => {
  const calls = installFetch(t, () => {
    throw new Error('must not fetch');
  });
  const cookie = await ownerCookie();

  const malformed = await worker.fetch(apiRequest('/api/dispatch', { method: 'POST', origin: SITE_A, cookie, body: '{bad' }), env);
  assert.equal(malformed.status, 400);
  assert.equal((await malformed.json()).error, 'invalid_json');

  const big = await worker.fetch(apiRequest('/api/dispatch', { method: 'POST', origin: SITE_A, cookie, body: JSON.stringify({ ...manualBody, pad: 'x'.repeat(5000) }) }), env);
  assert.equal(big.status, 413);

  const invalidBodies = [
    {},
    { dry_run: true },
    { live_llm: true },
    { dry_run: 'true', live_llm: false },
    { dry_run: true, live_llm: 0 },
    { dry_run: true, live_llm: false, target_date: '2026-02-30' },
    { dry_run: true, live_llm: false, target_date: '2026-13-01' },
    { dry_run: true, live_llm: false, target_date: '2026-1-1' },
    { dry_run: true, live_llm: false, target_date: '20260101' },
    { dry_run: true, live_llm: false, target_date: '1999-12-31' },
    { dry_run: true, live_llm: false, target_date: '2026-01-01T00:00:00Z' },
    { dry_run: true, live_llm: false, target_date: null },
    { dry_run: true, live_llm: false, source: 'cloudflare-cron' },
    [],
    null,
  ];
  for (const payload of invalidBodies) {
    const response = await worker.fetch(apiRequest('/api/dispatch', { method: 'POST', origin: SITE_A, cookie, body: JSON.stringify(payload) }), env);
    assert.equal(response.status, 422, `expected 422 for ${JSON.stringify(payload)}`);
    const body = await response.json();
    assert.equal(body.error, 'validation_failed');
    assert.ok(body.issues.length > 0);
  }
  assert.equal(calls.length, 0);
});

test('manual dispatch: succeeds for the owner with validated payload, target_date forwarded and 202 response', async (t) => {
  const logs = captureLogs(t);
  const calls = installFetch(t, () => new Response(null, { status: 204 }));
  const cookie = await ownerCookie();

  const response = await worker.fetch(
    apiRequest('/api/dispatch', { method: 'POST', origin: SITE_A, cookie, body: { dry_run: false, live_llm: true, target_date: '2026-12-24' } }),
    env,
  );

  assert.equal(response.status, 202);
  assert.equal(response.headers.get('Access-Control-Allow-Origin'), SITE_A);
  assert.equal(response.headers.get('Access-Control-Allow-Credentials'), 'true');
  const body = await response.json();
  assert.equal(body.ok, true);
  assert.equal(body.queued, true);
  assert.equal(body.dry_run, false);
  assert.equal(body.live_llm, true);
  assert.equal(body.target_date, '2026-12-24');
  assert.ok(!Number.isNaN(Date.parse(body.scheduled_for)));

  assert.equal(calls.length, 1);
  const call = calls[0];
  assert.equal(call.url, DISPATCH_URL);
  assert.equal(call.headers.get('Authorization'), `Bearer ${DISPATCH_TOKEN}`);
  assert.equal(call.headers.get('Accept'), 'application/vnd.github+json');
  assert.equal(call.headers.get('X-GitHub-Api-Version'), '2022-11-28');
  assert.ok(call.headers.get('User-Agent'));
  const dispatch = JSON.parse(call.body);
  assert.equal(dispatch.event_type, 'daily-run');
  assert.equal(dispatch.client_payload.source, 'cloudflare-manual');
  assert.equal(dispatch.client_payload.dry_run, false);
  assert.equal(dispatch.client_payload.live_llm, true);
  assert.equal(dispatch.client_payload.target_date, '2026-12-24');
  assert.equal(dispatch.client_payload.scheduled_for, body.scheduled_for);
  assert.ok(!call.body.includes(DISPATCH_TOKEN));
  assert.ok(!JSON.stringify(logs).includes(DISPATCH_TOKEN));
});

test('manual dispatch: target_date is omitted when not supplied and dry_run may be false', async (t) => {
  const calls = installFetch(t, () => new Response(null, { status: 204 }));
  const cookie = await ownerCookie();
  const response = await worker.fetch(apiRequest('/api/dispatch', { method: 'POST', origin: SITE_B, cookie, body: manualBody }), env);
  assert.equal(response.status, 202);
  const body = await response.json();
  assert.equal(body.dry_run, true);
  assert.equal(body.live_llm, false);
  assert.ok(!('target_date' in body));
  const dispatch = JSON.parse(calls[0].body);
  assert.deepEqual(Object.keys(dispatch.client_payload).sort(), ['dry_run', 'live_llm', 'scheduled_for', 'source']);
  assert.equal(dispatch.client_payload.dry_run, true);
  assert.equal(dispatch.client_payload.live_llm, false);
  assert.equal(dispatch.client_payload.source, 'cloudflare-manual');
});

test('manual dispatch: upstream failure -> 502, missing token -> 503, never leaks the token', async (t) => {
  captureLogs(t);
  const cookie = await ownerCookie();

  installFetch(t, () => new Response('{"message":"Forbidden"}', { status: 403 }));
  const failed = await worker.fetch(apiRequest('/api/dispatch', { method: 'POST', origin: SITE_A, cookie, body: manualBody }), env);
  assert.equal(failed.status, 502);
  const failedBody = await failed.json();
  assert.equal(failedBody.error, 'dispatch_failed');
  assert.ok(!JSON.stringify(failedBody).includes(DISPATCH_TOKEN));

  installFetch(t, () => new Response(null, { status: 204 }));
  const missing = await worker.fetch(
    apiRequest('/api/dispatch', { method: 'POST', origin: SITE_A, cookie, body: manualBody }),
    { ...env, GITHUB_DISPATCH_TOKEN: '' },
  );
  assert.equal(missing.status, 503);
  assert.equal((await missing.json()).error, 'server_not_configured');
});

test('manual dispatch: validateManualDispatchPayload accepts real calendar dates incl. leap days', () => {
  assert.deepEqual(validateManualDispatchPayload({ dry_run: true, live_llm: false, target_date: '2024-02-29' }), {
    ok: true,
    value: { dry_run: true, live_llm: false, target_date: '2024-02-29' },
  });
  assert.deepEqual(validateManualDispatchPayload({ dry_run: false, live_llm: true }), {
    ok: true,
    value: { dry_run: false, live_llm: true },
  });
  assert.equal(validateManualDispatchPayload({ dry_run: true, live_llm: false, target_date: '2025-02-29' }).ok, false);
  assert.equal(validateManualDispatchPayload({ dry_run: true, live_llm: false, target_date: '2026-04-31' }).ok, false);
  assert.equal(validateManualDispatchPayload({ dry_run: true, live_llm: false, target_date: '2101-01-01' }).ok, false);
});

/* -------------------------------------------------------------------------- */
/* Misc                                                                       */
/* -------------------------------------------------------------------------- */

test('http: non-Error exceptions still produce a safe JSON 500 through handleFetch', async (t) => {
  const logs = captureLogs(t);
  // Force the config lookup to throw by passing a hostile env getter.
  const hostileEnv = {};
  Object.defineProperty(hostileEnv, 'GITHUB_REPO', {
    enumerable: true,
    get() {
      throw new Error('boom with ghp_unit_test_dispatch_token_do_not_leak');
    },
  });
  const response = await handleFetch(apiRequest('/healthz'), hostileEnv);
  assert.equal(response.status, 500);
  const body = await response.json();
  assert.equal(body.ok, false);
  assert.equal(body.error, 'internal_error');
  assert.ok(!JSON.stringify(body).includes(DISPATCH_TOKEN));
  assert.match(JSON.stringify(logs.error), /unhandled_error/);
  assert.ok(!logs.error.join('\n').includes(DISPATCH_TOKEN));
});

test('survey v2 forwards only validated ratings and exclusive multiselects', async (t) => {
  const calls = installFetch(t, () => new Response(null, {status: 204}));
  const cookie = await ownerCookie();
  const {article_id, exported_at} = validSubmission();
  const survey = {familiarity: {medicine_health: 2, math_natural_sciences: 4},
    knowledge: 4, language: 2, understanding: 5, gain: 4, depth: 5, curiosity: 3,
    issues: ['none'], changes: ['principles', 'transfer']};
  const data = {article_id, exported_at, format_version: 2, survey};
  const submit = (body) => worker.fetch(apiRequest('/api/feedback', {
    method: 'POST', origin: SITE_A, cookie, body,
  }), env);
  assert.equal((await submit(data)).status, 202);
  assert.deepEqual(JSON.parse(calls[0].body).client_payload.submission, data);
  for (const bad of [{knowledge: true}, {gain: 6}, {depth: 0}, {understanding: '2'},
    {familiarity: {}}, {familiarity: {a1: 0}}, {issues: ['none', 'limits']},
    {changes: ['none', 'facts']}, {changes: ['facts', 'facts']}, {issues: ['anything']},
    {curiosity: null}, {score: 2}, {changes: []}]) {
    assert.equal((await submit({...data, survey: {...survey, ...bad}})).status, 422);
  }
  assert.equal((await submit({...data, exported_at: '2026-12-31T00:00:00'})).status, 422);
  assert.equal((await submit({...data, responses: []})).status, 422);
  assert.equal(calls.length, 1);
});
