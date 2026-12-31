/**
 * cee-horizons-feedback — Cloudflare Worker for the Cognitive Evolution Engine.
 *
 * Responsibilities
 *   1. Cron Trigger (`0 20 * * *` UTC = 04:00 Asia/Shanghai) -> GitHub `repository_dispatch` (`daily-run`).
 *   2. GitHub OAuth web flow restricted to the repository owner -> HMAC-signed session cookie.
 *   3. Owner-only feedback intake -> GitHub `repository_dispatch` (`feedback-submitted`) with
 *      client_payload `{github_login, submission, submitted_by, submitted_at}`.
 *   4. Owner-only manual `daily-run` dispatch for the UI / ops.
 *
 * Runtime constraints: Web APIs only (fetch, Web Crypto, URL, Headers, btoa/atob, TextEncoder).
 * No Node.js built-ins, no third-party runtime dependencies. The GitHub access token never leaves
 * this Worker. The optional tab-bound fallback is limited to identity and feedback.
 */

import surveySpec from '../../src/cognitive_engine/schemas/survey.json' with { type: 'json' };

const SERVICE_NAME = 'cee-horizons-feedback';
const USER_AGENT = 'cee-horizons-feedback-worker (+https://github.com/Hisou-Tenshi/cognitive-evolution-engine)';
const GITHUB_API = 'https://api.github.com';
const GITHUB_API_VERSION = '2022-11-28';
const GITHUB_ACCEPT = 'application/vnd.github+json';
const GITHUB_AUTHORIZE_URL = 'https://github.com/login/oauth/authorize';
const GITHUB_TOKEN_URL = 'https://github.com/login/oauth/access_token';

import {
  SESSION_COOKIE,
  STATE_COOKIE,
  SESSION_TTL_SECONDS,
  STATE_TTL_SECONDS,
  MAX_FEEDBACK_BYTES,
  MAX_DISPATCH_BYTES,
} from './constants.js';

const MAX_RETURN_TO_LENGTH = 2048;
const MAX_TOKEN_LENGTH = 4096;
const UPSTREAM_TIMEOUT_MS = 10_000;

const DEFAULT_SITE_ORIGINS = ['https://hisoutenshi.uk', 'https://hisou-tenshi.github.io'];
const DEFAULT_GITHUB_REPO = 'Hisou-Tenshi/cognitive-evolution-engine';
const DEFAULT_ALLOWED_GITHUB_LOGIN = 'Hisou-Tenshi';

const encoder = new TextEncoder();
const strictDecoder = new TextDecoder('utf-8', { fatal: true });

/* -------------------------------------------------------------------------- */
/* Configuration                                                              */
/* -------------------------------------------------------------------------- */

function loopbackHost(hostname) {
  return hostname === 'localhost' || hostname === '127.0.0.1' || hostname === '[::1]' || hostname === '::1';
}

/**
 * Parse SITE_ORIGINS (comma-separated) into normalized origins. Invalid entries are dropped;
 * plain http is accepted only for localhost/loopback development origins.
 */
export function parseSiteOrigins(raw) {
  const candidates =
    typeof raw === 'string' && raw.trim() !== '' ? raw.split(',') : DEFAULT_SITE_ORIGINS.slice();
  const origins = [];
  for (const candidate of candidates) {
    const value = String(candidate).trim();
    if (!value) continue;
    let url;
    try {
      url = new URL(value);
    } catch {
      continue;
    }
    if (url.protocol !== 'https:' && url.protocol !== 'http:') continue;
    if (url.protocol === 'http:' && !loopbackHost(url.hostname)) continue;
    if (!origins.includes(url.origin)) origins.push(url.origin);
  }
  return origins.length > 0 ? origins : DEFAULT_SITE_ORIGINS.slice();
}

function plainEnvString(value) {
  return typeof value === 'string' ? value.trim() : '';
}

/**
 * Resolve the Worker configuration from `env`. Non-secret values fall back to safe defaults;
 * a missing/weak SESSION_SECRET disables the OAuth/session features (never signs with a weak key).
 */
export function getConfig(env = {}) {
  const e = env && typeof env === 'object' ? env : {};
  const repoRaw = plainEnvString(e.GITHUB_REPO);
  const githubRepo = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repoRaw) ? repoRaw : DEFAULT_GITHUB_REPO;
  const allowedLogin = plainEnvString(e.ALLOWED_GITHUB_LOGIN) || DEFAULT_ALLOWED_GITHUB_LOGIN;
  const rawSiteOrigins = typeof e.SITE_ORIGINS === 'string' ? e.SITE_ORIGINS : '';
  const siteOrigins = parseSiteOrigins(rawSiteOrigins);

  const rawSessionSecret = typeof e.SESSION_SECRET === 'string' ? e.SESSION_SECRET : '';
  const sessionSecret = rawSessionSecret.length >= 32 ? rawSessionSecret : '';

  let oauthRedirectUri = '';
  const rawRedirect = plainEnvString(e.OAUTH_REDIRECT_URI);
  if (rawRedirect) {
    try {
      const parsed = new URL(rawRedirect);
      if (parsed.protocol === 'https:' || (parsed.protocol === 'http:' && loopbackHost(parsed.hostname))) {
        oauthRedirectUri = parsed.toString();
      }
    } catch {
      oauthRedirectUri = '';
    }
  }

  return {
    githubRepo,
    allowedLogin,
    siteOrigins,
    githubDispatchToken: typeof e.GITHUB_DISPATCH_TOKEN === 'string' ? e.GITHUB_DISPATCH_TOKEN.trim() : '',
    oauthClientId: plainEnvString(e.GITHUB_OAUTH_CLIENT_ID),
    oauthClientSecret: typeof e.GITHUB_OAUTH_CLIENT_SECRET === 'string' ? e.GITHUB_OAUTH_CLIENT_SECRET : '',
    oauthRedirectUri,
    sessionSecret,
  };
}

/* -------------------------------------------------------------------------- */
/* Structured logging (never logs secrets, OAuth codes or tokens)             */
/* -------------------------------------------------------------------------- */

function logEvent(level, event, fields = {}) {
  const entry = { ts: new Date().toISOString(), level, service: SERVICE_NAME, event, ...fields };
  let line;
  try {
    line = JSON.stringify(entry);
  } catch {
    line = JSON.stringify({ ts: entry.ts, level, service: SERVICE_NAME, event });
  }
  if (level === 'error') console.error(line);
  else if (level === 'warn') console.warn(line);
  else console.log(line);
}

