# Mauxy

The single newsletter (un)subscribe authority for all sites (ludo, simplify-erp, re-cloud, ...) and
the website's interface to other systems (owner decision 2026-11-08, flywheel SPEC-021): public
consent service of simplify-erp.de for newsletter, Migration Radar, Selbst-Check and every lead CTA
(contact form, app inquiry, webinar registration, shop checkout), plus the visitor **LinkedIn
login** (sign-in only, replaces app2li; decision 2026-11-08). Confirmed data goes to **sinks**:
`crm.lead` and Email Marketing lists in erp.wapsol (Odoo 18, default). Mautic is a deprecated sink
(still used by ludo) until it is shut down. Credentials stay server-side.

Guards in front of every newsletter (un)subscribe (upstream "newsletter authority"):

1. **Per-site key** — `Authorization: Bearer <site-key>`. Each calling site has its own key,
   `segment`, quiz `topic` and **policy**, held in SQLite (`sites`, seeded from `MAUXY_SITES`,
   admin CRUD). Sent over HTTPS (TLS = the MITM defence). Segment and sink come from the key,
   never from the body. No key -> `401`, for every site (no unauthenticated path).
   **Browsers send no key (A3, 17.12.2026).** A request without an `Authorization` header is
   accepted from an Origin registered for a site (brand `origins`); the site comes from that
   mapping. Keys are for server-to-server callers only and must stay secret. A wrong key is
   still `401`; `BROWSER_ORIGIN_AUTH=false` switches back to key-only.
2. **Bot-defence quiz** — `GET /api/challenge`, send back `challenge` + `answer`. Wrong / expired /
   other site's topic -> `409`. Honeypot `company_website` silently drops bots.

Per-site policy (`db-patches/0004_site_policy.sql`):

| Field | Values | Meaning |
|---|---|---|
| `subscribe_quiz` | 1 (default) / 0 | 0 = subscribe without quiz, the site relies on mauxy's double opt-in. Unsubscribe ALWAYS needs the quiz. |
| `subscriber_sink` | `odoo` / `mautic` / `none` / NULL | NULL = global `SUBSCRIBER_SINK` |
| `doi_owner` | `mauxy` (default) / `sink` | `mauxy`: DOI mail from mauxy, nothing reaches a sink before the click. `sink`: upstream behaviour, contact into the Mautic segment at once, a Mautic campaign sends the opt-in (Mautic sink only). |

Prod after patch 0004: `simplify-erp` = quiz off on subscribe, Odoo, mauxy DOI; every other existing
site (ludo, ...) = quiz on, Mautic, `doi_owner=sink` (exactly the upstream behaviour).

**Key design property (mauxy-DOI sites):** every contact-specific request gets the same answer
(`pending_confirmation` / `ok`), immediately, whatever the address -- no enumeration through
content, status or timing. Nothing is written to any sink before the person clicks "Bestätigen" on
the confirmation page (the mail link itself is read-only: mail scanners prefetch links).

| Area | Endpoints | Code |
|---|---|---|
| Newsletter | `GET /api/challenge`, `POST /api/subscribe`, `GET+POST /api/confirm`, `POST /api/unsubscribe` | `main.py` |
| DOI confirmation page | GET page + POST click of every DOI link | `confirm_page.py` |
| Admin | `/api/actions`, `/api/admin/sites`, `/api/admin/quiz`, `/api/admin/mautic-instance` | `main.py` |
| Selbst-Check | `/api/selfcheck*` | `selfcheck_api.py` |
| CTA leads | `POST /api/lead`, `GET+POST /api/lead/confirm`, admin `/api/lead/submissions`, `/api/lead/sync/{id}/retry` | `leads_api.py` |
| Delivery after DOI | outbox with retries | `lead_sync.py` |
| Sinks | Odoo lead + subscriber sink, deprecated Mautic sink, per-site subscriber sink | `sinks.py`, `mautic_sink.py` |
| Odoo | the one Odoo client (JSON-RPC, allowlist) | `odoo_client.py` |
| LinkedIn login | `GET /api/auth/linkedin/start`, `GET /api/auth/linkedin/callback`, `POST /api/auth/session` | `auth_api.py` |
| Per-site brand | admin `/api/admin/brands*` (profile, logo, footers, redirects, origins, preview) | `brand.py`, `confirm_page.py` |
| Per-site routing | admin `/api/admin/routes*`, `/api/admin/deliveries*`; fan-out outbox | `routing.py`, `webhooks.py` |
| Schema | `db-patches/`, `db_migrate.py`, `scripts/sqlite_db.py` | |

---

## For Developers -- Integrating

See [API Reference](API.md) for full endpoint documentation. The flow is the same
for subscribe and unsubscribe: **challenge → answer** (exception: subscribe on a site with
`subscribe_quiz=0`, see "Website contract"). The example is the upstream (ludo) style.

```javascript
const BASE = "https://mauxy.engage.wapsol.de";
const KEY = "<your-site-key>";            // server-side secret; static sites embed a per-site key

// 1) Fetch a question, show choices, let the user pick an index.
const ch = await fetch(`${BASE}/api/challenge`, {
  headers: { Authorization: `Bearer ${KEY}` },
}).then((r) => r.json());          // { challenge, question, choices }

// 2) Submit with the chosen answer index.
async function subscribe(email, answerIndex) {
  const resp = await fetch(`${BASE}/api/subscribe`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${KEY}` },
    body: JSON.stringify({ email, challenge: ch.challenge, answer: answerIndex, company_website: "" }),
  });
  if (resp.status === 409) return { ok: false, reason: "quiz_failed" };   // re-ask the question
  if (resp.status === 401) return { ok: false, reason: "unauthorized" };
  if (resp.status === 503) return { ok: false, reason: "service_unavailable" };
  return { ok: true, ...(await resp.json()) };   // { status: "pending_confirmation" }
}
```

### CORS

Browser requests are restricted to whitelisted origins (`ALLOWED_ORIGINS`). If your
domain is not yet allowed, contact the service operator to add it. The site origins call the
canonical host `https://mauxy.engage.wapsol.de` (never the old `unsubscribe.engage.wapsol.de`):

```ini
ALLOWED_ORIGINS=https://simplify-erp.de,https://www.simplify-erp.de,https://ludo.de
# dev (site on the loopback alias): add http://10.0.99.1:5182
```

### Rate Limiting

Per IP: subscribe `SUBSCRIBE_RATE_LIMIT` (60/min), challenge `CHALLENGE_RATE_LIMIT` (30/min), unsubscribe
`RATE_LIMIT` (5/min). When exceeded, the proxy returns HTTP `429 Too Many Requests`. Your frontend should handle this gracefully (e.g. show "Please try again in a minute").

### Error Handling

| Scenario | What you see | What to do |
|---|---|---|
| **Invalid email format** | HTTP 422 | Show validation error |
| **Rate limit exceeded** | HTTP 429 | Ask the user to wait and retry |
| **Sink unreachable (unsubscribe; ludo subscribe)** | HTTP 503 | Show "try again later" message |
| **Quiz failed** | HTTP 409 | Fetch a new challenge, ask again |
| **Network failure** | `fetch` throws | Show a generic error message |

All other outcomes (email found, not found, sink errors) are intentionally masked as `200` (`ok` / `pending_confirmation`). Do not try to infer the result from the response.

#### 422 Response Body

FastAPI returns a structured validation error on `422`:

```json
{"detail": [{"loc": ["body", "email"], "msg": "value is not a valid email address", "type": "value_error"}]}
```

---

## For Operators -- Deployment & Configuration

### Development

