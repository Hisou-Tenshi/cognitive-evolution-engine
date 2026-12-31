# cee-horizons-feedback — Cloudflare Worker

Edge companion for **Cognitive Evolution Engine**: a Worker that

1. fires the daily workflow through GitHub `repository_dispatch` on a cron trigger,
2. authenticates the repository owner with GitHub OAuth (web flow) and an HMAC-signed session cookie, and
3. accepts owner-only feedback submissions and manual daily-run triggers.

It uses only Web APIs available in the Workers runtime (`fetch`, Web Crypto `crypto.subtle`, `URL`,
`Headers`, `AbortSignal`, `btoa`/`atob`, `TextEncoder`) and has **no runtime dependencies**. Tests run
on plain Node.js (`node:test`) with no dependencies at all.

```
Browser (SITE_ORIGINS) ──credentials: include──▶ Worker ──GitHub REST──▶ api.github.com
                                                       │  repository_dispatch: daily-run / feedback-submitted
                                                       ▼
                                             GitHub Actions workflows
```

- The GitHub access token obtained during OAuth is used **only inside the Worker** to read the
  authenticated user's profile. It is never stored, logged, or sent to the browser.
- The browser receives an HMAC-SHA256-signed, HttpOnly, Secure, `SameSite=None` session cookie
  that carries `login`, `avatar_url`, issued-at and expiry.
- For browsers blocking cross-site cookies, the article sends a SHA-256 challenge
  with the return URL. The Worker returns a signed one-hour ticket in the fragment.
  The page removes it from the URL and pairs it with the initiating tab's random
  verifier in `sessionStorage`. Only `/api/me` and `/api/feedback` accept this pair,
  and only for the original allowlisted Origin. Closing the tab clears this fallback.
  Cookie logout does not revoke an already issued tab ticket.
- The Worker never deploys anything itself; it only asks GitHub to dispatch events. All secrets stay
  on the Worker (Cloudflare secrets / `.dev.vars` locally).

---

## 1. Endpoints

Base URL is the Worker origin (e.g. `https://cee-horizons-feedback.<your-subdomain>.workers.dev` or a
custom domain such as `https://cee-api.hisoutenshi.uk`). All responses are JSON unless noted.
CORS: only origins listed in `SITE_ORIGINS` receive `Access-Control-Allow-Origin: <origin>` +
`Access-Control-Allow-Credentials: true`; any other origin gets no CORS headers. Every response carries
`Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
`Referrer-Policy: no-referrer`, `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'`,
`Strict-Transport-Security` and `Permissions-Policy`.

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| `GET` | `/healthz` | none | Liveness probe |
| `GET` | `/api/auth/login?return_to=<url>` | none | Start GitHub OAuth (302 to GitHub) |
| `GET` | `/api/auth/callback` | state cookie | OAuth redirect endpoint; sets session cookie, 302 back to the site |
| `GET`/`POST` | `/api/auth/logout` | cookie (optional) | Clear session cookie |
| `GET` | `/api/me` | cookie (optional) | Current session info |
| `POST` | `/api/feedback` | owner session **+ allowlisted `Origin`** | Validate and queue a `FeedbackSubmission` |
| `POST` | `/api/dispatch` | owner session **+ allowlisted `Origin`** | Manually queue `daily-run` |
| `OPTIONS` | any | allowlisted `Origin` | CORS preflight (204) |
| any | anything else | — | 404 JSON |

### `GET /healthz`

```json
{ "ok": true, "service": "cee-horizons-feedback", "time": "2026-12-24T12:00:00.000Z" }
```

### `GET /api/me`

```json
{ "authenticated": false }
```

```json
{ "authenticated": true, "login": "Hisou-Tenshi", "avatar_url": "https://avatars.githubusercontent.com/u/97383295?v=4" }
```

Always `200`; a missing, invalid, expired or foreign-signed cookie simply yields
`{"authenticated": false}`. Call it with `credentials: 'include'` from the site.

### `GET /api/auth/login?return_to=<url>`

- `return_to` is optional. It may be an absolute URL on an origin listed in `SITE_ORIGINS`, or a
  site-relative path such as `/cee/feedback` (resolved against the first `SITE_ORIGINS` entry).
  Anything else falls back to `<first SITE_ORIGIN>/` — open redirects (`https://evil.example`,
  `//evil.example`, `https://hisoutenshi.uk@evil.example`, `javascript:`, backslashes, CR/LF) are
  never honored.