function sanitizeError(err, secrets = []) {
  let text = err && typeof err === 'object' ? `${err.name || 'Error'}: ${err.message || ''}` : String(err);
  for (const secret of secrets) {
    if (typeof secret === 'string' && secret.length >= 4) text = text.split(secret).join('[redacted]');
  }
  // Defense in depth: redact anything that looks like a GitHub token even when it is not one of
  // the configured secrets (e.g. an upstream library error that echoes a credential).
  text = text.replace(/\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{8,}\b/g, '[redacted]');
  text = text.replace(/\b(?:Bearer|token)\s+[A-Za-z0-9._~+/=-]{16,}/gi, 'Bearer [redacted]');
  return text.slice(0, 300);
}

/* -------------------------------------------------------------------------- */
/* HTTP helpers: security headers, CORS, JSON / redirect responses            */
/* -------------------------------------------------------------------------- */

function makeHeaders({ origin = null, cfg = null, headers = {}, cookies = [], contentType = null } = {}) {
  const h = new Headers();
  h.set('Cache-Control', 'no-store');
  h.set('X-Content-Type-Options', 'nosniff');
  h.set('X-Frame-Options', 'DENY');
  h.set('Referrer-Policy', 'no-referrer');
  h.set('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'");
  h.set('Strict-Transport-Security', 'max-age=31536000; includeSubDomains');
  h.set('Permissions-Policy', 'camera=(), microphone=(), geolocation=()');
  if (contentType) h.set('Content-Type', contentType);
  if (origin && cfg && cfg.siteOrigins.includes(origin)) {
    h.set('Access-Control-Allow-Origin', origin);
    h.set('Access-Control-Allow-Credentials', 'true');
  }
  h.set('Vary', 'Origin');
  for (const [key, value] of Object.entries(headers)) h.set(key, value);
  for (const cookie of cookies) h.append('Set-Cookie', cookie);
  return h;
}

function jsonResponse(body, { status = 200, origin = null, cfg = null, headers = {}, cookies = [] } = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: makeHeaders({ origin, cfg, headers, cookies, contentType: 'application/json; charset=utf-8' }),
  });
}

function errorResponse(status, error, message, { origin = null, cfg = null, headers = {}, issues = undefined } = {}) {
  const body = { ok: false, error, message };
  if (issues) body.issues = issues;
  return jsonResponse(body, { status, origin, cfg, headers });
}

function methodNotAllowed(allowed, origin, cfg) {
  return errorResponse(405, 'method_not_allowed', '请求方法不允许', {
    origin,
    cfg,
    headers: { Allow: allowed.join(', ') },
  });
}

function redirectResponse(location, { status = 302, origin = null, cfg = null, cookies = [] } = {}) {
  return new Response(null, { status, headers: makeHeaders({ origin, cfg, cookies, headers: { Location: location } }) });
}

function handlePreflight(request, cfg) {
  const origin = request.headers.get('Origin');
  if (!origin || !cfg.siteOrigins.includes(origin)) {
    return errorResponse(403, 'origin_not_allowed', '来源站点不在允许列表中', { origin, cfg });
  }
  return new Response(null, {
    status: 204,
    headers: makeHeaders({
      origin,
      cfg,
      headers: {
        'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
        'Access-Control-Allow-Headers': 'Content-Type, Authorization',
        'Access-Control-Max-Age': '86400',
      },
    }),
  });
}

/* -------------------------------------------------------------------------- */
/* Cookie helpers                                                             */
/* -------------------------------------------------------------------------- */

export function parseCookies(header) {
  const out = Object.create(null);
  if (typeof header !== 'string' || header.length === 0) return out;
  for (const part of header.split(';')) {
    const idx = part.indexOf('=');
    if (idx < 0) continue;
    const name = part.slice(0, idx).trim();
    if (!name || Object.prototype.hasOwnProperty.call(out, name)) continue;
    const raw = part.slice(idx + 1).trim();
    try {
      out[name] = decodeURIComponent(raw);
    } catch {
      out[name] = raw;
    }
  }
  return out;
}

/** All cookies are HttpOnly, Secure and SameSite=None (the dashboard is on a different origin). */
function buildCookie(name, value, { maxAge, path }) {
  return `${name}=${value}; Path=${path}; Max-Age=${maxAge}; HttpOnly; Secure; SameSite=None`;
}

function clearCookie(name, path) {
  return buildCookie(name, '', { maxAge: 0, path });
}

/* -------------------------------------------------------------------------- */
/* Web Crypto helpers: base64url, HMAC-SHA256, signed tokens                  */
/* -------------------------------------------------------------------------- */

function bytesToBase64Url(bytes) {
  let binary = '';
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  }
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function base64UrlToBytes(text) {
  if (typeof text !== 'string' || !/^[A-Za-z0-9_-]*$/.test(text)) throw new Error('invalid base64url');
  const padded = text.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (text.length % 4)) % 4);
  const binary = atob(padded);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

async function importHmacKey(secret) {
  return crypto.subtle.importKey('raw', encoder.encode(secret), { name: 'HMAC', hash: 'SHA-256' }, false, [
    'sign',
    'verify',
  ]);
}

export async function hmacSign(secret, data) {
  const key = await importHmacKey(secret);
  const signature = await crypto.subtle.sign('HMAC', key, encoder.encode(data));
  return bytesToBase64Url(new Uint8Array(signature));
}

export async function hmacVerify(secret, data, signatureBase64Url) {
  try {
    const key = await importHmacKey(secret);
    const signature = base64UrlToBytes(signatureBase64Url);
    return await crypto.subtle.verify('HMAC', key, signature, encoder.encode(data));
  } catch {
    return false;
  }
}

// Token envelope: v1.<base64url(JSON claims)>.<base64url(HMAC-SHA256(secret, "v1.<payload>"))>
async function signToken(secret, claims) {
  const payload = bytesToBase64Url(encoder.encode(JSON.stringify(claims)));
  const data = `v1.${payload}`;
  const signature = await hmacSign(secret, data);
  return `${data}.${signature}`;
}

async function verifyToken(secret, token) {
  if (typeof secret !== 'string' || secret.length === 0) return null;
  if (typeof token !== 'string' || token.length === 0 || token.length > MAX_TOKEN_LENGTH) return null;
  const parts = token.split('.');
  if (parts.length !== 3 || parts[0] !== 'v1') return null;
  const data = `${parts[0]}.${parts[1]}`;
  const valid = await hmacVerify(secret, data, parts[2]);
  if (!valid) return null;
  let claims;
  try {
    claims = JSON.parse(strictDecoder.decode(base64UrlToBytes(parts[1])));
  } catch {
    return null;
  }
  return isPlainObject(claims) ? claims : null;
}

function epochSeconds(nowMs) {
  return Math.floor(nowMs / 1000);
}