```bash
pip install -r requirements.txt

# Set env vars (see .env.example), then:
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

### Configure

Copy `.env.example` to `.env` and fill in every value: the `DEPLOY_*` vars, the
`REGISTRY_*` creds, Odoo / SMTP / LinkedIn, the Mautic creds (while ludo uses Mautic), `MAUXY_SITES`,
`CHALLENGE_SECRET` and `CONFIRM_TOKEN_SECRET` (`openssl rand -hex 32`). `.env` is gitignored — no secret belongs in the repo.

### Deploy with `scripts/deploy.py`

One tool drives the whole rollout from `.env` (no secrets in git):

```bash
python scripts/deploy.py --dry-run            # preview rendered manifests
python scripts/deploy.py --build              # docker login + build + push DEPLOY_IMAGE
python scripts/deploy.py --secret             # sync the mauxy-credentials Secret
python scripts/deploy.py --apply              # render to k8s/rendered/ + kubectl apply
python scripts/deploy.py --build --secret --apply   # full deploy in one shot
```

`--secret` writes `mauxy-credentials` (every runtime variable: Odoo, SMTP, LinkedIn, Mautic,
`ALLOWED_ORIGINS`, `MAUXY_SITES`, `CHALLENGE_SECRET`, …) into `$DEPLOY_NAMESPACE` (default `mauxy`,
its own namespace). The deployment is `envFrom` that Secret, so all runtime config
lives there. Ensure the namespace + `DEPLOY_IMAGE_PULL_SECRET` exist first, and
that DNS for `DEPLOY_DOMAIN` points at the ingress.

### Environment Variables

| Variable | Purpose | Default |
|---|---|---|
| `MAUTIC_BASE_URL` | Mautic instance URL | *(required)* |
| `MAUTIC_USERNAME` | Mautic API basic-auth user | *(required)* |
| `MAUTIC_PASSWORD` | Mautic API basic-auth password | *(required)* |
| `MAUTIC_CLIENT_ID` / `MAUTIC_CLIENT_SECRET` | Mautic 7 API credential (OAuth2 client credentials); replaces basic auth when both are set | *(basic auth)* |
| `S2S_SITES` | Comma-separated site ids allowed to call `POST /v1/unsubscribe` | *(none = bridge off)* |
| `S2S_SECRET_<SITE>` | Per-site HMAC secret (>= 32 chars), site id upper-case, `-` -> `_` (e.g. `S2S_SECRET_SIMPLIFY_ERP`) | *(site off)* |
| `S2S_MAX_SKEW_SECONDS` / `S2S_RATE_PER_MINUTE` | Replay window of the signed timestamp / per-site limit | `300` / `120` |
| `MAUTIC_OPTOUT_SECRET` / `MAUTIC_OPTOUT_FIELD` | HMAC secret of the mail tokens / Mautic contact field holding them | *(tokens off)* / `mauxy_optout_token` |
| `MAUTIC_OPTOUT_ODOO` | Odoo relay of an unsubscribe: `off` or `blacklist` (mail.blacklist for an existing partner / lead only) | `off` |
| `KUMA_ALERT_TOKEN` | Bearer token of `POST /api/alert/kuma` (Uptime Kuma webhook, `kuma_alert.py`), >= 32 chars; only in the secret and in Kuma | *(endpoint off, 403)* |
| `KUMA_ALERT_RECIPIENTS` / `KUMA_ALERT_TEST_RECIPIENTS` | Comma list of alert recipients (Mautic contacts tagged `KUMA_ALERT_TAG`) / recipients of the admin override (`X-Mauxy-Admin`) | *(none)* |
| `KUMA_ALERT_EMAIL_ID` / `KUMA_ALERT_TAG` / `KUMA_ALERT_SOURCE` / `KUMA_DASHBOARD_URL` | Mautic admin email / contact tag / expected `source` / dashboard link base | `35` / `internal-admin` / `uptime.re-cloud.io` / `https://uptime.re-cloud.io/dashboard` |
| `KUMA_DEDUPE_SECONDS` / `KUMA_MONITOR_HOURLY` / `KUMA_GLOBAL_MAX` / `KUMA_GLOBAL_WINDOW` / `KUMA_WORKER_SECONDS` | Same (monitor, status) muted for / mails per monitor and hour before "flapping" / mails per window before digest / window / digest + prune interval | `1800` / `4` / `12` / `600` / `30` |
| `MAUTIC_VERSION` | Target Mautic version (manual); seeds the `mautic_instance` row, shown in `/health/detail` | *(unknown if unset)* |
| `ALLOWED_ORIGINS` | Comma-separated CORS origins | *(required)* |
| `RATE_LIMIT` | slowapi rate-limit for unsubscribe | `5/minute` |
| `SUBSCRIBE_RATE_LIMIT` / `CHALLENGE_RATE_LIMIT` | per-IP limits subscribe / challenge | `60/minute` / `30/minute` |
| `CONFIRM_RATE_LIMIT` | slowapi rate-limit for every confirm GET / POST (newsletter, lead, Selbst-Check) | `30/minute` |
| `ACTION_LOG_DB` | SQLite database path | `/data/actions.db` |
| `ADMIN_API_KEY` | Bearer token for `/api/actions`, `/api/admin/*`, lead admin | *(disabled if unset)* |
| `MIGRATE_STRICT` | Refuse to start when the DB is behind `db-patches/` | `true` |
| `MAUXY_SITES` | JSON array `{key, site, segment, topic, subscribe_quiz?, subscriber_sink?, doi_owner?}` — **seeds** an empty `sites` table | `[]` |
| `CHALLENGE_SECRET` / `CHALLENGE_TTL` | HMAC secret of the quiz tokens / lifetime (s) | *(quiz and newsletter (un)subscribe off if unset)* / `600` |
| `LEAD_SINK` / `SUBSCRIBER_SINK` | `odoo` / `none` (subscriber also `mautic`); `SUBSCRIBER_SINK` = fallback for sites without own sink | `odoo` |
| `ODOO_*`, `LEAD_*` | erp.wapsol + CTA leads, see "CTA leads" and `.env.example` | |
| `CONFIRM_TOKEN_SECRET` | HMAC secret signing the double opt-in token | *(required for subscribe)* |
| `CONFIRM_TOKEN_MAX_AGE` | Token lifetime in seconds | `86400` |
| `PUBLIC_BASE_URL` | Public URL of this mauxy: base of every DOI confirm link and of the LinkedIn redirect URI; prod `https://mauxy.engage.wapsol.de` (= `https://$DEPLOY_DOMAIN`) | *(required for subscribe)* |
| `PUBLIC_WEBSITE_BASE_URL` | Public URL of the website; confirm redirects here | *(required for subscribe)* |
| `MAIL_MODE` | `smtp` / `console` (dev only, prints bodies) / `memory` (tests) | `smtp` |
| `SMTP_HOST` / `SMTP_SECURITY` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASSWORD` / `SMTP_FROM` / `SMTP_REPLY_TO` / `SMTP_TIMEOUT` | mailcow SMTP, see "Mail (SMTP)" | `starttls`, 587, 30 s; host + from *(required for every mail)* |
| `MAIL_*` | mail limits / retries, see "Mail (SMTP)" | see `.env.example` |
| `SELFCHECK_*`, `MAUTIC_RADAR_*` | Self-check, see `.env.example` | see `.env.example` |
| `LINKEDIN_*`, `AUTH_*` | LinkedIn login, see "LinkedIn login" | login disabled until set |
| `DEFAULT_SITE` | site of leads / Selbst-Checks without a mapped origin | `simplify-erp` |
| `BRAND_LOGO_MAX_BYTES` | logo size cap | `65536` |
| `MAIL_SENDER_DOMAINS` | sender domains brand profiles may use | domain of `SMTP_FROM` |
| `OPTOUT_RESIGNUP_DAYS` | at most one re-signup DOI per site + address after an own opt-out in N days | `30` |
| `WEBHOOK_ALLOWED_HOSTS` / `WEBHOOK_TIMEOUT` / `WEBHOOK_SECRET_<REF>` | webhook host allow-list (empty = none) / timeout / one HMAC secret per target (>= 32) | empty / `10` |

### Runtime config (SQLite) & onboarding a site

The site registry, quiz bank and target Mautic version live in the SQLite DB and are
managed at runtime via admin CRUD (Bearer `ADMIN_API_KEY`) — no rebuild/redeploy.
Quiz content is seeded by a SQL patch (`db-patches/0002_seed_quiz.sql`); `MAUXY_SITES`
seeds the site keys (secrets) on first boot. The DB is authoritative afterwards. Each
site maps to its own quiz topic (`ludo`, `simplify-erp`, `re-cloud`; `odoo` is a generic
fallback).

To onboard a new site:

1. Author its question set (≈7 questions, easy for that site's audience, hard for a bot)
   and add them under a new topic:
   ```bash
   curl -X POST -H "Authorization: Bearer YOUR_ADMIN_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"topic":"newsite","id":"q1","q":"…?","choices":["A","B","C","D"],"answer":0}' \
     https://mauxy.engage.wapsol.de/api/admin/quiz
   ```
2. Register the site pointing at that topic:
   ```bash
   curl -X POST -H "Authorization: Bearer YOUR_ADMIN_TOKEN" \
     -H "Content-Type: application/json" \
     -d '{"key":"SECRET-KEY","site":"newsite","segment":"newsite","topic":"newsite","subscribe_quiz":true,"subscriber_sink":"odoo","doi_owner":"mauxy"}' \
     https://mauxy.engage.wapsol.de/api/admin/sites
   ```

Both are live on the next request (no restart). See `API.md` for the full admin surface.

> Site Bearer keys are stored in **plaintext** in SQLite (deliberate decision; TLS on the
> wire + RBAC on the PVC are the controls).

### Schema migrations (db-patches/)

The `actions.db` schema is a versioned artifact: each change ships as an integer-numbered
SQL patch in `db-patches/` (`NNNN_name.sql`), committed to git. Deployers apply pending
patches; the app only checks the version at startup and refuses to start if it's behind
(`MIGRATE_STRICT=false` downgrades that to a warning). In k8s an initContainer runs the
apply step before the app container, so first boot creates the schema automatically.

```bash
python scripts/sqlite_db.py --status          # current vs shipped schema version
python scripts/sqlite_db.py --migrate         # apply pending patches (deployer step)
python scripts/sqlite_db.py --generate NAME   # dev: auto-write the next patch from a schema diff
python scripts/sqlite_db.py --new NAME        # dev: scaffold an empty patch (content/DML)
python scripts/sqlite_db.py --pull            # copy the live PVC DB to a local data/actions.db
```

Shipped: 0001 init, 0002 quiz seed, 0003 website consent tables (DOI pending, self-check, leads,
outbox, login state/code), 0004 per-site policy, 0005 mail outbox, 0006 per-site brand + routing
(`site_brand`, `site_mail_footer`, `site_redirect`, `site_origin`, `site_route`, `route_delivery`;
`site` on leads / self-checks, `target` on `lead_sync`; seed: simplify-erp profile), 0007 `site_optout`
(mauxy's per-site do-not-contact record, hashed), 0008 re-signup (`source` self / admin, `resignup_at`,
`newsletter_pending.resignup`, audit `site_optout_lift`), 0009 `odoo_optout_mark` (provenance of mauxy's Odoo
opt-outs), 0010 Selbst-Check name / phone, 0011 simplify-erp accent = website CTA red `#ea5562` (only
replaces the 0006 seed value), 0012 Selbst-Check salutation (ms / mr / none). Tests with `ACTION_LOG_DB=:memory:` apply the patches
in-process. Never edit a deployed patch; add the next one.

Dev loop: change your local DB schema, run `--generate <name>`, review the emitted patch
(additive changes are auto; drops/retypes are flagged for manual editing), commit it. The
deployer applies it on the next rollout.

### Health & Monitoring

Three endpoints; `/health` and `/health/detail` always return HTTP 200.