- Generates 256 bits of random `state` (`crypto.getRandomValues`) and stores it in a signed,
  `HttpOnly; Secure; SameSite=None; Path=/api/auth; Max-Age=600` cookie
  (`cee_oauth_state = v1.<claims>.<hmac>`, claims `{state, returnTo, iat, exp}`). The state is bound to
  `return_to`, so an attacker cannot inject a redirect target.
- Redirects `302` to `https://github.com/login/oauth/authorize?client_id=...&redirect_uri=...&state=...&allow_signup=false`.
  No OAuth scope is requested beyond the default public profile (`GET /user` only).
- `redirect_uri` = `OAUTH_REDIRECT_URI` if set, otherwise `<request origin>/api/auth/callback`.
- If configuration is missing (`GITHUB_OAUTH_CLIENT_ID`, or a `SESSION_SECRET` shorter than 32 chars),
  redirects to `return_to?auth_error=server_not_configured` without setting any cookie.

### `GET /api/auth/callback?code=...&state=...`

1. Verifies the signed state cookie (signature, expiry, and constant-time comparison of `state` with
   the query parameter; the cookie is always cleared afterwards).
2. `POST https://github.com/login/oauth/access_token` (`Accept: application/json`,
   `client_id`, `client_secret`, `code`, `redirect_uri`).
3. `GET https://api.github.com/user` with `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`,
   `X-GitHub-Api-Version: 2022-11-28`, `User-Agent`.
4. Accepts only `user.login` equal to `ALLOWED_GITHUB_LOGIN` (case-insensitive, as GitHub logins are).
5. Sets `cee_session = v1.<claims>.<hmac>` with `HttpOnly; Secure; SameSite=None; Path=/; Max-Age=604800`
   (7 days). Claims: `{login, avatar_url, iat, exp}`; signature is HMAC-SHA256 over `"v1.<claims>"`.
   The GitHub access token is discarded immediately and is never part of the cookie.
6. Redirects to the validated `return_to` (the `auth_error` query parameter, if any, is stripped).

`avatar_url` is only stored when it is an `https://` URL (otherwise it is stored as `""`).

**Failure handling** — every failure is a `302` to the validated `return_to` with `?auth_error=<code>`
(no code, token, client secret or GitHub error description is echoed, and no session cookie is set):

| `auth_error` | Meaning |
| --- | --- |
| `server_not_configured` | A required OAuth/session secret is missing or too weak |
| `state_mismatch` | State parameter/cookie missing, tampered, signed with another key, or expired |
| `access_denied` | The user clicked "Cancel" on GitHub |
| `oauth_denied` | GitHub returned another OAuth `error` value |
| `invalid_request` | `code` missing/too long |
| `oauth_exchange_failed` | Token endpoint returned an error, non-2xx, or was unreachable |
| `oauth_user_failed` | `/user` returned non-2xx or an unusable body |
| `not_authorized` | Authenticated GitHub user is not `ALLOWED_GITHUB_LOGIN` |

Example frontend handling: read `new URL(location.href).searchParams.get('auth_error')` after the
redirect, show a generic message, and call `history.replaceState` to remove the parameter.

### `GET /api/auth/logout` / `POST /api/auth/logout`

- `POST` requires an allowlisted `Origin` header; clears the session cookie and returns
  `200 {"ok": true, "authenticated": false}`.
- `GET` with an allowlisted `Origin` does the same and returns the same JSON (use `fetch(..., {method:'GET', credentials:'include'})`).
- `GET` without an `Origin` (a top-level navigation, e.g. `<a href=".../api/auth/logout?return_to=/cee/">`)
  clears the cookie and `302` redirects to `return_to` (validated allowlist) or `<first SITE_ORIGIN>/`.
- A non-allowlisted `Origin` on either method is rejected with `403 origin_not_allowed` and does not
  touch cookies. `DELETE`/`PUT` etc. get `405` with `Allow: GET, POST`.

Cookie clearing uses `Max-Age=0` with the same `Path`, `HttpOnly`, `Secure`, `SameSite=None`.

### `POST /api/feedback`

Headers: `Content-Type: application/json`, `Origin: <allowlisted site origin>`, session cookie.
Checks, in order: method (`405`) → `Origin` present (`403 origin_required`) and allowlisted
(`403 origin_not_allowed`) → valid owner session (`401 not_authenticated`) → body is
`application/json` (`415 unsupported_media_type`) → body ≤ 16 KiB (`413 payload_too_large`, enforced
by reading the stream, regardless of `Content-Length`) → valid JSON (`400 invalid_json`) → schema
(`422 validation_failed` with `issues`).