/** Create the signed session cookie value. `user` needs `login` (and optionally `avatar_url`). */
export async function createSessionToken(secret, user, nowMs = Date.now()) {
  if (typeof secret !== 'string' || secret.length < 32) return null;
  if (!user || typeof user.login !== 'string' || user.login.length === 0) return null;
  const iat = epochSeconds(nowMs);
  const claims = {
    login: user.login,
    avatar_url: typeof user.avatar_url === 'string' ? user.avatar_url : '',
    iat,
    exp: iat + SESSION_TTL_SECONDS,
  };
  return signToken(secret, claims);
}

/** Verify a session cookie value. Returns `{login, avatar_url, exp}` or null when invalid/expired. */
export async function verifySessionToken(secret, token, nowMs = Date.now()) {
  if (typeof secret !== 'string' || secret.length < 32) return null;
  const claims = await verifyToken(secret, token);
  if (!claims) return null;
  const nowSec = epochSeconds(nowMs);
  if (typeof claims.exp !== 'number' || !Number.isFinite(claims.exp) || claims.exp <= nowSec) return null;
  if (typeof claims.iat !== 'number' || !Number.isFinite(claims.iat) || claims.iat > nowSec + 60) return null;
  if (typeof claims.login !== 'string' || claims.login.length === 0 || claims.login.length > 100) return null;
  if (claims.avatar_url !== undefined) {
    if (typeof claims.avatar_url !== 'string' || claims.avatar_url.length > 512) return null;
    if (claims.avatar_url !== '' && !/^https:\/\/[^\s]+$/i.test(claims.avatar_url)) return null;
  }
  return { login: claims.login, avatar_url: typeof claims.avatar_url === 'string' ? claims.avatar_url : '', exp: claims.exp };
}

/** Create the signed OAuth state cookie value carrying the CSRF state and the return URL. */
export async function createStateToken(secret, { state, returnTo }, nowMs = Date.now()) {
  if (typeof secret !== 'string' || secret.length === 0) return null;
  if (typeof state !== 'string' || state.length === 0) return null;
  const iat = epochSeconds(nowMs);
  return signToken(secret, { state, returnTo, iat, exp: iat + STATE_TTL_SECONDS });
}

/** Verify the OAuth state cookie value. Returns `{state, returnTo, exp}` or null. */
export async function verifyStateToken(secret, token, nowMs = Date.now()) {
  if (typeof secret !== 'string' || secret.length < 32) return null;
  const claims = await verifyToken(secret, token);
  if (!claims) return null;
  const nowSec = epochSeconds(nowMs);
  if (typeof claims.exp !== 'number' || !Number.isFinite(claims.exp) || claims.exp <= nowSec) return null;
  if (typeof claims.iat !== 'number' || !Number.isFinite(claims.iat) || claims.iat > nowSec + 60) return null;
  if (typeof claims.state !== 'string' || claims.state.length < 20) return null;
  if (typeof claims.returnTo !== 'string') return null;
  return { state: claims.state, returnTo: claims.returnTo, exp: claims.exp };
}

export function generateState() {
  return bytesToBase64Url(crypto.getRandomValues(new Uint8Array(32)));
}

function timingSafeEqualStrings(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string') return false;
  const ab = encoder.encode(a);
  const bb = encoder.encode(b);
  if (ab.length !== bb.length) return false;
  let diff = 0;
  for (let i = 0; i < ab.length; i += 1) diff |= ab[i] ^ bb[i];
  return diff === 0;
}

/* -------------------------------------------------------------------------- */
/* URL allowlisting                                                           */
/* -------------------------------------------------------------------------- */

function defaultReturnTo(cfg) {
  return `${cfg.siteOrigins[0]}/`;
}

/**
 * Allowlist a post-login / post-logout destination. Accepts absolute URLs on a SITE_ORIGINS
 * origin and site-relative paths (resolved against the first allowed origin). Returns the
 * normalized absolute URL, or null when the value is not safe.
 */
export function safeReturnTo(raw, siteOrigins) {
  if (typeof raw !== 'string') return null;
  const value = raw.trim();
  if (!value || value.length > MAX_RETURN_TO_LENGTH) return null;
  if (/[\u0000-\u001f\u007f]/.test(value)) return null;
  if (!Array.isArray(siteOrigins) || siteOrigins.length === 0) return null;
  let url;
  try {
    url = new URL(value, `${siteOrigins[0]}/`);
  } catch {
    return null;
  }
  if (url.protocol !== 'https:' && url.protocol !== 'http:') return null;
  if (url.username !== '' || url.password !== '') return null;
  if (!siteOrigins.includes(url.origin)) return null;
  return url.toString();
}

function authErrorLocation(returnTo, code) {
  try {
    const target = new URL(returnTo);
    target.searchParams.set('auth_error', code);
    return target.toString();
  } catch {
    return returnTo;
  }
}

function stripAuthError(returnTo) {
  try {
    const target = new URL(returnTo);
    target.searchParams.delete('auth_error');
    return target.toString();
  } catch {
    return returnTo;
  }
}

function oauthRedirectUri(request, cfg) {
  if (cfg.oauthRedirectUri) return cfg.oauthRedirectUri;
  return new URL('/api/auth/callback', request.url).origin + '/api/auth/callback';
}

function sanitizeAvatarUrl(value) {
  if (typeof value !== 'string') return '';
  if (value.length > 512 || !value.startsWith('https://')) return '';
  try {
    const url = new URL(value);
    return url.protocol === 'https:' ? url.toString() : '';
  } catch {
    return '';
  }
}

/* -------------------------------------------------------------------------- */
/* GitHub REST API                                                            */
/* -------------------------------------------------------------------------- */

function githubHeaders(token, extra = {}) {
  return {
    Authorization: `Bearer ${token}`,
    Accept: GITHUB_ACCEPT,
    'X-GitHub-Api-Version': GITHUB_API_VERSION,
    'User-Agent': USER_AGENT,
    ...extra,
  };
}

/**
 * Send a `repository_dispatch` event. Never throws; returns `{ok:true, upstream_status}` or
 * `{ok:false, error:'server_not_configured'|'dispatch_failed'}`. Structured errors go to the
 * Worker logs without the token or payload.
 */