| Endpoint | Purpose | Example response |
|---|---|---|
| `GET /health` | Kubernetes **liveness** probe (independent of every sink / Mautic / SMTP). | `{"status": "ok"}` |
| `GET /ready` | Kubernetes **readiness** probe: 200 when the local SQLite DB answers, else 503. Deliberately NOT tied to a sink (upstream tied it to Mautic): every endpoint degrades gracefully while erp.wapsol / Mautic is down. | `{"status": "ready"}` |
| `GET /health/detail` | Sink reachability (global + sinks pinned by sites), `ok` / `degraded`, login config, site count, quiz, target Mautic version, cache age (30 s). Always 200. | `{"status": "ok", "lead_sink": "odoo: reachable (18.0+e)", "subscriber_sink": "odoo: reachable (18.0+e)", "subscriber_sink_mautic": "mautic: reachable", "auth_linkedin": "configured", "sites": 2, "quiz": "configured", "mautic_version": "unknown", "cache_age_seconds": 3.1}` |

`degraded`: a sink is unreachable or misconfigured. Unsubscribe then returns `503`; confirmed
leads wait in the outbox and are retried (see "CTA leads").

---

## For Marketers -- Action Log

Every unsubscribe attempt is logged with a timestamp, the email address, the originating IP, and the outcome. You can query this log to audit compliance or debug issues.

### Querying the Action Log

The action log is available at `GET /api/actions` and requires a bearer token:

```bash
curl -H "Authorization: Bearer YOUR_ADMIN_TOKEN" \
  "https://mauxy.engage.wapsol.de/api/actions"
```

Replace `YOUR_ADMIN_TOKEN` with the value of the `ADMIN_API_KEY` environment variable. If the key is not set, the endpoint returns `403 Forbidden`.

### Query Parameters

| Parameter | Type | Description |
|---|---|---|
| `email` | string | Filter by email address |
| `result` | string | Filter by outcome: `ok`, `not_found`, or `error` |
| `limit` | int | Number of records to return (1-500, default 50) |
| `offset` | int | Skip this many records (for pagination) |

### Example Queries

**All recent actions (last 50):**

```bash
curl -H "Authorization: Bearer YOUR_ADMIN_TOKEN" \
  "https://mauxy.engage.wapsol.de/api/actions"
```

**Actions for a specific email:**

```bash
curl -H "Authorization: Bearer YOUR_ADMIN_TOKEN" \
  "https://mauxy.engage.wapsol.de/api/actions?email=user@example.com"
```

**Only successful unsubscribes:**

```bash
curl -H "Authorization: Bearer YOUR_ADMIN_TOKEN" \
  "https://mauxy.engage.wapsol.de/api/actions?result=ok"
```

**Page 2 of results (records 51-100):**

```bash
curl -H "Authorization: Bearer YOUR_ADMIN_TOKEN" \
  "https://mauxy.engage.wapsol.de/api/actions?limit=50&offset=50"
```

### Understanding Results

Rows carry `action` (`subscribe` / `confirm` / `unsubscribe`) and `site`.

| Result | Meaning |
|---|---|
| `ok` | unsubscribe: opted out in the site's sink (Odoo subscription / Mautic DNC); ludo subscribe: added to the Mautic segment |
| `not_found` | unsubscribe: no subscription for that address. Nothing changed. |
| `subscribe_ok` / `subscribe_already_confirmed` / `subscribe_dnc_skip` / `subscribe_throttled` | DOI mail sent / no mail (already, blocked, > `MAX_PENDING_PER_EMAIL`) |
| `confirm_ok` / `confirm_invalid` / `confirm_expired` / `confirm_error` | DOI click outcome |
| `unsubscribe_queued` | routed site: opt-out queued to every target (`error_detail` = `routed:<n>`); per-target outcome in `/api/admin/deliveries` |
| `subscribe_resignup_throttled` / `confirm_dnc_refused` | re-signup cap hit (no mail) / click on a blocked address (nothing delivered, confirmed page) |
| `quiz_failed` / `honeypot` / `subscribe_honeypot` | gate rejected (no sink touched) |
| `sink_error` / `sink_unreachable` / `mautic_unreachable` / `error` | sink problem; `error_detail` has more |

---

## Newsletter Signup (Double Opt-In)

Applies to `doi_owner=mauxy` sites (simplify-erp). `doi_owner=sink` sites (ludo) keep the upstream
flow: contact into the Mautic segment at once, Mautic's campaign sends the opt-in; responses
`200 pending_confirmation` / `401` / `409` / `502` / `503` as before.

`POST /api/subscribe` (payload: `website/src/config/api.ts`) starts a double opt-in **without
writing to any sink** (the job only reads: already subscribed / blacklisted -> no mail): the request is kept in SQLite (`newsletter_pending`) and a confirmation link is
mailed via SMTP. Every valid request (new, already confirmed, DNC, throttled, Mautic down) gets the same immediate
`200 {"status": "pending_confirmation"}`; the contact-dependent work runs after the response as a job
(`jobs.py`), so neither content, status code nor timing reveal anything (T-SEC-017/018). `consent` must be `true`; the consent
timestamp is the server time of the click; `pageUrl` must be on an `ALLOWED_ORIGINS` origin.

The mail link `GET /api/confirm?token=...` is READ-ONLY: it checks signature + age and a matching
unused pending record (SHA-256, constant-time) and shows a minimal confirmation page with a
"Bestätigen" / "Confirm" button (form POST, no JS; invalid / expired / used -> uniform neutral page).
Only the click, `POST /api/confirm` (form field `token`, Origin / Referer must be mauxy itself when
sent), claims the token atomically (single use), then the subscriber sink subscribes (Odoo:
`mailing.contact` / `mailing.subscription` on `ODOO_LIST_NEWSLETTER_ID`; deprecated Mautic: tag
`newsletter_confirmed`). Blacklisted / DNC -> burnt, error page; sink down -> token stays valid. 303 to
`${PUBLIC_WEBSITE_BASE_URL}/{locale}/newsletter/confirmed` (or `confirm-error?reason=...`). Details:
API.md "DOI mail links".

Security review 2026-11-09: (1) link prefetch by mail scanners (Safe Links, Proofpoint, Mimecast)
burnt tokens and wrote to sinks / created leads on GET -> two-step GET page + POST click for all
three DOI flows (T-SEC-020..038); (2) throttle race: COUNT-then-INSERT let parallel requests exceed
`MAX_PENDING_PER_EMAIL` and the mailer's per-recipient limit -> each cap is one atomic conditional
`INSERT ... SELECT ... WHERE (SELECT COUNT(*) ...) < cap` with a rowcount check (T-SEC-040..045).

Security review 2026-11-08 (enumeration, token replay, consent validation, pre-confirmation CRM
writes): fixed, tests T-SEC-001..018. Tokens issued by the earlier flow are refused (users re-subscribe).

### Website contract (simplify-erp.de, after this merge)

The site entry `simplify-erp` exists in `sites` (patch 0004: `subscribe_quiz=0`, `subscriber_sink=odoo`,
`doi_owner=mauxy`). Its key is a **public identifier** (it ships in the browser bundle, e.g.
`VITE_MAUXY_SITE_KEY`); the protection is the DOI + rate limits, not the key's secrecy.

- Subscribe: `POST /api/subscribe`, headers `Content-Type: application/json` and
  `Authorization: Bearer <simplify-erp site key>`, body unchanged
  `{"email", "locale": "de"|"en", "source": "[a-z0-9-]{1,40}", "consent": true, "pageUrl": "<page on an ALLOWED_ORIGINS origin>", "company_website": ""}`
  (`consentedAt` optional, ignored). No `challenge` / `answer` needed. Answers: `200 pending_confirmation`
  (always, for every address), `401` (key missing / wrong), `422`, `429`, `503`.
- Unsubscribe: quiz REQUIRED (no confirmation mail stands in for it). First `GET /api/challenge` with the
  same Bearer header -> `{challenge, question, choices}`; show question + choices; then `POST /api/unsubscribe`
  with the Bearer header and `{"email", "challenge", "answer": <0-based index>, "company_website": ""}`.
  Answers: `200 {"status":"ok"}` (always, whether subscribed or not), `401`, `409 quiz_failed` (fetch a new
  challenge), `422`, `429`, `503` (sink down). Newsletter mails from Odoo carry Odoo's own unsubscribe link
  (no quiz) -- the website form is the second way.
- Host: every call goes to `VITE_MAUXY_URL` = `https://mauxy.engage.wapsol.de` (= `PUBLIC_BASE_URL`).
- CORS: the site origin in `ALLOWED_ORIGINS` (GET + POST, headers `Content-Type`, `Authorization`).
- Lead CTAs, Selbst-Check and LinkedIn login are unchanged (Origin allowlists, no site key).
- Selbst-Check body since 2026-11-09: + `name` (required) and `phone` (optional), API.md "Website contract:
  Selbst-Check body"; rollout switch `SELFCHECK_NAME_REQUIRED`. + `salutation` (ms / mr / none, required),
  rollout switch `SELFCHECK_SALUTATION_REQUIRED` (README "Selbst-Check", Salutation).

### One-time Mautic setup (DEPRECATED, only for sites on the Mautic sink)

- Contact fields `newsletter_locale`, `newsletter_source`, `newsletter_consented_at` (date/time),
  `newsletter_page_url`; tags `newsletter_confirmed`, `migration_radar_confirmed`.
- SMTP credentials (mailcow) in the secret; Mautic e-mail templates are no longer used.

## Mail (SMTP)

One mail path: `mailer.py` (`send(...)`), used for DOI links, the self-check result (later with
the report PDF / rendered images), operator notifications. No second SMTP code anywhere.

- Server: mailcow `mail.mc1.simplify-erp.de`. `SMTP_SECURITY=starttls` (587, default) or `ssl` (465).
  TLS is mandatory: `ssl.create_default_context()` (certificate chain + hostname verified, TLS >= 1.2).
  STARTTLS not offered -> mail refused, never plaintext; AUTH only inside TLS. No "none" mode.
  `SMTP_CA_FILE` only for a local mock server (tests); never in stag / prod.