Current pages send a [v2 survey](../schemas/survey_submission.schema.json). The Worker and
Python package share [the same choices](../src/cognitive_engine/schemas/survey.json).
Each rating is an integer from 1 to 5. Include one familiarity rating per article discipline.
The ingestion workflow verifies the exact set against the public article. Each multiselect
must be nonempty and unique, with `none` allowed only by itself. Include a timezone.

```json
{
  "format_version": 2,
  "article_id": "20261231-rumen-seaweed-methane-inhibition",
  "exported_at": "2026-12-31T08:30:00Z",
  "survey": {
    "familiarity": {"agriculture_food_veterinary": 2, "math_natural_sciences": 4},
    "knowledge": 4, "language": 3, "understanding": 4,
    "gain": 4, "depth": 5, "curiosity": 5,
    "issues": ["none"], "changes": ["principles", "connections"]
  }
}
```

Archived quiz submissions still use `FeedbackSubmission` from `src/cognitive_engine/schemas/feedback.py`
(`extra="forbid"`, whitespace-stripped):

```jsonc
{
  "format_version": 1,                          // optional; must be 1 if present
  "article_id": "20260115-what-is-a-horizon",   // ^\d{8}-[a-z0-9]+(?:-[a-z0-9]+)*$  (also safe [A-Za-z0-9._-]+ only)
  "exported_at": "2026-01-15T08:30:00.000Z",    // ISO-8601 datetime (Z or ±HH:MM offset)
  "difficulty_ratings": {                       // optional, both integers in 1..5 when supplied
    "knowledge_difficulty": 3,
    "language_difficulty": 3
  },
  "responses": [                                // 1..8 entries, no duplicate question_id
    { "question_id": "q1", "confidence_state": "sure", "selected_option_ids": ["o2"] },
    { "question_id": "q2", "confidence_state": "unknown_unreadable" }   // selected_option_ids optional -> []
  ]
}
```

- `question_id`: `q1`..`q8`; `confidence_state`: `sure` | `guessing` | `unknown_unreadable` |
  `unknown_unsolvable`; `selected_option_ids`: ≤ 5 unique ids `o1`..`o5`.
- Any unknown property (top level or inside a response), e.g. `is_correct`, `score`, `__proto__`,
  `constructor`, is rejected with `422` and never forwarded. The validated output is rebuilt from an
  allowlist of fields; `article_id` is additionally restricted to `[A-Za-z0-9._-]+` before it is
  embedded in the payload.

On success the Worker dispatches `repository_dispatch` with `event_type: "feedback-submitted"`:

```json
{
  "github_login": "Hisou-Tenshi",
  "submission": { "format_version": 1, "article_id": "...", "exported_at": "...", "responses": [ ... ] },
  "submitted_by": "Hisou-Tenshi",
  "submitted_at": "2026-12-24T12:00:00.000Z"
}
```

and responds `202`:

```json
{ "ok": true, "queued": true, "message": "反馈已提交，稍后将自动处理。" }
```