export async function dispatchRepositoryEvent(env, { eventType, clientPayload }) {
  const cfg = getConfig(env);
  if (!cfg.githubDispatchToken) {
    logEvent('error', 'github_dispatch_not_configured', { event_type: eventType, detail: 'GITHUB_DISPATCH_TOKEN is missing' });
    return { ok: false, error: 'server_not_configured' };
  }
  const url = `${GITHUB_API}/repos/${cfg.githubRepo}/dispatches`;
  const body = JSON.stringify({ event_type: eventType, client_payload: clientPayload });
  let response;
  try {
    response = await fetch(url, {
      method: 'POST',
      headers: githubHeaders(cfg.githubDispatchToken, { 'Content-Type': 'application/json' }),
      body,
      signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
    });
  } catch (err) {
    logEvent('error', 'github_dispatch_network_error', {
      event_type: eventType,
      repository: cfg.githubRepo,
      error: sanitizeError(err, [cfg.githubDispatchToken, cfg.oauthClientSecret, cfg.sessionSecret]),
    });
    return { ok: false, error: 'dispatch_failed' };
  }
  if (!response.ok) {
    logEvent('error', 'github_dispatch_failed', {
      event_type: eventType,
      repository: cfg.githubRepo,
      upstream_status: response.status,
    });
    return { ok: false, error: 'dispatch_failed', upstream_status: response.status };
  }
  logEvent('info', 'github_dispatch_succeeded', {
    event_type: eventType,
    repository: cfg.githubRepo,
    upstream_status: response.status,
  });
  return { ok: true, upstream_status: response.status };
}

async function exchangeOAuthCode(cfg, code, redirectUri) {
  let response;
  try {
    response = await fetch(GITHUB_TOKEN_URL, {
      method: 'POST',
      headers: {
        Accept: 'application/json',
        'Content-Type': 'application/json',
        'User-Agent': USER_AGENT,
      },
      body: JSON.stringify({
        client_id: cfg.oauthClientId,
        client_secret: cfg.oauthClientSecret,
        code,
        redirect_uri: redirectUri,
      }),
      signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
    });
  } catch (err) {
    logEvent('error', 'oauth_token_exchange_network_error', {
      error: sanitizeError(err, [cfg.oauthClientSecret, code]),
    });
    return { ok: false };
  }
  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }
  const accessToken = data && typeof data.access_token === 'string' ? data.access_token : '';
  if (!response.ok || !accessToken || (data && data.error)) {
    logEvent('warn', 'oauth_token_exchange_failed', {
      upstream_status: response.status,
      github_error: data && typeof data.error === 'string' ? data.error.slice(0, 60) : 'none',
    });
    return { ok: false };
  }
  return { ok: true, accessToken };
}

async function fetchOAuthUser(cfg, accessToken) {
  let response;
  try {
    response = await fetch(`${GITHUB_API}/user`, {
      headers: githubHeaders(accessToken),
      signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
    });
  } catch (err) {
    logEvent('error', 'oauth_user_fetch_network_error', { error: sanitizeError(err, [accessToken]) });
    return { ok: false };
  }
  if (!response.ok) {
    logEvent('warn', 'oauth_user_fetch_failed', { upstream_status: response.status });
    return { ok: false };
  }
  let user = null;
  try {
    user = await response.json();
  } catch {
    user = null;
  }
  if (!user || typeof user.login !== 'string' || user.login.length === 0 || user.login.length > 100) {
    return { ok: false };
  }
  return { ok: true, user };
}

/* -------------------------------------------------------------------------- */
/* Request body + schema validation (mirrors src/cognitive_engine/schemas/feedback.py) */
/* -------------------------------------------------------------------------- */

function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function hasOwn(obj, key) {
  return Object.prototype.hasOwnProperty.call(obj, key);
}

export async function readJsonRequest(request, maxBytes) {
  const contentType = (request.headers.get('Content-Type') || '').trim();
  if (!/^application\/json(?:\s*;|$)/i.test(contentType)) {
    return { ok: false, status: 415, error: 'unsupported_media_type', message: 'Content-Type 必须为 application/json' };
  }
  const declaredLength = request.headers.get('Content-Length');
  if (declaredLength !== null) {
    const n = Number(declaredLength);
    if (Number.isFinite(n) && n > maxBytes) {
      return { ok: false, status: 413, error: 'payload_too_large', message: '请求体过大' };
    }
  }
  let bytes;
  if (request.body) {
    const reader = request.body.getReader();
    const chunks = [];
    let total = 0;
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        if (!value || value.byteLength === 0) continue;
        total += value.byteLength;
        if (total > maxBytes) {
          try {
            await reader.cancel();
          } catch {
            /* ignore cancel errors */
          }
          return { ok: false, status: 413, error: 'payload_too_large', message: '请求体过大' };
        }
        chunks.push(value);
      }
    } catch {
      return { ok: false, status: 400, error: 'invalid_body', message: '无法读取请求体' };
    }
    bytes = new Uint8Array(total);
    let offset = 0;
    for (const chunk of chunks) {
      bytes.set(chunk, offset);
      offset += chunk.byteLength;
    }
  } else {
    bytes = new Uint8Array(0);
  }
  let text;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch {
    return { ok: false, status: 400, error: 'invalid_encoding', message: '请求体必须为 UTF-8 编码' };
  }
  if (!text.trim()) {
    return { ok: false, status: 400, error: 'invalid_json', message: '请求体必须为合法 JSON' };
  }
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    return { ok: false, status: 400, error: 'invalid_json', message: '请求体必须为合法 JSON' };
  }
  return { ok: true, data };
}

// FeedbackSubmission.article_id pattern (schemas/feedback.py ART_RE).
const ARTICLE_ID_RE = /^\d{8}-[a-z0-9]+(?:-[a-z0-9]+)*$/;
// Conservative safe charset required for ids before they are embedded in the client_payload.
const SAFE_ARTICLE_ID_RE = /^[A-Za-z0-9._-]+$/;
const QUESTION_ID_RE = /^q[1-8]$/;
const OPTION_ID_RE = /^o[1-5]$/;
const CONFIDENCE_STATES = new Set(['sure', 'guessing', 'unknown_unreadable', 'unknown_unsolvable']);
const SURVEY_TOP_LEVEL_KEYS = new Set(['format_version', 'article_id', 'exported_at', 'survey']);
const SURVEY_SCORES = Object.keys(surveySpec.scales).filter(k => k !== 'familiarity');
const SURVEY_GROUPS = {
  issues: new Set(Object.values(surveySpec.issues).flatMap(Object.keys)),
  changes: new Set(Object.keys(surveySpec.changes)),
};

function validateSurvey(survey, add) {
  const validScore = n => Number.isInteger(n) && n >= 1 && n <= 5;
  if (!isPlainObject(survey)) return add('survey', 'expected object');
  const allowed = new Set(['familiarity', ...SURVEY_SCORES, ...Object.keys(SURVEY_GROUPS)]);
  for (const key of Object.keys(survey)) {
    if (!allowed.has(key)) add('survey.' + key, 'unexpected property');
  }
  const domains = survey.familiarity;
  if (!isPlainObject(domains) || !Object.keys(domains).length || Object.keys(domains).length > 4 ||
      Object.entries(domains).some(([k, n]) => !/^[a-z][a-z0-9_]{1,63}$/.test(k) || !validScore(n))) {
    add('survey.familiarity', 'expected 1 to 4 discipline scores');
  }
  const out = {familiarity: domains};
  for (const key of SURVEY_SCORES) {
    if (!validScore(survey[key])) add('survey.' + key, 'expected a score from 1 to 5');
    out[key] = survey[key];
  }
  for (const [key, choices] of Object.entries(SURVEY_GROUPS)) {
    const group = survey[key];
    if (!Array.isArray(group) || !group.length || new Set(group).size !== group.length ||
        group.some(x => x === 'none' ? group.length !== 1 : !choices.has(x))) {
      add('survey.' + key, 'expected distinct choices or none alone');
    } else {
      out[key] = [...group];
    }
  }
  return out;
}