- MIME: `multipart/alternative` (text + HTML), inline images via Content-ID (`multipart/related`),
  attachments (`multipart/mixed`); UTF-8 everywhere, RFC 2231 filenames (umlauts).
- Branded HTML (`mail_html.py`): HTML twin of the plain text for sites WITH a brand profile (Selbst-Check
  result + DOI); no profile = plain text only (as before 0006). Table layout, inline CSS, max 600 px, one
  `<style>` for mobile + dark-mode media queries only, no scripts / forms / web fonts / remote images /
  tracking pixels, logo inline via Content-ID (PNG only; WebP or none -> wordmark text), every element
  with a unique id, `lang`, preheader. All values html-escaped (name, brand values, rule texts); links only
  to URLs the code passes (brand website, imprint, privacy, the DOI link). Text colours picked by WCAG
  contrast against the brand colours. Tests T-HTML-0xx (`tests/test_mail_html.py`).
- Dark mode (HTML mails): `color-scheme` / `supported-color-schemes` metas + `:root{color-scheme}`; every
  coloured element carries an `mx-*` class; ONE rule table (`Palette.dark_rules`) renders the
  `prefers-color-scheme: dark` block (Apple Mail, iOS, Outlook macOS / mobile) and the Outlook.com
  `[data-ogsc]` (text, borders) / `[data-ogsb]` (backgrounds) duplicates. Dark pairs >= 4.5:1 (text, links,
  traffic-light labels), >= 3:1 (button, bars); simplify CTA stays #ea5562 with white text. Logo: on a white
  rounded badge in every mode (also painted as `linear-gradient`, which Gmail's forced inversion leaves
  alone), no second dark logo asset. Limits: Gmail apps ignore media queries and invert by their own rules
  (light design built to survive it: no light-grey text, no text on images); Gmail web, Yahoo show light;
  Outlook Windows inverts partly and ignores CSS. Tests T-HTML-050..057.
- Attachments: `mailer.Attachment(filename, bytes, mime_type, inline_cid=None)` -- bytes generated by
  mauxy only (no paths, URLs or uploads), allow-list `MAIL_ATTACHMENT_TYPES` (pdf, png, jpeg, webp),
  content checked against the type (magic bytes), total <= `MAIL_MAX_BYTES` (10 MiB).
- Recipients: audience `doi` (the DOI mail itself; no attachments), `confirmed` (after the DOI click),
  `internal` (only `MAIL_INTERNAL_RECIPIENTS`, `SELFCHECK_NOTIFY_TO`, `LEAD_NOTIFY_TO`). One recipient per
  mail, no Cc/Bcc, addresses validated, CR/LF stripped from header text (EmailMessage API). No endpoint
  takes a recipient + content from outside: no open relay.
- Delivery: `send()` is awaited from background jobs only; `mail_outbox` (patch 0005) makes it idempotent
  per Message-ID (`<hash.mauxy@<SMTP_FROM domain>>`, deterministic per caller key), retries 4xx /
  network with backoff (`MAIL_MAX_ATTEMPTS`, `MAIL_BACKOFF_SECONDS`), 5xx / TLS / auth fail at once,
  queued mails resume after a restart; the MIME blob is dropped once delivered; rows kept 7 d.
  Per-recipient limit `MAIL_RECIPIENT_HOURLY_LIMIT` (internal exempt). Headers: Date, Message-ID,
  Auto-Submitted, Reply-To (`SMTP_REPLY_TO` default), List-Unsubscribe (+ One-Click) for list mails only.
- Logs: message-id, recipient hash, state, error class / SMTP code. Never bodies, attachments, subjects,
  addresses or credentials. `MAIL_MODE=console` prints whole mails: dev only.

### MITM risk assessment (mail)

| Path | Threat | Control | Residual risk |
|---|---|---|---|
| mauxy -> mailcow (SMTP submission) | interception / credential theft, STARTTLS stripping | TLS mandatory, chain + hostname verified, fail closed when STARTTLS is missing, AUTH only after TLS | low; a rogue CA-trusted cert or a compromised cluster node could still read mails -> app password scoped to the sender mailbox, rotate on suspicion |
| mailcow -> recipient MX | opportunistic TLS between MTAs, downgrade possible | mailcow config (MTA-STS / DANE for our domain is the owner's choice), no secrets in mail bodies beyond the one-time DOI link | medium for content confidentiality (normal for e-mail); DOI links are single-use, expire after 24 h |
| DOI link in the mail | link read by an attacker | single-use, signed, 24 h, SHA-256 at rest, no address in the URL | low |
| Attachments | malicious content | server-generated only, type allow-list + magic bytes, size cap | low |

### Sender / DNS checklist (owner)

1. mailcow: mailbox for the `SMTP_FROM` address (e.g. `ach@simplify-erp.de` or a dedicated
   `noreply@simplify-erp.de`) and an **app password** for mauxy (`SMTP_USER` = mailbox, `SMTP_PASSWORD` = app
   password); sender address must be allowed for that login (mailcow "sender ACL").
2. SPF for the `SMTP_FROM` domain includes the mailcow host (e.g. `v=spf1 mx a:mail.mc1.simplify-erp.de -all`).
3. DKIM key for the domain in mailcow, TXT record `dkim._domainkey.<domain>` published, signing active.
4. DMARC `_dmarc.<domain>` (at least `p=quarantine`, `rua=` reporting), aligned with SPF / DKIM.
5. PTR / rDNS of the mailcow IP matches the HELO name; certificate of `mail.mc1.simplify-erp.de` valid for
   that name (mauxy verifies it).
6. Optional: MTA-STS / TLS-RPT for the domain.

## Selbst-Check (simplify-erp.de, flywheel SPEC-020)

| Endpoint | Purpose |
|---|---|
| `POST /api/selfcheck` | `{email, salutation?, name, phone?, lang, picks[mail,call,radar], answers, stay?, rules_version, consent: true, company?, company_website}`. `name` / `phone`: see below. Origin must be in `SELFCHECK_ALLOWED_ORIGINS` (else 403). Answers validated against the vendored rules (422). One DOI mail listing the picks. Immediate uniform `200 pending_confirmation`; storage + DOI mail run as a job after the response. |
| `GET /api/selfcheck/confirm?token=` | DOI mail link, read-only: confirmation page with a "Bestätigen" button (API.md "DOI mail links"). |
| `POST /api/selfcheck/confirm` | The click (form field `token`), single-use. Result mail (pick `mail`), then the outbox: Migration Radar via the subscriber sink (pick `radar`, not blacklisted), `crm.lead` (picks `mail` / `call`; Radar alone = no lead), notification to `SELFCHECK_NOTIFY_TO` (always: quote request, call yes/no, answers, CRM lead id). 303 to `/{lang}/selbst-check?bestaetigt=1` (misconfigured: `=fehler`). Optional field `company` names the lead. |
| `POST /api/selfcheck/event` | `{event: started|completed|exited_early|submitted, lang}` -> 204. Stores day + event + lang only; global rate-limit key (IP never read), access-log lines dropped. |
| `GET /api/selfcheck/submissions` | Admin (Bearer `ADMIN_API_KEY`): confirmed (or pending) submissions. |
| `GET /api/selfcheck/stats` | Admin: counters per day (success metric "completed checks"). |

Name + phone (owner request 2026-11-09, db-patches/0010, tests T-SC-160..199):

- `name` (first + last in one field): required (422 if missing, blank or > 100 chars after cleaning);
  whitespace runs (tab / newline too) -> one space, other control and direction characters removed.
  `phone` optional: digits, spaces, `+ ( ) / -` only, at least one digit, max 40; blank = absent.
- Stored in `selfcheck_submission.name` / `.phone`, same retention as the e-mail (row deleted). Never in
  the DOI mail (server text only).
- After the click: `crm.lead` `contact_name` = name, `phone` = phone (not with a linked partner, see
  "What is written to erp.wapsol"; then in the description), title "... – company or name or e-mail",
  `partner_name` = company as before; result mail opens "Guten Tag {name}," / "Hello {name}," (name
  HTML-escaped; neutral greeting without name); operator mail + lead description list Name / Phone (English, README "Language").
- Rollout switch `SELFCHECK_NAME_REQUIRED` (default `true`): 1) deploy mauxy with `false` (the live
  website does not send `name` yet; a missing name is accepted, a blank / invalid one never), 2) deploy
  the website, 3) set `true` (`.env`, `scripts/deploy.py --secret`, restart). Same for the `/api/lead`
  alias `kind: selfcheck`; other kinds and LUDO unchanged.

Salutation (owner request 2026-11-09, db-patches/0012, tests T-SC-200..229 + T-SAL cases):