`github_login` (the owner's login from the verified session) is the field the feedback workflow checks;
`submitted_by` is kept as an alias. The raw GitHub token is never part of the payload.
Upstream failure → `502 {"ok": false, "error": "dispatch_failed", "message": "..."}`; missing
`GITHUB_DISPATCH_TOKEN` → `503 {"ok": false, "error": "server_not_configured", "message": "..."}`.

The frontend must send `credentials: 'include'`:

```js
const WORKER = 'https://cee-horizons-feedback.<your-subdomain>.workers.dev';
const res = await fetch(`${WORKER}/api/feedback`, {
  method: 'POST',
  credentials: 'include',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify(payload), // collected by static/js/site.js collectFeedbackPayload()
});
```

### `POST /api/dispatch` (manual daily run)

Owner session + allowlisted `Origin` + `Content-Type: application/json`, body ≤ 4 KiB:

```json
{ "dry_run": false, "live_llm": true, "target_date": "2026-12-24" }
```

`dry_run` and `live_llm` are required booleans; `target_date` is optional (`YYYY-MM-DD`, real
calendar date, years 2000–2100); no other keys are accepted (`422 validation_failed` otherwise).
Dispatches `daily-run` with:

```json
{
  "source": "cloudflare-manual",
  "dry_run": false,
  "live_llm": true,
  "scheduled_for": "2026-12-24T12:00:00.000Z",
  "target_date": "2026-12-24"
}
```

(`target_date` omitted when not supplied.) Response `202`:
`{"ok": true, "queued": true, "message": "已触发每日任务（daily-run）。", "dry_run": false, "live_llm": true, "scheduled_for": "..."}`
(plus `target_date` when supplied). Errors mirror `/api/feedback` (`401`/`403`/`405`/`413`/`415`/`400`/`422`,
`502 dispatch_failed`, `503 server_not_configured`).

### Error shape and common status codes

```json
{ "ok": false, "error": "validation_failed", "message": "反馈内容未通过校验", "issues": [{ "path": "article_id", "message": "..." }] }
```

| Status | `error` | When |
| --- | --- | --- |
| 400 | `invalid_json` / `invalid_encoding` / `invalid_body` | Body is not UTF-8 JSON |
| 401 | `not_authenticated` | No valid owner session |
| 403 | `origin_required` / `origin_not_allowed` | Missing or non-allowlisted `Origin` on a state-changing/public endpoint |
| 404 | `not_found` | Unknown route |
| 405 | `method_not_allowed` | Wrong method (see `Allow` header) |
| 413 | `payload_too_large` | Body over the limit |
| 415 | `unsupported_media_type` | `Content-Type` is not `application/json` |
| 422 | `validation_failed` | Schema violation (`issues` lists paths) |
| 500 | `internal_error` | Unexpected exception (details only in redacted logs) |
| 502 | `dispatch_failed` | GitHub dispatch returned non-2xx or was unreachable |
| 503 | `server_not_configured` | A required Worker secret is missing |

---

## 2. Cron Trigger

`wrangler.toml`:

```toml
[triggers]
crons = ["0 20 * * *"]
```

- Cloudflare cron expressions are evaluated in **UTC**. `0 20 * * *` means "at minute 0 of hour 20,
  every day, UTC" = **20:00 UTC daily = 04:00 Asia/Shanghai (UTC+8) the next calendar day**. Asia/Shanghai
  has no daylight-saving time, so the local time is always 04:00. Example: `2026-12-24 20:00 UTC` is
  `2026-12-25 04:00 UTC+8`. It matches the user's `每天0400UTC+0800` requirement.
- The cron is not written for the Worker's local timezone; nothing needs to be converted. If you ever
  need a different local time, compute it against UTC yourself.
- Cloudflare invokes the `scheduled(event, env, ctx)` handler of `src/index.js` with
  `event.cron === "0 20 * * *"` and `event.scheduledTime` (epoch ms; the nominal trigger instant).
- The handler sends `POST https://api.github.com/repos/$GITHUB_REPO/dispatches`:

```json
{
  "event_type": "daily-run",
  "client_payload": {
    "source": "cloudflare-cron",
    "dry_run": false,
    "live_llm": true,
    "scheduled_for": "2026-12-24T20:00:00.000Z"
  }
}
```

Head:
```
Authorization: Bearer $GITHUB_DISPATCH_TOKEN
Accept: application/vnd.github+json
X-GitHub-Api-Version: 2022-11-28
User-Agent: cee-horizons-feedback-worker (+https://github.com/Hisou-Tenshi/cognitive-evolution-engine)
Content-Type: application/json
```

- `scheduled_for` is `new Date(event.scheduledTime).toISOString()` (UTC ISO-8601).
- GitHub answers `204 No Content` on success. On any failure (missing token, network error, non-2xx)
  the handler does **not** throw; it emits a structured JSON log line
  (`github_dispatch_failed` / `github_dispatch_network_error` / `github_dispatch_not_configured` /
  `scheduled_dispatch_failed`) and resolves `{ok: false, error: ...}` so the Cron Trigger run is not
  reported as a crash. Tokens and secrets are redacted from logs (`[redacted]`), including anything
  that looks like a GitHub token.
- Logs are single-line JSON `{ts, level, service, event, ...}`; view them with
  `npx wrangler tail` or Cloudflare dashboard → Workers → Logs (observability is enabled in `wrangler.toml`).
- The receiving workflow must subscribe to `repository_dispatch` with
  `types: [daily-run, feedback-submitted]` (owned by the root `.github/workflows/` work, not this
  directory). `repository_dispatch` events only trigger workflows on the default branch, and a
  workflow triggered this way runs with the workflow file as found on the default branch.

### GitHub token for dispatch

Create a **fine-grained PAT** (or classic PAT) that can write to `GITHUB_REPO`:
fine-grained: *Repository access → only `Hisou-Tenshi/cognitive-evolution-engine`*,
*Permissions → Contents: Read and write* (classic PAT needs the `repo` scope). `repository_dispatch`
needs `contents: write`. Store it as `wrangler secret put GITHUB_DISPATCH_TOKEN`. Do not use a
`GITHUB_TOKEN` issued inside an Actions run for this (it cannot trigger further workflow runs).

---

## 3. Environment variables and secrets

Non-secret vars live in `wrangler.toml` → `[vars]` (edit there or override with
`wrangler secret`/dashboard only if you really need to):

| Name | Default (in `wrangler.toml`) | Meaning |
| --- | --- | --- |
| `GITHUB_REPO` | `Hisou-Tenshi/cognitive-evolution-engine` | Target repository for `repository_dispatch` (`owner/name`). Invalid values fall back to the default. |
| `ALLOWED_GITHUB_LOGIN` | `Hisou-Tenshi` | The only GitHub login allowed to obtain a session (compared case-insensitively). |
| `SITE_ORIGINS` | `https://hisoutenshi.uk,https://hisou-tenshi.github.io` | Comma-separated exact origins allowed for CORS and for `Origin`-checked writes plus `return_to`. `http://` is accepted only for loopback hosts (local dev). Invalid entries are dropped. |
| `OAUTH_REDIRECT_URI` (optional) | unset → derived `<request origin>/api/auth/callback` | Set it only when GitHub must see a fixed callback, e.g. behind a custom domain/proxy. If set, it **must equal** `<worker-origin>/api/auth/callback`. The Worker sends this exact value as `redirect_uri` in both the authorize redirect and the token exchange. |

Secrets — set with `wrangler secret put <NAME>` (or dashboard → Worker → Settings → Variables and
Secrets → Encrypt). Never put them in `wrangler.toml`, `.dev.vars.example`, git, or the frontend:

| Secret name | Required | Notes |
| --- | --- | --- |
| `GITHUB_DISPATCH_TOKEN` | yes | PAT used for `repository_dispatch` (`daily-run`, `feedback-submitted`). Never logged or returned. |
| `GITHUB_OAUTH_CLIENT_ID` | yes (OAuth) | Client ID of the GitHub OAuth App (not secret, but kept here for convenience). |
| `GITHUB_OAUTH_CLIENT_SECRET` | yes (OAuth) | Client secret of the GitHub OAuth App. Supports rotation: generate a second secret on GitHub, update the Worker, then delete the old one. |
| `SESSION_SECRET` | yes (OAuth) | Random string ≥ 32 chars (recommend 48+ random bytes, base64). Signs the session and state cookies. Missing or < 32 chars disables OAuth (`server_not_configured`). Rotating it invalidates all existing sessions. Generate: `openssl rand -base64 48`. |

`OAUTH_REDIRECT_URI` (mentioned above) is optional; when set it must be exactly
`<worker-origin>/api/auth/callback`, e.g. `https://cee-horizons-feedback.<your-subdomain>.workers.dev/api/auth/callback`.

There is no `[vars]` entry for any secret; `wrangler.toml` never contains credentials.

---

## 4. GitHub OAuth App

GitHub → Settings → Developer settings → OAuth Apps → **New OAuth App** (or an existing app):

- **Application name**: anything, e.g. `CEE Feedback`
- **Homepage URL**: `https://hisoutenshi.uk` (or `https://hisou-tenshi.github.io`)
- **Authorization callback URL**: `https://<your-worker-host>/api/auth/callback`
  - With the default `workers.dev` host:
    `https://cee-horizons-feedback.<your-subdomain>.workers.dev/api/auth/callback`
  - With a custom domain (recommended, see §6): e.g. `https://cee-api.hisoutenshi.uk/api/auth/callback`

The callback URL must be the exact `redirect_uri` the Worker sends (derived origin, or
`OAUTH_REDIRECT_URI` if set; GitHub compares them literally). GitHub OAuth Apps allow a single
callback URL: if you also want a localhost dev app, create a second OAuth App with
`http://localhost:8787/api/auth/callback` and use its client id/secret in `.dev.vars` together with
`OAUTH_REDIRECT_URI=http://localhost:8787/api/auth/callback`.

After creating the app, generate a client secret, then copy client id + secret into the Worker secrets
above. Only the GitHub user whose login equals `ALLOWED_GITHUB_LOGIN` is accepted after the OAuth
round-trip; anyone else is redirected with `auth_error=not_authorized` and receives no cookie.

---

## 5. Setup, test and deploy

Prerequisites: Node.js ≥ 22.14 (verified on v22.14.0), a Cloudflare account, a GitHub account with
admin on the repository and the OAuth App.

```bash
cd cloudflare
npm install                      # installs the pinned devDependency wrangler 4.177.0
npm test                         # node --test: 64 unit tests, no network, no wrangler needed
npm run check                    # node --check src/index.js
```

Tests use only Node built-ins (`node:test`, `node:assert/strict`): global `fetch` is replaced with a
scripted mock per test, while Web Crypto (`crypto.subtle`), `Request`/`Response`/`Headers`, `URL` and
`AbortSignal` are the real Node 22 implementations. Nothing is deployed or called on the network.
You can run `node --test` directly without `npm install`.

```bash
# 1) Authenticate wrangler (either interactive login or a scoped API token)
npx wrangler login
#    or, for CI:
#    export CLOUDFLARE_API_TOKEN=...      # "Edit Cloudflare Workers" template / Workers Scripts:Edit
#    export CLOUDFLARE_ACCOUNT_ID=...

# 2) Create the secrets (values are read from stdin; nothing appears in shell history)
printf '%s' "$GITHUB_DISPATCH_TOKEN_VALUE"       | npx wrangler secret put GITHUB_DISPATCH_TOKEN
printf '%s' "$GITHUB_OAUTH_CLIENT_ID_VALUE"      | npx wrangler secret put GITHUB_OAUTH_CLIENT_ID
printf '%s' "$GITHUB_OAUTH_CLIENT_SECRET_VALUE"  | npx wrangler secret put GITHUB_OAUTH_CLIENT_SECRET
openssl rand -base64 48 | npx wrangler secret put SESSION_SECRET

# 3) Optional: check the bundle without deploying
npm run dry-run                  # wrangler deploy --dry-run --outdir dist

# 4) Deploy (publishes the Worker + the 20:00 UTC cron trigger)
npm run deploy                   # wrangler deploy
```

After deploying, the first deploy prints the Worker URL. Then:

```bash
curl -s https://cee-horizons-feedback.<your-subdomain>.workers.dev/healthz
# {"ok":true,"service":"cee-horizons-feedback","time":"..."}
```

and check the Cron Trigger under dashboard → Workers & Pages → `cee-horizons-feedback` → Settings →
Triggers (should show `0 20 * * *`). `wrangler tail` streams structured logs.

Deployment status (2026-12-24):

- **Deployed and activated.** `cee-horizons-feedback` runs at
  <https://cee-horizons-feedback.shiki-no-omusubi.workers.dev>; `/healthz` returns `ok:true` and
  Cloudflare reports the deployment active on 100% of traffic. The deployed trigger list includes
  `schedule: 0 20 * * *` (UTC 20:00 = 04:00 Asia/Shanghai the next day).
- The Worker has encrypted Cloudflare Secrets for `GITHUB_DISPATCH_TOKEN`, `GITHUB_OAUTH_CLIENT_ID`,
  `GITHUB_OAUTH_CLIENT_SECRET` and `SESSION_SECRET`. Non-secret variables pin
  `GITHUB_REPO=Hisou-Tenshi/cognitive-evolution-engine`, `ALLOWED_GITHUB_LOGIN=Hisou-Tenshi` and
  `SITE_ORIGINS=https://hisoutenshi.uk,https://hisou-tenshi.github.io`. `OAUTH_REDIRECT_URI` is
  intentionally unset; the Worker derives `<origin>/api/auth/callback`. The GitHub OAuth App callback
  is `https://cee-horizons-feedback.shiki-no-omusubi.workers.dev/api/auth/callback`.
- **Verified in production:** GitHub OAuth login completed and `/api/me` returned
  `authenticated:true, login:Hisou-Tenshi`; anonymous protected requests returned 401. A real
  article-page feedback submission returned `202 {ok:true, queued:true}`, GitHub Actions run
  `51594467556` ingested it, and private commit `c6191dc4` added
  `runtime/feedback/records/fb_26658def4f6816c1.json` and updated `feedback/domain_profiles.json`.
  Pages received no feedback writes. The feedback front end now treats `queued:true` as queued
  rather than completed.
- **Cron caveat:** the trigger is enabled and configured, but the first real 20:00 UTC tick had not
  yet occurred at handover. Its payload is intentionally `dry_run:false, live_llm:true`, so the next
  04:00 Beijing time tick will call the live pipeline and attempt a real Horizons publish. Check the
  Actions `daily-run` run and private state to confirm that first tick.
- Offline verification: `node --test` 64/64, `node --check`, `wrangler deploy --dry-run`, and
  `wrangler dev --local --test-scheduled` in real workerd covering `/healthz`, OAuth redirect,
  forged-state rejection, anonymous 401, CORS preflight and scheduled routing. The entrypoint exports
  only callable handlers; named constants live in `src/constants.js` to avoid workerd's
  `Incorrect type for map entry 'MAX_DISPATCH_BYTES'` startup error.
- `wrangler` is pinned to `4.177.0` in `package.json`; `compatibility_date = "2026-11-01"` in
  `wrangler.toml`. No compatibility flags / Node polyfills are required.
- `workers_dev = true` keeps the `*.workers.dev` URL enabled. After the first deploy, set the OAuth
  App callback URL (and `OAUTH_REDIRECT_URI` if used) to that host.

### Re-deploying after changes

`npm test && npm run deploy`. Deleting the Worker: `npx wrangler delete` (first remove the GitHub
OAuth App / revoke the PAT if no longer needed). To stop the daily trigger only, remove the `crons`
entry and redeploy.

---

## 6. Worker route / custom domain options

By default the Worker is reachable at `https://cee-horizons-feedback.<your-subdomain>.workers.dev`.
`wrangler.toml` contains two commented options; choose one if you want a custom host under a zone
you control (the zone must be on the same Cloudflare account):

```toml
# Custom domain (cleanest: Worker gets its own hostname; dashboard creates the DNS record + cert)
routes = [
  { pattern = "cee-api.hisoutenshi.uk", custom_domain = true }
]
```

or a path route on an existing zone:

```toml
routes = [
  { pattern = "hisoutenshi.uk/api/*", zone_name = "hisoutenshi.uk" }
]
```

For a custom domain, the OAuth callback becomes `https://cee-api.hisoutenshi.uk/api/auth/callback` —
update the GitHub OAuth App and (if set) `OAUTH_REDIRECT_URI`. With a path route the origin is
`https://hisoutenshi.uk` and the Worker paths are `/api/auth/callback`, `/api/feedback`, `/api/me`, …
If other Cloudflare features (e.g. cache rules) already cover that hostname, make sure `/api/*`,
`/healthz` and `/api/auth/*` are not cached (`Cache-Control: no-store` is set by the Worker; bypass
cache for these routes).

The frontend's `WORKER_BASE` should point at this origin; it calls `/api/me`, `/api/auth/login`,
`/api/auth/logout`, `/api/feedback` on it with `credentials: 'include'`.
`POST /api/auth/logout` or `GET /api/auth/logout` (fetch) clears the cookie; a plain link/navigation
to `/api/auth/logout?return_to=/cee/` also works.

---

## 7. Local development

```bash
cd cloudflare
cp .dev.vars.example .dev.vars     # then fill real placeholder-free values; .dev.vars is gitignored
npx wrangler dev                   # http://localhost:8787
```

`.dev.vars` keys (names only; see `.dev.vars.example`): `GITHUB_DISPATCH_TOKEN`,
`GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET`, `OAUTH_REDIRECT_URI`, `SESSION_SECRET`.

- `[vars]` from `wrangler.toml` are loaded too; values in `.dev.vars` override them for local dev.
  To test from a browser page on `http://localhost:3000`, add that origin to `SITE_ORIGINS` in
  `.dev.vars` (plain `http://` is accepted only for `localhost`/`127.0.0.1`/`[::1]`).
- Because the state and session cookies are `Secure; SameSite=None`, browsers accept them on
  `http://localhost` (treated as a secure context), but not on other plain-http hosts.
- Cron locally: `npx wrangler dev --test-scheduled` then `curl "http://localhost:8787/__scheduled?cron=0+20+*+*+*"`.
  Be careful: with a real `GITHUB_DISPATCH_TOKEN` in `.dev.vars` this triggers a **live** `daily-run`
  on the real repository. Prefer a token without access or test against a fork.
- `.dev.vars` must never be committed (`.gitignore` covers `.dev.vars*` except `.dev.vars.example`).

---

## 8. Configuration reference and security notes

- **Session**: opaque signed token `v1.<base64url(JSON claims)>.<base64url(HMAC-SHA256(SESSION_SECRET, "v1.<claims>"))>`,
  claims `{login, avatar_url, iat, exp}`; TTL 604800 s (7 days); `exp` and `iat` (with 60 s clock skew)
  checked on every request; `avatar_url` must be `""` or `https://…`; login non-empty ≤ 100 chars.
  Verification is `crypto.subtle.verify` (constant-time) plus a manual constant-time equality for the
  OAuth `state`; `iat`/`exp` are numbers, token length capped at 4096.
- **State**: same token envelope with `{state, returnTo, iat, exp}`, TTL 600 s, `Path=/api/auth`.
  The state cookie is the only place the authorized `return_to` is read from on callback, so it is
  authenticated by HMAC and cannot be swapped by an attacker. Cookies are cleared on every callback
  outcome (success or failure).
- **Cookies**: `HttpOnly; Secure; SameSite=None` (the site is cross-origin to the Worker).
  `SameSite=None` requires `Secure`; that is why local dev uses `localhost`.
- **CSRF**: `/api/feedback` and `/api/dispatch` require a valid session cookie **and** an `Origin`
  header that exactly matches `SITE_ORIGINS`. `/api/auth/logout` POST requires an allowlisted `Origin`.
  Requests without `Origin` to state-changing endpoints are rejected.
- **XSS**: the API returns JSON only (`Content-Type: application/json; charset=utf-8`), sends
  `X-Content-Type-Options: nosniff`, `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'`,
  `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, HSTS. `avatar_url` is only rendered by your
  frontend and only kept when `https://`.
- **Input limits**: feedback body ≤ 16 KiB, manual dispatch ≤ 4 KiB; `issues` list capped at 25.
- **Redirect safety**: only absolute or relative URLs that normalize to an origin in `SITE_ORIGINS`
  (no userinfo, http only for loopback, no control characters, ≤ 2048 chars) are accepted for
  `return_to`; everything else falls back to `<first SITE_ORIGIN>/`. Error redirects only add
  `auth_error=<fixed code>`; the original `auth_error` is removed on success.
- **Logging**: structured single-line JSON via `console.log/warn/error`; never includes OAuth codes,
  access tokens, client secrets or the dispatch token. Free-form error text passes through
  `sanitizeError` which replaces configured secrets and token-looking substrings with `[redacted]`
  and truncates to 300 chars. GitHub error bodies are never echoed to clients.
- **GitHub calls**: `AbortSignal.timeout(10_000)` on every outbound request; headers exactly
  `Authorization: Bearer`, `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`,
  a `User-Agent`, and `Content-Type: application/json` where a body is sent.
- **Repository allowlist**: `GITHUB_REPO` must match `owner/name` (`[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+`)
  or the default is used, so it cannot be used for path traversal on `api.github.com`.
- **Least privilege**: OAuth requests no scope beyond the default public profile; the resulting token
  is only used for `GET /user` and immediately discarded. The PAT used for dispatch only needs
  contents write on the single repository.
- **Rate limiting / abuse**: not implemented in the Worker. `/api/feedback` and `/api/dispatch` are
  owner-only, so abuse requires a stolen session or the owner's browser. If you expose `/api/auth/login`
  widely, consider a Cloudflare WAF rate-limiting rule on `/api/auth/*`.

---

## 9. Files

```
cloudflare/
├── package.json          # scripts: test, check, dev, dry-run, deploy; devDependency wrangler 4.177.0 (pinned)
├── wrangler.toml         # name cee-horizons-feedback, main src/index.js, compat date, cron, vars, observability, route options
├── .dev.vars.example     # local dev placeholder values (names only in docs; file has fake placeholders)
├── .gitignore            # node_modules, dist, .wrangler, .dev.vars*
├── src/index.js          # Worker: default export {fetch, scheduled} + callable testable helpers
├── src/constants.js      # protocol constants kept out of the Worker entrypoint
├── test/worker.test.js   # node:test suite (64 tests), mocked global fetch, real Web Crypto
└── README.md
```

Test coverage summary (64 tests, all passing):

- cron: payload/token/headers, Asia/Shanghai conversion, repo override/default, missing token,
  upstream failure, network error redaction, `dispatchRepositoryEvent`;
- OAuth login: authorize URL, derived/overridden `redirect_uri`, signed state cookie attributes,
  open-redirect fallback table, missing config;
- OAuth callback: owner allow path (token exchange body, `/user` headers, session cookie
  attributes + verified claims, cookie clearing, no code/token/secret leaks), other allowlisted origin,
  state mismatch/missing/tampered/foreign-signed/expired, non-owner deny, case-insensitive login match,
  `access_denied`, missing code, token exchange failure, `/user` failure, non-GET;
- tokens: HMAC round-trip/tamper, session expiry/tampering, avatar sanitization, future `iat`;
- `/api/me`, CORS/preflight, security headers, `/healthz`, 404 JSON, 405;
- logout: POST/GET/navigation, origin requirements, safe `return_to`;
- feedback: 401/403 (origin), 405, 400/413/415/422, forged fields & `__proto__`/`constructor`,
  `article_id` matrix, successful dispatch payload shape (`github_login` at top level, normalized
  submission, `submitted_by`, `submitted_at`), 502/503 paths, pure validator cases;
- manual dispatch: owner-only, method/body/size validation, payload forwarding incl. `target_date`
  and omission, 502/503;
- unexpected exception → safe 500 JSON with redacted logs.