const FEEDBACK_TOP_LEVEL_KEYS = new Set(['format_version', 'article_id', 'exported_at', 'responses', 'difficulty_ratings']);
const RATING_FIELDS = ['knowledge_difficulty', 'language_difficulty'];
const FEEDBACK_RESPONSE_KEYS = new Set(['question_id', 'confidence_state', 'selected_option_ids']);
const MANUAL_DISPATCH_KEYS = new Set(['dry_run', 'live_llm', 'target_date']);
const ISO_EXPORTED_AT_RE =
  /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,9}))?)?(Z|[+-]\d{2}:?\d{2})?)?$/;

function daysInMonth(year, month) {
  if (month === 2) {
    const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
    return leap ? 29 : 28;
  }
  return [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1];
}

function isCalendarDate(year, month, day) {
  if (!Number.isInteger(year) || !Number.isInteger(month) || !Number.isInteger(day)) return false;
  if (year < 1 || year > 9999 || month < 1 || month > 12) return false;
  return day >= 1 && day <= daysInMonth(year, month);
}

function isValidExportedAt(value, requireZone = false) {
  const match = ISO_EXPORTED_AT_RE.exec(value);
  if (!match) return false;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  if (requireZone && !match[8]) return false;
  if (!isCalendarDate(year, month, day)) return false;
  if (match[4] !== undefined) {
    const hour = Number(match[4]);
    const minute = Number(match[5]);
    const second = match[6] !== undefined ? Number(match[6]) : 0;
    if (hour > 23 || minute > 59 || second > 59) return false;
    const zone = match[8];
    if (zone && zone !== 'Z') {
      const digits = zone.slice(1).replace(':', '');
      const zoneHour = Number(digits.slice(0, 2));
      const zoneMinute = Number(digits.slice(2, 4));
      if (zoneHour > 23 || zoneMinute > 59) return false;
    }
  }
  return true;
}

/**
 * Strict validator mirroring `FeedbackSubmission` (extra="forbid", str_strip_whitespace=True):
 *   {format_version?: 1, article_id: YYYYMMDD-slug, exported_at: ISO-8601, responses: FeedbackResponse[1..8], difficulty_ratings?: DifficultyRatings | null}
 *   FeedbackResponse = {question_id: q1..q8, confidence_state: one of 4, selected_option_ids?: o1..o5[] (<=5, unique)}
 * Returns `{ok:true, value}` with a freshly built normalized object, or `{ok:false, issues}`.
 */
export function validateFeedbackSubmission(input) {
  const issues = [];
  const add = (path, message) => {
    if (issues.length < 25) issues.push({ path, message });
  };
  if (!isPlainObject(input)) {
    return { ok: false, issues: [{ path: '', message: 'submission must be a JSON object' }] };
  }
  const v2 = input.format_version === 2;
  const keys = v2 ? SURVEY_TOP_LEVEL_KEYS : FEEDBACK_TOP_LEVEL_KEYS;
  for (const key of Object.keys(input)) {
    if (!keys.has(key)) add(key, 'unexpected property');
  }

  const out = { format_version: 1, article_id: '', exported_at: '', responses: [] };

  if (!v2 && hasOwn(input, 'format_version')) {
    if (input.format_version !== 1) add('format_version', 'must be 1');
  }

  if (typeof input.article_id !== 'string') {
    add('article_id', 'must be a string');
  } else {
    const articleId = input.article_id.trim();
    if (articleId.length > 128 || !SAFE_ARTICLE_ID_RE.test(articleId)) {
      add('article_id', 'contains unsupported characters; allowed: [A-Za-z0-9._-]+');
    } else if (!ARTICLE_ID_RE.test(articleId)) {
      add('article_id', 'must match the article id format YYYYMMDD-slug (lowercase letters, digits, hyphens)');
    } else {
      out.article_id = articleId;
    }
  }

  if (typeof input.exported_at !== 'string') {
    add('exported_at', 'must be an ISO-8601 datetime string');
  } else {
    const exportedAt = input.exported_at.trim();
    if (exportedAt.length > 64 || !isValidExportedAt(exportedAt, v2)) {
      add('exported_at', 'must be an ISO-8601 datetime string');
    } else {
      out.exported_at = exportedAt;
    }
  }

  if (v2) {
    const survey = validateSurvey(input.survey, add);
    if (issues.length) return {ok: false, issues};
    return {ok: true, value: {
      format_version: 2, article_id: out.article_id, exported_at: out.exported_at, survey,
    }};
  }
  if (hasOwn(input, 'difficulty_ratings') && input.difficulty_ratings !== null) {
    const ratings = input.difficulty_ratings;
    if (!isPlainObject(ratings)) {
      add('difficulty_ratings', 'must be an object or null');
    } else {
      for (const key of Object.keys(ratings)) {
        if (!RATING_FIELDS.includes(key)) add(`difficulty_ratings.${key}`, 'unexpected property');
      }
      out.difficulty_ratings = {};
      for (const key of RATING_FIELDS) {
        const value = ratings[key];
        if (!hasOwn(ratings, key) || !Number.isInteger(value) || value < 1 || value > 5) {
          add(`difficulty_ratings.${key}`, 'must be an integer from 1 to 5');
        } else {
          out.difficulty_ratings[key] = value;
        }
      }
    }
  }

  if (!Array.isArray(input.responses)) {
    add('responses', 'must be an array');
  } else {
    if (input.responses.length < 1 || input.responses.length > 8) {
      add('responses', 'must contain between 1 and 8 responses');
    }
    const seenQuestionIds = new Set();
    input.responses.forEach((raw, index) => {
      const base = `responses[${index}]`;
      if (!isPlainObject(raw)) {
        add(base, 'must be an object');
        return;
      }
      for (const key of Object.keys(raw)) {
        if (!FEEDBACK_RESPONSE_KEYS.has(key)) add(`${base}.${key}`, 'unexpected property');
      }
      const item = { question_id: '', confidence_state: '', selected_option_ids: [] };

      if (typeof raw.question_id !== 'string') {
        add(`${base}.question_id`, 'must be a string');
      } else {
        const questionId = raw.question_id.trim();
        if (!QUESTION_ID_RE.test(questionId)) {
          add(`${base}.question_id`, 'must match q1..q8');
        } else if (seenQuestionIds.has(questionId)) {
          add(`${base}.question_id`, 'duplicate question_id');
        } else {
          seenQuestionIds.add(questionId);
          item.question_id = questionId;
        }
      }

      if (typeof raw.confidence_state !== 'string' || !CONFIDENCE_STATES.has(raw.confidence_state.trim())) {
        add(`${base}.confidence_state`, 'must be one of sure, guessing, unknown_unreadable, unknown_unsolvable');
      } else {
        item.confidence_state = raw.confidence_state.trim();
      }

      if (raw.selected_option_ids !== undefined) {
        if (!Array.isArray(raw.selected_option_ids)) {
          add(`${base}.selected_option_ids`, 'must be an array');
        } else if (raw.selected_option_ids.length > 5) {
          add(`${base}.selected_option_ids`, 'must contain at most 5 option ids');
        } else {
          const options = [];
          const seenOptions = new Set();
          let validOptions = true;
          raw.selected_option_ids.forEach((rawOption, optionIndex) => {
            if (typeof rawOption !== 'string') {
              add(`${base}.selected_option_ids[${optionIndex}]`, 'must be a string');
              validOptions = false;
              return;
            }
            const optionId = rawOption.trim();
            if (!OPTION_ID_RE.test(optionId)) {
              add(`${base}.selected_option_ids[${optionIndex}]`, 'must match o1..o5');
              validOptions = false;
            } else if (seenOptions.has(optionId)) {
              add(`${base}.selected_option_ids[${optionIndex}]`, 'duplicate option id');
              validOptions = false;
            } else {
              seenOptions.add(optionId);
              options.push(optionId);
            }
          });
          if (validOptions) item.selected_option_ids = options;
        }
      }

      out.responses.push(item);
    });
  }

  if (issues.length > 0) return { ok: false, issues };
  return { ok: true, value: out };
}