- `salutation`: `ms` | `mr` | `none`, optional (owner 2026-11-10: guess, don't ask). Sent = stated, wins.
  Missing -> guessed from the first name (`selfcheck_api.guess_salutation`, lib `gender-guesser`, GPLv3,
  server side only): typed prefix Frau / Herr / Mr / Ms wins; academic titles skipped; German name data
  first, worldwide fallback (decisive male / female only); double names whole, else first part; lone token
  or undecidable (Kim, unknown names) -> `none` = neutral greeting. Unknown value -> 422.
- Stored in `selfcheck_submission.salutation` (resolved value, same retention); rows of before 0012: NULL (= none).
- Result mail greeting (contact's language, plain text literal, HTML part escaped; DOI mail unchanged, no name):
  de `ms` "Sehr geehrte Frau {Nachname}," / `mr` "Sehr geehrter Herr {Nachname}," / `none` "Guten Tag {Name},";
  en `ms` "Dear Ms {Last name}," / `mr` "Dear Mr {Last name}," / `none` "Hello {Name}," (as before).
  Surname (`selfcheck_api.surname`) = last whitespace token, lower-case particles before it kept (von, van,
  de, zu, ...), leading academic titles kept (Prof. / Dr. / Dr.-Ing. / h.c.): "Prof. Dr. Max Mustermann" ->
  "Sehr geehrter Herr Prof. Dr. Mustermann". Single token = as is.
- `crm.lead.title`: `ms` -> `base.res_partner_title_madam`, `mr` -> `base.res_partner_title_mister`
  (ids via read-only `ir.model.data` search, cached; never created; missing -> no title + warning).
  Operator mail + lead description: "Salutation: Ms / Mr / not given" (English).
- `/api/lead` kinds with a name (contact, inquiry, webinar, checkout): `salutation` optional, same enum,
  missing -> guessed from the name -> title + "Salutation:" line.
- `SELFCHECK_SALUTATION_REQUIRED` (default `false` since 2026-11-10): `true` = require the stated value.

Result mail (owner request 2026-11-09, "brand beautified"): `multipart/alternative`, the plain text unchanged
as the fallback, plus a branded HTML part from the same engine values (`mail_html.selfcheck_result`): greeting
with the name, verdict (serif headline) + chips, the five areas as traffic-light rows (gut / prüfen / handeln),
the three risks (numbered, "Weiterlesen" to `/{lang}/wissen/<slug>` on the brand website), the waves, the
Richtangebot box with precision ("präzise · aus 13 von 13 Antworten" + bar), stay costs, button "Ergebnis
online ansehen" (`/{lang}/selbst-check` on the brand website), the answers, signature = brand footer, legal
line (legal entity, imprint, privacy). Colours: primary = stripe, wave numbers, links; accent = the button.
The DOI mail gets the same frame (paragraphs + "Bestätigen" button + the link as text); no logo there,
because attachments to an unconfirmed address are refused (mailer policy) -> wordmark header.
Preview: `tests/venv/bin/python` + `selfcheck_api.result_mail(row)` / `doi_mail(...)`.

Microsoft -> Odoo comparison (flywheel SPEC-022, owner decision 2026-11-10 / D-065: "price comparison will be
emailed after a self-check"; tests T-MSC-080..093 shared with flywheel, T-MSC-100..112 here):

- Request: `stay` may also carry `customisations`, `history_years`, `office_seats` (whole numbers, optional,
  limits from the vendored `mscalc.json`: 500 / 40 / 10000; 2.5 or "3" -> 422). Old payloads stay valid.
  The website sends them only for answer `system: ["ms"]`; amounts never sit in browser storage.
- After the click, for `system` with `ms` and stay figures: `vendor/selfcheck/mscalc.py` computes 5 years stay vs
  move (migration range, break-even month). Result mail (pick `mail`): block "Microsoft oder Odoo: Kosten über 5
  Jahre" before "Ihre Antworten", plain text + HTML, contact's language. Operator mail + crm.lead description: one
  English line `Microsoft -> Odoo 5y ...`.
- Gate (`mscalc.mail_figures_allowed`): customer figures only when `customer_mail_figures` is true in
  `mscalc.json` AND no rate is `owner_to_confirm`. Otherwise the customer gets the neutral sentence "Den Vergleich
  ... sende ich Ihnen persönlich"; the operator line still has the figures, marked `UNCONFIRMED RATES (n owner_to_confirm)`.
  Release = owner confirms the rates + flips the switch in flywheel, then sync + redeploy mauxy.
- Rollout: deploy mauxy first (it accepts the new fields and the new `system` option `ms`), then the website.

Rules: `vendor/selfcheck/` is a copy of flywheel `backend/libs/selfcheck.py` + `website/src/data/selfcheck.json`
(+ `mscalc.py`, `mscalc.json`, `mscalc_cases.json`),
refreshed with `python scripts/sync_selfcheck.py --mauxy <this repo>` in flywheel. Retention: pending
7 days, confirmed 90 days (`SELFCHECK_*_DAYS`). Local dry run: `MAIL_MODE=console` prints mails instead of sending.

## CTA leads (flywheel SPEC-021)

`POST /api/lead` with `kind` = `contact` | `inquiry` | `webinar` | `checkout` | `upgrade_check` | `selfcheck`
(selfcheck = alias of `POST /api/selfcheck`). Per-kind schema, extra fields refused, lengths
limited, no control characters; honeypot `company_website`; Origin must be in
`LEAD_ALLOWED_ORIGINS`; `newsletter: true` = the ticked newsletter box, confirmed by the same DOI.

| kind | required | optional |
|---|---|---|
| contact | email, lang, name, company, message (<= 4000) | phone, newsletter, page_url |
| inquiry | email, lang, subject_id, subject_title, subject_type (app/page/webinar/card/offer) | name, company, phone, message (<= 2000) |
| webinar | email, lang, name, company, webinar_id, webinar_title, date (ISO with zone, -1 d .. +2 y) | newsletter, page_url |
| checkout | email, lang, name, company, product_id, product_title, price_net, order_ref `ORD-...`, billing {street, postal_code, city, country ISO-2}, terms: true | phone, bundle, technology, services[<=20], vat_id, currency EUR |
| upgrade_check | email, lang, version (13..19 / older / unknown) | edition (community/enterprise/unknown), modules_band (0 / 1-4 / 5-9 / 10-19 / 20+ / unknown), modules (<= 8000), company, callback + phone (both or neither), newsletter (info box), consent_version, page_url |

Every kind (incl. `selfcheck`) also takes the optional visitor attribution (`attribution.py`):
`utm_source`, `utm_medium`, `utm_campaign`, `utm_term`, `utm_content` (each <= 100 characters, single
line) and `referrer_host` (host name only, never a full URL). The website sends the first-touch
values of the visit (kept in memory, no cookie). mauxy writes them as one `Attribution:` line into
the crm.lead description and maps source / medium / campaign to EXISTING utm.* records, per field
in this order: gate (e.g. upgrade_check) > visitor > routed target > env default; the first name
that exists in Odoo wins. Selbst-Check stores them in `selfcheck_submission.attribution`
(db-patch 0013).

Flow: immediate `200 {"status":"pending_confirmation"}`; storage + ONE DOI mail (server-side text
only) run as a job; throttle `MAX_PENDING_PER_EMAIL` / 24 h, silent, atomic. The mail link
`GET /api/lead/confirm?token=` only shows the confirmation page; the click `POST /api/lead/confirm`
(own salt, single use) burns the token and queues the delivery, 303 to
`/{lang}/anfrage/bestaetigt?art=<kind>` (misconfigured `/{lang}/anfrage/fehler`; invalid / used token:
neutral page).

Delivery (`lead_sync.py`, table `lead_sync`, UNIQUE per submission = at most one lead):
subscriptions first, then the lead; each finished step is stored. `SinkTransient` -> retry with
backoff (`LEAD_SYNC_BACKOFF_SECONDS` x 2^n, max 1 h, `LEAD_SYNC_MAX_ATTEMPTS`), resumed after a
restart. A retry first looks for the lead of an earlier attempt (marker `Reference: mauxy-<hex>` in
the description), so a lost response never yields a duplicate. Permanent failure / retries
exhausted -> mail with the whole submission to `LEAD_NOTIFY_TO`; after fixing the cause:
`POST /api/lead/sync/{id}/retry` (admin). Delivered rows keep only ids (`odoo_lead_id`, list
results); submissions are deleted after `LEAD_RETENTION_DAYS` (30), unconfirmed after 7 days.

### Language (owner decision 2026-11-09)

- FOR THE OWNER = English: crm.lead title + description (all kinds incl. Selbst-Check; answers / picks /
  precision rendered with the rules engine's `en` labels, notify subject `mail.notify.subject.en`),
  operator mails (`SELFCHECK_NOTIFY_TO`, `LEAD_NOTIFY_TO`: lead by mail, failed CRM / routed delivery),
  admin API messages, log lines. The contact's language stays visible as `(language de|en)`.
- TO THE CONTACT = the submission's locale (`lang` / `locale` from the website page, stored with every
  submission): DOI mails, confirmation page, redirect, Selbst-Check result mail, brand footer of that
  locale. Unknown locale -> the site's brand `default_locale` (`brand.locale_for`), unbranded -> `de`.
  Neutral page: bilingual by design (no locale from an invalid token). Unsubscribe answers are JSON
  status codes only (the website renders the text). Tests T-LANG-0xx.

### What is written to erp.wapsol (and nothing else)

- `crm.lead` create: `name` (English: "Website: Contact request – Muster GmbH", "Self-Check: SAP ECC / R/3 +2 – Muster GmbH" (first system + count of the others; full list in the description), ...
  from submitted fields only), `type=lead`, `user_id=ODOO_LEAD_USER_ID`, `description` (plain text,
  HTML-escaped: submitted content, Selbst-Check answers + result text from the shared rules engine,
  what was requested, UTM line, marker), `source_id` / `medium_id` / `campaign_id` (existing UTM records
  by name: `ODOO_UTM_SOURCE`, `ODOO_UTM_MEDIUM`, campaign = kind; missing -> left empty, warning),
  optional `team_id`, `tag_ids`, `title` (stated salutation ms / mr -> standard res.partner.title by
  xml id; lead field only, also with a linked partner). Exactly one active `res.partner` with that e-mail -> `partner_id`
  (+ `contact_name`); then NO `email_from` / `phone` (crm.lead's inverse would write them onto the
  partner). Otherwise `contact_name`, `partner_name`, `email_from`, `phone`.
- `crm.lead.message_subscribe` (Ashant's partner) only if Odoo did not already auto-follow him.
- `mailing.contact` create (name, email, company_name + one subscription line) or
  `mailing.subscription` create (existing contact joins the list; the contact is not changed);
  `mailing.subscription.write({'opt_out': ...})`: opt-out on unsubscribe, re-subscribe after a new
  DOI. Blacklisted addresses (`mail.blacklist`) are never (re)subscribed.
- Never: write / unlink / merge on `res.partner` or existing leads, UTM create. Enforced twice:
  `odoo_client.ALLOWED` / `WRITE_FIELDS` (client) and the bot's Odoo group (server).

### erp.wapsol setup (owner, one-time)

1. Group `Website Bot (mauxy)` (Settings > Technical > Groups), no implied groups. Access rights:
   `res.partner` read; `res.users` read (default); `crm.lead` read + create + write; `utm.source`,
   `utm.medium`, `utm.campaign` read; `ir.model.data` + `res.partner.title` read (Odoo default for
   internal users; salutation -> title); `mail.blacklist` read; `mailing.list` read;
   `mailing.contact` read + create; `mailing.subscription` read + create + write. No unlink anywhere.
2. Record rules for the group: `crm.lead` read + write `[('create_uid', '=', user.id)]` (only its own
   leads; write is needed by Odoo's message_subscribe, mauxy never calls write on leads);
   `mailing.subscription` read/create/write `[('list_id', 'in', [<newsletter id>, <radar id>])]`;
   `mailing.contact` read/create `[('list_ids', 'in', [<ids>])]` (or no rule if contacts of other
   lists must be found to avoid duplicates -- then read only).
3. User `website-bot` (internal user, NOT portal, no other groups; e-mail notifications off), group
   from 1, API key (Preferences > Account Security > New API key, name "mauxy"). If Odoo requires
   a sales group for crm.lead creation, add "Sales / User: Own Documents Only" and keep rule 2.
4. Email Marketing: lists "Newsletter" and "Migration Radar" -> ids into `ODOO_LIST_*_ID`.
   Unsubscribe link in mailings = Odoo's own (opt-out lands on the same `mailing.subscription`).
5. UTM: source `simplify-erp.de`, medium `Website` (exists by default), campaigns `selfcheck`,
   `contact`, `inquiry`, `webinar`, `checkout`.
6. Ashant's `res.users` id -> `ODOO_LEAD_USER_ID`; optional CRM team -> `ODOO_LEAD_TEAM_ID`.
7. Secret `mauxy-credentials` (namespace of mauxy, see `k8s/secret.yaml.example`): `ODOO_URL`, `ODOO_DB`,
   `ODOO_USER`, `ODOO_API_KEY`, `ODOO_LEAD_USER_ID`, `ODOO_LIST_NEWSLETTER_ID`, `ODOO_LIST_RADAR_ID`,
   `LEAD_ALLOWED_ORIGINS`, `LEAD_NOTIFY_TO` (+ existing SMTP / token / origin keys). Never in git.
8. Check, read only: `python scripts/odoo_smoke.py --env-file <file with the bot credentials>`
   (version, bot login + groups, Ashant, teams, UTM, lists, needed rights True, forbidden rights False).

Deploy order: mauxy first (new endpoints, Odoo sinks), then the website.

### Local run (fake Odoo, mails on the console)

`PYTHONPATH=. tests/venv/bin/python tests/scripts/run_local.py` -> `http://10.0.99.1:8020`,
`GET /__fake_odoo` shows what was written. Refuses any `ODOO_URL` other than the fake.

### Security notes

- MITM: Odoo and SMTP only over TLS with certificate verification (`odoo_client` refuses http; mail: see
  "MITM risk assessment (mail)");
  the browser reaches mauxy over HTTPS (ingress). Risk low while TLS is verified; a compromised
  CA / proxy with a trusted cert could read the API key and lead data -> keep the bot's rights
  minimal (rules above) so a stolen key can only create leads / list entries, never read sales,
  invoices or change partners. Rotate the key on suspicion (Odoo API keys page).
- Personal data: pending submissions in mauxy SQLite (7 d), confirmed ones 30 d (then only in
  Odoo, the system of record; deletion requests there). No IP / user agent stored for leads.
- Scale: one replica, deployment strategy `Recreate` (SQLite on ONE RWO Longhorn volume,
  in-process outbox; a rolling surge pod could not mount the volume). More replicas need a shared DB
  and a leader for the outbox.


### Kostenlose Upgrade-Prüfung (`upgrade_check`, flywheel G06)

`upgrade_check.py`. Days computed server-side (rule 1 + 0.5 x (19 - version), target Odoo 20; browser
values refused), no euros. Switch `UPGRADE_CHECK_FLOW`:
- `direct` (default, spec recommendation, owner decision pending): crm.lead at submit (Art. 6 (1) b GDPR,
  quote requested), ONE receipt mail (server-side text only, due time in working hours). A ticked info
  box gets its own DOI link in that mail; the click adds only the newsletter list (redirect
  `art=upgrade_check_info`). Same per-address cap.
- `doi`: like every other kind (DOI first, lead + newsletter after the click, `art=upgrade_check`).

Lead: title `[★ ]Website: Upgrade check v16→v20 CE – <company or domain>` (★ = version <= 17, >= 5 own
modules or callback), English description with honest fit, hot signal, C-M / C-P, consent version,
line `upg`, gate `g06`, the pasted list. Standard fields only (no `x_` fields before the CRM write list
is approved). UTM: source per site, campaign `UPGRADE_CHECK_CAMPAIGN`; the records must exist in
erp.wapsol (missing = left out).

| Variable | Purpose |
|---|---|
| `UPGRADE_CHECK_FLOW` | `direct` (default) or `doi` |
| `UPGRADE_CHECK_CAMPAIGN` | utm.campaign name, default `g06-upgrade-2027q1` |
| `UPGRADE_CHECK_UTM_SOURCES` | `site=source,...`, default `simplify-erp=free-check`; unmapped site -> `free-check-<site>` |
| `UPGRADE_CHECK_SLA_HOURS`, `UPGRADE_CHECK_HOLIDAYS` | 24; ISO dates skipped by the Mon-Fri clock |

runludo.com: add `https://runludo.com` to `LEAD_ALLOWED_ORIGINS` and map it in `site_origin` (site `ludo`)
so the source becomes `free-check-runludo` and the mail carries the LUDO brand.

## LinkedIn login (website visitors, sign-in only)

Replaces app2li (retired 2026-11-08). OpenID Connect scopes `openid profile email` only.
LinkedIn **posting** (as Ashant or the company page) is NOT part of mauxy and belongs to the internal
flywheel side: no publishing scopes, no member tokens in mauxy.

```
site login()  --GET /api/auth/linkedin/start?lang&return&binding-->  mauxy
   mauxy: return path checked (same-site path), state row (hashes only), signed state (10 min),
          Set-Cookie __Host-mauxy_li (HttpOnly, Secure, SameSite=Lax, 10 min)  --302-->  LinkedIn
LinkedIn  --302 /api/auth/linkedin/callback?code&state-->  mauxy
   mauxy: state signature + age, single use (burnt first), cookie == state, code -> token ->
          userinfo over verified TLS (token dropped), profile parked 60 s under a one-time code
          --302-->  {site}/{lang}/auth/callback?code=<one-time>   (errors: ?error=<code>)
site  --POST /api/auth/session {code, binding}  (Origin = that site)-->  mauxy
   mauxy: single use, 60 s, binding == the one sent at start -> {profile, session (1 h), return}
```

- **Return target**: only a path `/de/...` or `/en/...` on an allowed site (`AUTH_ALLOWED_ORIGINS`;
  multi-site: the Referer picks among the allowlisted origins, else the first). Full URLs, `//`,
  backslashes, encoded slashes, dot segments, `user@host` and the callback itself: 400.
- **Login CSRF**: the state is bound to the browser by the cookie; the one-time code to the tab by
  the `binding` (sessionStorage on the site). A code injected via a link or read from a log is useless.
- **No PII in URLs**: the site only ever sees `code` or `error`; `error_description` is never
  reflected. Profile = `sub`, `name`, `given_name`, `family_name`, `email` (only when LinkedIn says `email_verified` is exactly true; also a signed session claim),
  `email_verified`. No picture, no company (LinkedIn OIDC has none).
- **Stored**: `auth_state` (hashes, 10 min), `auth_code` (profile, max 60 s, deleted on exchange,
  purged every 30 s), one audit line per login in `action_log` (result + site origin; no name,
  e-mail, IP or token).
- **Session token**: itsdangerous, own salt, `AUTH_SESSION_TTL` (1 h), `aud` = site origin.
  `auth_api.verify_session()` verifies it. The site keeps it in sessionStorage only.
- **Config guard**: missing / unsafe settings disable only the login (`error=unavailable`,
  `/health/detail` -> `auth_linkedin: disabled: <names>`); newsletter and leads keep running.
- **Host**: start and callback must be the same host (the cookie). Both derive from `PUBLIC_BASE_URL`;
  prod `https://mauxy.engage.wapsol.de` (see "Public host" below).

| Variable | Purpose |
|---|---|
| `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET` | LinkedIn app of simplify-erp.de (k8s secret only) |
| `LINKEDIN_REDIRECT_URI` | default `PUBLIC_BASE_URL` + `/api/auth/linkedin/callback`; must equal the LinkedIn portal entry exactly |
| `AUTH_ALLOWED_ORIGINS` | sites the login returns to (default `LEAD_ALLOWED_ORIGINS`); https only (http only on 10.0.99.1) |
| `AUTH_TOKEN_SECRET` | >= 32 chars; signs state + session (default `CONFIRM_TOKEN_SECRET`, own salts) |
| `AUTH_SESSION_TTL`, `AUTH_RATE_LIMIT`, `AUTH_SESSION_RATE_LIMIT` | 3600 s, 20/minute (start + callback), 30/minute (session) |
| `LINKEDIN_AUTH_URL`, `LINKEDIN_TOKEN_URL`, `LINKEDIN_USERINFO_URL` | LinkedIn defaults; override only for a local mock on 10.0.99.1 |

LinkedIn developer portal (app of simplify-erp.de, Auth tab): product "Sign In with LinkedIn using
OpenID Connect"; Authorized redirect URL exactly `https://mauxy.engage.wapsol.de/api/auth/linkedin/callback`.

**Public host** (owner decision 2026-11-09): canonical host `https://mauxy.engage.wapsol.de`, namespace
`mauxy` (repo voltAIc-apps/mauxy, formerly mautic-unsubscribe). One value drives everything:
`PUBLIC_BASE_URL` = `https://$DEPLOY_DOMAIN` = the site's `VITE_MAUXY_URL`. Derived from it: the DOI
confirm links (`/api/confirm`, `/api/selfcheck/confirm`, `/api/lead/confirm`) and the LinkedIn redirect
URI (start and callback on the same host). mauxy itself puts no unsubscribe link in mails (newsletter
mails come from Odoo with Odoo's own link; the website form calls `/api/unsubscribe` on this host).
`unsubscribe.engage.wapsol.de` stays only as an alias for old mail links; that alias ingress is a
separate later step (not in `k8s/`).

Local: `tests/scripts/run_local.py` mounts a mocked LinkedIn at `/__mock_linkedin` (fake person);
tests `tests/test_auth.py` (T-AUTH-0xx, respx).

## Per site: brand profile + action routing (owner requirement 2026-11-09)

Every site (= `sites.site`; ludo, simplify-erp, re-cloud, later slyy.ai, re-cloud.io, poweron.software,
runludo.com) can have its own **brand profile** and its own **routing**. A site without them behaves exactly
as before (generic "wapsol GmbH" page, `SMTP_FROM`, env redirect URLs, fallback sinks) -- LUDO is such a
site (regression tests T-BR-060/061, golden pages `tests/cases/brand_golden.json`).

### Brand profile (`brand.py`, admin `PUT /api/admin/brands/{site}`)

| Field | Rule | Used in |
|---|---|---|
| `display_name`, `wordmark`, `legal_entity` | one line, no `<>` / controls, escaped on render | confirm + neutral page (brand line, legal line), logo alt |
| `color_primary`, `color_accent` | exactly `#RRGGBB` (also a DB CHECK) | page: button / focus colour inside the hashed inline stylesheet (no `unsafe-inline`); HTML mails: primary = stripe, links, numbers, accent = button (text colour by contrast) |
| `logo` `{mime, data}` | PNG / WebP only (magic bytes), <= `BRAND_LOGO_MAX_BYTES` (64 KiB), base64; no SVG (script vector), no remote URL | brand line as `data:` URI; CSP `img-src data:` only on pages that carry one; Selbst-Check result + DOI mail header via Content-ID (PNG only, 40 px high, on a white rounded badge that stays white in dark mode, so a dark logo stays readable) |
| `website_url` | https (http only on `10.0.99.1`), no user info / quotes | default redirect base, website name in mails ("auf re-cloud.io") |
| `imprint_url`, `privacy_url` | https, `{lang}` placeholder allowed | legal links on the pages |
| `redirects` `[{flow, locale, outcome, url}]` | flow newsletter / lead / selfcheck, outcome confirmed / error, https | redirect after the click (flow parameter `reason` / `art` / `bestaetigt` appended); also in CSP `form-action` |
| `default_locale` | de / en | invalid locale fallback |
| `mail_from_name`, `mail_from_address`, `mail_reply_to` | address domain in `MAIL_SENDER_DOMAINS` (checked on write AND send; else `SMTP_FROM`) | person-facing mails: newsletter / lead / Selbst-Check DOI, Selbst-Check result. Operator mails stay `SMTP_FROM`. |
| `mail_footer` `{de, en}` | <= 1000 chars, line breaks only | appended to the newsletter DOI; ends the lead DOI; replaces the vendored Selbst-Check signature (HTML: signature block, escaped) |
| `origins` | `scheme://host[:port]`, unique across sites | site of CTA leads / Selbst-Checks (no site key there); unmapped -> `DEFAULT_SITE` |

Redirect order: explicit `redirects` row > `website_url` + standard path > env (`PUBLIC_WEBSITE_BASE_URL`,
`LEAD_WEBSITE_URL`, `SELFCHECK_WEBSITE_URL`). The neutral page (invalid / used / expired link) is branded by
the site claim inside the token (unsigned read, known sites only): it depends on the link text, never on its
validity, so it stays uniform per brand (no oracle). Seed (patch 0006): simplify-erp with the simplify-erp.de
values (prod website, imprint, colours, the old mail signature as footer; sender = `SMTP_FROM`; privacy URL
empty). Each environment has its own DB: stag / dev set `website_url` via the admin API.

### Routing ("hooks", `routing.py`, admin `PUT /api/admin/routes/{site}/{action}`)

Per site and action an **ordered** list of targets `{sink, params, enabled}`; routes REPLACE the fallback
(`sites.subscriber_sink` / `SUBSCRIBER_SINK` / `LEAD_SINK`, `ODOO_LIST_*_ID`) for that action.

| Action | When | Sinks |
|---|---|---|
| `subscribe` | newsletter DOI click; ticked newsletter box of a lead | odoo, mautic, webhook |
| `unsubscribe` | `POST /api/unsubscribe` | odoo, mautic, webhook |
| `lead` | CTA lead confirmed | odoo (max 1), webhook |
| `selfcheck` | Selbst-Check confirmed (lead for mail / call, Radar list for radar) | odoo (max 1), mautic (Radar), webhook |

Params: odoo `{"lists": {"newsletter": id, "radar": id}, "team_id", "tag_ids", "utm_source", "utm_medium",
"utm_campaign"}` (subscribe / unsubscribe: lists only; missing = env); mautic `{"segment": alias}`; webhook
`{"url": "https://<WEBHOOK_ALLOWED_HOSTS host>/...", "secret_ref": "flywheel"}` (secret in env
`WEBHOOK_SECRET_FLYWHEEL`, never in SQLite). New action = one line in `routing.ACTIONS` + a `fan_out` call.

Delivery = **fan-out outbox** `route_delivery`: one row per (event, target), own state / attempts / backoff
(`LEAD_SYNC_*`), resumed after restart; a failing target neither blocks nor repeats the others. Idempotency
key = sha256(action | event | target identity): a repeated enqueue is a no-op, the webhook receiver gets the
same `Idempotency-Key` on every retry. The ONE odoo target of `lead` / `selfcheck` rides in `lead_sync`
(crm.lead duplicate guard, operator mail), its params in `lead_sync.target`. Permanent failure / retries
exhausted -> mail to `LEAD_NOTIFY_TO`, then `POST /api/admin/deliveries/{id}/retry`. Payload (address)
cleared once delivered; rows deleted after `LEAD_RETENTION_DAYS`.

**Do-not-contact gate** (security review 2026-11-09, fail closed; routed sites): a site may have no target
that can say "blocked" (e.g. webhook-only), so `routing.dnc_status()` checks (1) mauxy's own opt-out record
`site_optout` (patch 0007: written on EVERY unsubscribe, per site, SHA-256 of the address only, never purged),
(2) Odoo `mail.blacklist` + an opt-out on any list of the site's odoo targets / fallback lists, (3) Mautic DNC,
(4) always the site's fallback sink. Checked before the DOI mail, again at the click (blocked: token burnt,
nobody gets it, the same confirmed page as a success; check error: token released, `service_unavailable`) and
inside the outbox before every marketing delivery (`subscribe`, `lead`, `selfcheck` -> result `dnc_skip`;
check error -> retry / failure mail, never delivered unchecked). `unsubscribe` is never gated. Leads /
Selbst-Check: the crm.lead (a confirmed contact request) and the operator mail still happen; list subscriptions
and the lead / selfcheck webhooks are skipped. Every response stays uniform.

**Re-signup** (owner decision 2026-11-09: "Keep the block. Allow re-signup after a new confirmation click.",
patch 0008): a **self-service** opt-out (`site_optout` source `self` = the person's own unsubscribe via mauxy,
plus the Odoo list opt-outs that unsubscribe wrote) does NOT suppress a new DOI mail, but blocks every marketing
delivery until the person clicks a NEW confirm link issued as re-signup after the opt-out. That click lifts the
row (audit `site_optout_lift`: reason `doi_reconfirm`, timestamps, hashed address) and re-subscribes via the
targets (Odoo: `opt_out` back to False with the bot's existing write on `mailing.subscription.opt_out` -- no new
rights). Links issued before the opt-out never lift it. **Hard blocks** still suppress the DOI mail and need a
manual lift: admin block (`POST /api/admin/optouts/{site}/block`), Odoo `mail.blacklist`, Mautic DNC (mauxy never
removes a DNC), and an Odoo list opt-out mauxy did not write (Odoo's own unsubscribe link, staff, opt-outs from
before 0009). Provenance (patch 0009, `odoo_optout_mark`): every Odoo opt-out mauxy writes is recorded per site,
hashed address and list with the subscription id, mauxy's write time and the `write_date` read back from Odoo; an
Odoo opt-out is self-service only if it matches that mark AND its current `write_date` is not newer (re-saved /
re-set later = hard). The click passes its lift time (`_reconfirmed_at`) to its outbox rows: retries ignore only
mauxy-marked opt-outs written before it; a later Odoo opt-out or a new own opt-out blocks again. An admin lift
removes only mauxy's row; the Odoo opt-out then stays hard until removed in Odoo. Abuse guard: re-signup DOI mails count toward `MAX_PENDING_PER_EMAIL` plus at most 1 per site and address
per `OPTOUT_RESIGNUP_DAYS` (30), atomic. A lead's ticked newsletter box is not a re-signup (lists stay skipped).
Manual lift: `POST /api/admin/optouts/{site}/lift` (audited, reason `admin`).
Sites without routes keep their sink's semantics (Odoo blacklist, Mautic DNC) -- unchanged.

**Unsubscribe reaches every target that may hold the address for that site** (compliance): explicit
unsubscribe targets + all subscribe targets + list-holding odoo / mautic targets of lead / selfcheck + every
webhook of the site + the site's fallback sink (subscribers from before the routes). Odoo opts out of the
union of all those list ids. Routed sites answer `200 ok` at once (no 503: the opt-out is durable in the
outbox); a site without any route keeps the synchronous fallback (503 when the sink is down).

Website contract (simplify-erp.de): unchanged -- same site key, endpoints, bodies, confirm / error pages.
Optional for new sites: map their origin(s) in the profile so leads / Selbst-Checks get their brand + routes.

### Webhook receivers (what the flywheel -- or any system -- must provide; not implemented here)

1. An HTTPS endpoint with a publicly trusted certificate on a host the owner adds to `WEBHOOK_ALLOWED_HOSTS`
   (public address; mauxy refuses private / loopback / link-local / metadata / CGNAT addresses and redirects).
2. A shared secret (>= 32 chars, `openssl rand -hex 32`) in mauxy's env as `WEBHOOK_SECRET_<REF>` and in the
   receiver's own secret store.
3. Verify every request: `X-Mauxy-Signature: v1=<hex>` = HMAC-SHA256(secret, `<X-Mauxy-Timestamp>.<raw body>`),
   constant-time compare; refuse timestamps older than 5 min; de-duplicate by `id` (= `Idempotency-Key`,
   same on every retry). Reference: `webhooks.verify()`.
4. Payload `{"id", "event", "site", "occurred_at", "data"}`; `data`: unsubscribe `{email}`; subscribe
   `{email, locale, source, page_url, segment, lists}`; lead `{ref, kind, email, lang, name, company, phone,
   newsletter, page_url}`; selfcheck `{ref, email, lang, picks, company, source, page_url}`. The flywheel:
   `unsubscribe` -> do-not-contact list of that site.
5. Answer `2xx` fast (body ignored). `408` / `425` / `429` / `5xx` / timeout -> retried with backoff; other
   `4xx` and `3xx` -> failed (operator mail), never followed.

### MITM / SSRF risk (brand + routing)

| Path | Threat | Control | Residual risk |
|---|---|---|---|
| mauxy -> webhook receiver | MITM reads opt-outs / leads, forges answers | https only, certificate + host name verified, TLS failure = permanent (no retry into a downgrade), HMAC over body + timestamp (receiver detects forged / replayed requests) | low; a rogue CA-trusted cert could read the payload -> payloads minimal, rotate `WEBHOOK_SECRET_*` on suspicion |
| admin config -> webhook URL | SSRF into the cluster / cloud metadata | exact host allow-list (env, not admin-settable), mauxy resolves DNS, EVERY address must be public, connection pinned to the checked address (no DNS rebinding), no redirects, no env proxies, 10 s timeout, response body never read | low; an allow-listed host that is compromised receives the events it is configured for |
| brand values -> pages / mails | XSS, CSS / header injection, tracking pixels | strict validation (hex colours, https URLs, no `<>`), html-escape on render, hashed stylesheet, raster logo inline only, CR/LF stripped from headers | low |
| sender per site | spoofing other domains | `MAIL_SENDER_DOMAINS` allow-list on write + send, mailcow sender ACL, SPF / DKIM / DMARC per domain | low |

### Owner checklist per brand

1. `PUT /api/admin/brands/<site>`: display name, legal entity, colours, wordmark, logo (PNG / WebP <= 64 KiB; PNG for the mail header),
   website, imprint + privacy URL, default locale, `origins` (for leads / Selbst-Check), optional explicit
   `redirects`; sender name / address / reply-to + footer per locale.
2. Sender domain: add to `MAIL_SENDER_DOMAINS`; mailcow sender ACL for `SMTP_USER`; SPF / DKIM / DMARC.
3. erp.wapsol: the site's mailing lists (+ record rule of the bot group for the new list ids), CRM team,
   tags, UTM source / campaign records (the bot cannot create them).
4. `PUT /api/admin/routes/<site>/<action>` for subscribe / unsubscribe / lead / selfcheck.
5. Webhooks: receiver host into `WEBHOOK_ALLOWED_HOSTS`, `WEBHOOK_SECRET_<REF>` into `.env` + secret
   (`deploy.py --secret` syncs every `WEBHOOK_SECRET_*`), same secret at the receiver.
6. Check: `GET /api/admin/brands/<site>/preview?flow=newsletter&lang=de`, `/health/detail` (`brands`,
   `routes`, `webhooks`, `deliveries_failed`), `GET /api/admin/deliveries?state=failed`.

## Roadmap

Planned features (see [issue #8](https://github.com/voltAIc-apps/mauxy/issues/8)):

- Per-site unsubscribe (segment removal instead of global DNC)
- Single-use challenge tokens (today: short expiry + rate-limit + honeypot; topic-bound since the merge)

Done: `POST /api/subscribe` (segment add) · per-site key registry · centralized
bot-defence quiz (`GET /api/challenge`, per-site topics) · SQLite-backed runtime config
(sites + quiz + Mautic version) with admin CRUD (`/api/admin/*`) — no redeploy to onboard
a site or edit a quiz · per-site policy (quiz on subscribe, subscriber sink, DOI owner) · mauxy-owned
double opt-in for `doi_owner=mauxy` sites (Mautic campaign only for `doi_owner=sink`) · per-site brand
profile + action routing with per-site Odoo lists, signed webhooks and a fan-out outbox (db-patches/0006).

---

## License

MIT -- see [LICENSE](LICENSE).


## Unsubscribe bridge site -> mauxy -> Mautic (`unsubscribe_api.py`, 20.12.2026)

Ashant: "This component must just be a small bridge between the Internet and our Mautic system. Every
website will send over its own form an API call to mauxy to forward the unsubscription request to
Mautic. mauxy acts as a proxy to Mautic. Upon successful unsubscription on Mautic, mauxy relays the
result to the site/web app." mauxy shows no page here; each site owns its form, its texts and its pages.

**Cycle:** person -> site form (or the site's mail link / RFC 8058 one-click URL) -> site backend ->
signed `POST /v1/unsubscribe` -> mauxy -> Mautic DNC (email channel, reason 1) -> JSON result -> site
shows its own confirmation.

**Request** (server-to-server only; a request with an `Origin` header or a CORS preflight gets 403):

```
POST https://mauxy.engage.wapsol.de/v1/unsubscribe
Content-Type: application/json
X-Mauxy-Timestamp: 1766224800
X-Mauxy-Signature: v1=<hex HMAC-SHA256(S2S_SECRET_<SITE>, "<timestamp>.<raw body bytes>")>

{"site_id": "simplify-erp", "email": "name@firma.de", "channel": "form", "reason": "optional, <= 200"}
{"site_id": "simplify-erp", "token": "5.eswr5ugfcdWbrmQxMdP6rQ", "channel": "one_click"}
```

Exactly one of `email` / `token`. `channel`: form | link | one_click | reply | other.

**Answers:** `200 {"status":"unsubscribed","contact_id":123,"already":false}` (repeat: `already:true`,
nothing written) · `200 {"status":"not_found"}` · `400 {"status":"error","error":"invalid_token"|"invalid_request"}` ·
`401 unauthorized` (unknown site, weak / missing secret, missing / bad / foreign signature, timestamp
outside +-300 s, replayed signature: one answer for all) · `429 rate_limited` (per site) ·
`503 mautic_unreachable` (retry later; idempotent).

**Signing in the site backend** (Python; the same in Node with `crypto.createHmac`):

```python
import hashlib, hmac, json, time, urllib.request
body = json.dumps({"site_id": "simplify-erp", "email": email, "channel": "form"}).encode()
ts = str(int(time.time()))
sig = "v1=" + hmac.new(SECRET.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
req = urllib.request.Request("https://mauxy.engage.wapsol.de/v1/unsubscribe", data=body, method="POST",
                             headers={"Content-Type": "application/json", "X-Mauxy-Timestamp": ts,
                                      "X-Mauxy-Signature": sig})
```

Sign the exact bytes you send. The secret lives only in the site's server environment, never in a
browser bundle. Logs and `action_log` hold the address only as SHA-256.

**Mail links and RFC 8058 one-click** point to the **sending brand's site**, never to mauxy:
`List-Unsubscribe: <https://simplify-erp.de/de/unsubscribe?t={contactfield=mauxy_optout_token}>` and
`List-Unsubscribe-Post: List-Unsubscribe=One-Click`. The site answers the one-click POST server-side by
forwarding `{"token": t, "channel": "one_click"}` to mauxy and returns 200; a GET shows the site's own
page with a button. The token (`<contact id>.<128-bit HMAC of id + address>`, no address in the URL) is
written into the Mautic field by `POST /api/admin/mautic-optout/tokens?dry_run=false` (run before every
send). `POST /api/admin/mautic-optout/backfill?since=` gives Mautic a DNC for website-form opt-outs that
reached Odoo only.

**Kubernetes** (rec1, ns `mauxy`, existing `scripts/deploy.py` flow): Secret `mauxy-credentials` gets
`MAUTIC_CLIENT_ID`, `MAUTIC_CLIENT_SECRET`, `MAUTIC_OPTOUT_SECRET`, `S2S_SITES` and one `S2S_SECRET_<SITE>`
per site (names in `k8s/secret.yaml.example`; values never in git). The Deployment wires them explicitly
(`optional: true`), keeps `MAUTIC_OPTOUT_ODOO=off`, probes `/healthz` (liveness + readiness), limits
100m / 128Mi. The ingress exposes only `/api/` and `/v1/`; `/healthz`, `/health*`, `/ready`, `/openapi.json`
stay in-cluster.

**Rollout:** `--build` (new tag) -> `--secret` -> `--apply`; the initContainer applies patch 0014
(`s2s_nonce`, new table only). Check: `kubectl -n mauxy rollout status deploy/mauxy`, in-cluster
`/healthz`, a signed test call with a seed address. **Rollback:** `kubectl -n mauxy set image deploy/mauxy
mauxy=crepo.re-cloud.io/re-cloud/mauxy:<previous tag>` (live 20.12.2026: `28e41ad`; older fallback
`c3a382c`) and re-apply the previous `k8s/ingress.yaml` (path `/`). Patch 0014 only adds a table, the
older image starts with it.