/** Validate the owner-only manual `/api/dispatch` body: `{dry_run:boolean, live_llm:boolean, target_date?:YYYY-MM-DD}`. */
export function validateManualDispatchPayload(input) {
  if (!isPlainObject(input)) {
    return { ok: false, issues: [{ path: '', message: 'body must be a JSON object' }] };
  }
  const issues = [];
  for (const key of Object.keys(input)) {
    if (!MANUAL_DISPATCH_KEYS.has(key)) issues.push({ path: key, message: 'unexpected property' });
  }
  if (typeof input.dry_run !== 'boolean') issues.push({ path: 'dry_run', message: 'must be a boolean' });
  if (typeof input.live_llm !== 'boolean') issues.push({ path: 'live_llm', message: 'must be a boolean' });

  const out = { dry_run: input.dry_run === true, live_llm: input.live_llm === true };
  if (input.target_date !== undefined) {
    const value = input.target_date;
    const dateMatch = typeof value === 'string' && /^(\d{4})-(\d{2})-(\d{2})$/.test(value);
    if (!dateMatch) {
      issues.push({ path: 'target_date', message: 'must be a YYYY-MM-DD calendar date' });
    } else {
      const year = Number(value.slice(0, 4));
      const month = Number(value.slice(5, 7));
      const day = Number(value.slice(8, 10));
      if (!isCalendarDate(year, month, day) || year < 2000 || year > 2100) {
        issues.push({ path: 'target_date', message: 'must be a real calendar date between 2000 and 2100' });
      } else {
        out.target_date = value;
      }
    }
  }

  if (issues.length > 0) return { ok: false, issues };
  return { ok: true, value: out };
}

/* -------------------------------------------------------------------------- */
/* Route handlers                                                             */
/* -------------------------------------------------------------------------- */

async function getSession(request, cfg, nowMs = Date.now()) {
  if (!cfg.sessionSecret) return null;
  const cookies = parseCookies(request.headers.get('Cookie'));
  const session = await verifySessionToken(cfg.sessionSecret, cookies[SESSION_COOKIE], nowMs);
  if (session) return session;

  // Cookie-free feedback is limited to the initiating site and tab. The URL
  // fragment alone cannot authenticate a request or trigger a manual run.
  if (!['/api/me', '/api/feedback'].includes(new URL(request.url).pathname)) return null;
  const origin = request.headers.get('Origin');
  if (!cfg.siteOrigins.includes(origin)) return null;
  const auth = request.headers.get('Authorization') || '';
  const match = /^Bearer (v1[.][A-Za-z0-9_-]+[.][A-Za-z0-9_-]+)[.]([a-f0-9]{64})$/.exec(auth);
  if (!match) return null;
  const claims = await verifyToken(cfg.sessionSecret, match[1]);
  if (!claims || claims.kind !== 'feedback' || claims.origin !== origin ||
      claims.owner !== cfg.allowedLogin || !(claims.exp > epochSeconds(nowMs))) return null;
  const digest = await crypto.subtle.digest('SHA-256', encoder.encode(match[2]));
  if (!timingSafeEqualStrings(bytesToBase64Url(new Uint8Array(digest)), claims.challenge)) return null;
  return { login: claims.owner, avatar_url: '', exp: claims.exp };
}

async function authenticateOwner(request, cfg, { requireOrigin }) {
  const origin = request.headers.get('Origin');
  if (requireOrigin) {
    if (!origin) {
      return { ok: false, response: errorResponse(403, 'origin_required', '请求必须携带 Origin 请求头', { origin, cfg }) };
    }
    if (!cfg.siteOrigins.includes(origin)) {
      return { ok: false, response: errorResponse(403, 'origin_not_allowed', '来源站点不在允许列表中', { origin, cfg }) };
    }
  }
  const session = await getSession(request, cfg);
  if (!session) {
    return { ok: false, response: errorResponse(401, 'not_authenticated', '需要仓库所有者登录', { origin, cfg }) };
  }
  return { ok: true, session, origin };
}

function handleHealth(request, cfg) {
  const origin = request.headers.get('Origin');
  if (request.method !== 'GET') return methodNotAllowed(['GET'], origin, cfg);
  return jsonResponse({ ok: true, service: SERVICE_NAME, time: new Date().toISOString() }, { origin, cfg });
}

async function handleMe(request, cfg) {
  const origin = request.headers.get('Origin');
  if (request.method !== 'GET') return methodNotAllowed(['GET'], origin, cfg);
  const session = await getSession(request, cfg);
  if (!session) return jsonResponse({ authenticated: false }, { origin, cfg });
  return jsonResponse({ authenticated: true, login: session.login, avatar_url: session.avatar_url || '' }, { origin, cfg });
}

async function handleLogin(request, cfg) {
  const origin = request.headers.get('Origin');
  if (request.method !== 'GET') return methodNotAllowed(['GET'], origin, cfg);
  const url = new URL(request.url);
  const returnTo = safeReturnTo(url.searchParams.get('return_to'), cfg.siteOrigins) || defaultReturnTo(cfg);
  const missing = [];
  if (!cfg.oauthClientId) missing.push('GITHUB_OAUTH_CLIENT_ID');
  if (!cfg.sessionSecret) missing.push('SESSION_SECRET');
  if (missing.length > 0) {
    logEvent('error', 'oauth_login_not_configured', { missing });
    return redirectResponse(authErrorLocation(returnTo, 'server_not_configured'), { origin, cfg });
  }

  const state = generateState();
  const stateToken = await createStateToken(cfg.sessionSecret, { state, returnTo });
  if (!stateToken) {
    logEvent('error', 'oauth_state_signing_failed', {});
    return redirectResponse(authErrorLocation(returnTo, 'server_not_configured'), { origin, cfg });
  }

  const authorizeUrl = new URL(GITHUB_AUTHORIZE_URL);
  authorizeUrl.searchParams.set('client_id', cfg.oauthClientId);
  authorizeUrl.searchParams.set('redirect_uri', oauthRedirectUri(request, cfg));
  authorizeUrl.searchParams.set('state', state);
  authorizeUrl.searchParams.set('allow_signup', 'false');

  const stateCookie = buildCookie(STATE_COOKIE, stateToken, { maxAge: STATE_TTL_SECONDS, path: '/api/auth' });
  return redirectResponse(authorizeUrl.toString(), { origin, cfg, cookies: [stateCookie] });
}

async function handleCallback(request, cfg) {
  const origin = request.headers.get('Origin');
  if (request.method !== 'GET') return methodNotAllowed(['GET'], origin, cfg);
  const url = new URL(request.url);
  const fallback = defaultReturnTo(cfg);
  const clearStateCookie = clearCookie(STATE_COOKIE, '/api/auth');

  const cookies = parseCookies(request.headers.get('Cookie'));
  const stateData = cfg.sessionSecret
    ? await verifyStateToken(cfg.sessionSecret, cookies[STATE_COOKIE] || '', Date.now())
    : null;
  const returnTo = (stateData && safeReturnTo(stateData.returnTo, cfg.siteOrigins)) || fallback;

  const fail = (reason, extraFields = {}) => {
    logEvent('warn', 'oauth_callback_failed', { reason, ...extraFields });
    return redirectResponse(authErrorLocation(returnTo, reason), { origin, cfg, cookies: [clearStateCookie] });
  };

  const stateParam = url.searchParams.get('state');
  if (!stateData || typeof stateParam !== 'string' || !timingSafeEqualStrings(stateParam, stateData.state)) {
    return fail('state_mismatch');
  }

  const oauthError = url.searchParams.get('error');
  if (oauthError) {
    return fail(oauthError === 'access_denied' ? 'access_denied' : 'oauth_denied');
  }

  const code = url.searchParams.get('code');
  if (!code || code.length > 512) return fail('invalid_request');

  if (!cfg.oauthClientId || !cfg.oauthClientSecret || !cfg.sessionSecret) {
    logEvent('error', 'oauth_callback_not_configured', {
      missing: [
        !cfg.oauthClientId ? 'GITHUB_OAUTH_CLIENT_ID' : null,
        !cfg.oauthClientSecret ? 'GITHUB_OAUTH_CLIENT_SECRET' : null,
        !cfg.sessionSecret ? 'SESSION_SECRET' : null,
      ].filter(Boolean),
    });
    return fail('server_not_configured');
  }

  const redirectUri = oauthRedirectUri(request, cfg);
  const tokenResult = await exchangeOAuthCode(cfg, code, redirectUri);
  if (!tokenResult.ok) return fail('oauth_exchange_failed');

  const userResult = await fetchOAuthUser(cfg, tokenResult.accessToken);
  if (!userResult.ok) return fail('oauth_user_failed');

  // GitHub logins are case-insensitive; the allowed login is compared case-insensitively.
  if (userResult.user.login.toLowerCase() !== cfg.allowedLogin.toLowerCase()) {
    return fail('not_authorized');
  }

  const avatarUrl = sanitizeAvatarUrl(userResult.user.avatar_url);
  const sessionToken = await createSessionToken(cfg.sessionSecret, { login: userResult.user.login, avatar_url: avatarUrl });
  if (!sessionToken) return fail('server_not_configured');

  const sessionCookie = buildCookie(SESSION_COOKIE, sessionToken, { maxAge: SESSION_TTL_SECONDS, path: '/' });
  logEvent('info', 'oauth_login_succeeded', { login: userResult.user.login });
  const handoff = new URL(stripAuthError(returnTo));
  const challenge = new URLSearchParams(handoff.hash.slice(1)).get('cee_challenge');
  if (challenge && /^[A-Za-z0-9_-]{43}$/.test(challenge)) {
    const ticket = await signToken(cfg.sessionSecret, {
      kind: 'feedback', owner: cfg.allowedLogin, origin: handoff.origin, challenge,
      exp: epochSeconds(Date.now()) + 3600,
    });
    handoff.hash = 'cee_ticket=' + ticket;
  }
  return redirectResponse(handoff.toString(), { origin, cfg, cookies: [clearStateCookie, sessionCookie] });
}

function handleLogout(request, cfg) {
  const origin = request.headers.get('Origin');
  const method = request.method;
  if (method !== 'GET' && method !== 'POST') return methodNotAllowed(['GET', 'POST'], origin, cfg);
  if (origin && !cfg.siteOrigins.includes(origin)) {
    return errorResponse(403, 'origin_not_allowed', '来源站点不在允许列表中', { origin, cfg });
  }
  if (method === 'POST' && !origin) {
    return errorResponse(403, 'origin_required', 'POST 请求必须携带 Origin 请求头', { origin, cfg });
  }
  const sessionCookie = clearCookie(SESSION_COOKIE, '/');
  if (method === 'GET' && !origin) {
    // Top-level navigation logout (e.g. <a href=".../api/auth/logout?return_to=...">).
    const target = safeReturnTo(new URL(request.url).searchParams.get('return_to'), cfg.siteOrigins) || defaultReturnTo(cfg);
    return redirectResponse(target, { origin, cfg, cookies: [sessionCookie] });
  }
  return jsonResponse({ ok: true, authenticated: false }, { origin, cfg, cookies: [sessionCookie] });
}

async function handleFeedback(request, env, cfg) {
  const origin = request.headers.get('Origin');
  if (request.method !== 'POST') return methodNotAllowed(['POST'], origin, cfg);
  const auth = await authenticateOwner(request, cfg, { requireOrigin: true });
  if (!auth.ok) return auth.response;

  const body = await readJsonRequest(request, MAX_FEEDBACK_BYTES);
  if (!body.ok) return errorResponse(body.status, body.error, body.message, { origin, cfg });

  const validation = validateFeedbackSubmission(body.data);
  if (!validation.ok) {
    return errorResponse(422, 'validation_failed', '反馈内容未通过校验', { origin, cfg, issues: validation.issues });
  }

  if (!cfg.githubDispatchToken) {
    logEvent('error', 'github_dispatch_not_configured', { event_type: 'feedback-submitted' });
    return errorResponse(503, 'server_not_configured', '反馈队列尚未配置', { origin, cfg });
  }

  const result = await dispatchRepositoryEvent(env, {
    eventType: 'feedback-submitted',
    clientPayload: {
      // Top-level github_login is the contract the feedback workflow checks (must equal the
      // allowed owner login). submitted_by is kept as an alias for readability/back-compat.
      github_login: auth.session.login,
      submission: validation.value,
      submitted_by: auth.session.login,
      submitted_at: new Date().toISOString(),
    },
  });
  if (!result.ok) {
    if (result.error === 'server_not_configured') {
      return errorResponse(503, 'server_not_configured', '反馈队列尚未配置', { origin, cfg });
    }
    return errorResponse(502, 'dispatch_failed', '暂时无法提交反馈，请稍后重试', { origin, cfg });
  }
  return jsonResponse({ ok: true, queued: true, message: '反馈已提交，稍后将自动处理。' }, { status: 202, origin, cfg });
}

async function handleManualDispatch(request, env, cfg) {
  const origin = request.headers.get('Origin');
  if (request.method !== 'POST') return methodNotAllowed(['POST'], origin, cfg);
  const auth = await authenticateOwner(request, cfg, { requireOrigin: true });
  if (!auth.ok) return auth.response;

  const body = await readJsonRequest(request, MAX_DISPATCH_BYTES);
  if (!body.ok) return errorResponse(body.status, body.error, body.message, { origin, cfg });

  const validation = validateManualDispatchPayload(body.data);
  if (!validation.ok) {
    return errorResponse(422, 'validation_failed', '手动触发参数未通过校验', { origin, cfg, issues: validation.issues });
  }

  if (!cfg.githubDispatchToken) {
    logEvent('error', 'github_dispatch_not_configured', { event_type: 'daily-run' });
    return errorResponse(503, 'server_not_configured', '每日任务尚未配置', { origin, cfg });
  }

  const scheduledFor = new Date().toISOString();
  const clientPayload = {
    source: 'cloudflare-manual',
    dry_run: validation.value.dry_run,
    live_llm: validation.value.live_llm,
    scheduled_for: scheduledFor,
  };
  if (validation.value.target_date !== undefined) clientPayload.target_date = validation.value.target_date;

  const result = await dispatchRepositoryEvent(env, { eventType: 'daily-run', clientPayload });
  if (!result.ok) {
    if (result.error === 'server_not_configured') {
      return errorResponse(503, 'server_not_configured', '每日任务尚未配置', { origin, cfg });
    }
    return errorResponse(502, 'dispatch_failed', '暂时无法触发每日任务，请稍后重试', { origin, cfg });
  }

  const responseBody = {
    ok: true,
    queued: true,
    message: '已触发每日任务（daily-run）。',
    dry_run: validation.value.dry_run,
    live_llm: validation.value.live_llm,
    scheduled_for: scheduledFor,
  };
  if (validation.value.target_date !== undefined) responseBody.target_date = validation.value.target_date;
  return jsonResponse(responseBody, { status: 202, origin, cfg });
}

/* -------------------------------------------------------------------------- */
/* Entry points                                                               */
/* -------------------------------------------------------------------------- */

/**
 * HTTP entry point. Never throws: unexpected failures are logged (redacted) and answered with 500.
 */
export async function handleFetch(request, env = {}) {
  let cfg = null;
  let origin = null;
  try {
    cfg = getConfig(env);
    origin = request.headers.get('Origin');
    const url = new URL(request.url);
    const method = (request.method || 'GET').toUpperCase();
    if (method === 'OPTIONS') return handlePreflight(request, cfg);

    switch (url.pathname) {
      case '/healthz':
        return await handleHealth(request, cfg);
      case '/api/me':
        return await handleMe(request, cfg);
      case '/api/auth/login':
        return await handleLogin(request, cfg);
      case '/api/auth/callback':
        return await handleCallback(request, cfg);
      case '/api/auth/logout':
        return handleLogout(request, cfg);
      case '/api/feedback':
        return await handleFeedback(request, env, cfg);
      case '/api/dispatch':
        return await handleManualDispatch(request, env, cfg);
      default:
        return errorResponse(404, 'not_found', '接口不存在', { origin, cfg });
    }
  } catch (err) {
    const redactionKeys = cfg ? [cfg.sessionSecret, cfg.githubDispatchToken, cfg.oauthClientSecret] : [];
    logEvent('error', 'unhandled_error', { error: sanitizeError(err, redactionKeys) });
    return errorResponse(500, 'internal_error', '服务器内部错误', { origin, cfg });
  }
}

/**
 * Cron Trigger entry point. Dispatches the live daily workflow to GitHub and resolves even on
 * failure (the failure is reported through structured logs instead of an unhandled rejection).
 */
export async function handleScheduled(event, env = {}) {
  const rawTime = event && event.scheduledTime !== undefined ? event.scheduledTime : Date.now();
  let scheduledMs = typeof rawTime === 'number' ? rawTime : new Date(rawTime).getTime();
  if (!Number.isFinite(scheduledMs)) scheduledMs = Date.now();
  const scheduledFor = new Date(scheduledMs).toISOString();
  const cron = event && typeof event.cron === 'string' ? event.cron : null;

  const result = await dispatchRepositoryEvent(env, {
    eventType: 'daily-run',
    clientPayload: {
      source: 'cloudflare-cron',
      dry_run: false,
      live_llm: true,
      scheduled_for: scheduledFor,
    },
  });

  if (!result.ok) {
    logEvent('error', 'scheduled_dispatch_failed', {
      cron,
      scheduled_for: scheduledFor,
      error: result.error,
      upstream_status: result.upstream_status !== undefined ? result.upstream_status : null,
    });
  } else {
    logEvent('info', 'scheduled_dispatch_succeeded', { cron, scheduled_for: scheduledFor });
  }
  return result;
}

export default {
  async fetch(request, env, ctx) {
    return handleFetch(request, env, ctx);
  },
  async scheduled(event, env, ctx) {
    return handleScheduled(event, env, ctx);
  },
};
