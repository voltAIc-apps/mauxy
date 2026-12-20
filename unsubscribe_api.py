"""
Unsubscribe bridge Internet -> Mautic (Ashant 20.12.2026): "This component must just be a small bridge
between the Internet and our Mautic system. Every website will send over its own form an API call to
mauxy to forward the unsubscription request to Mautic. [...] Upon successful unsubscription on Mautic,
mauxy relays the result to the site/web app. [...] mauxy should have an identifier for the website so
that it is not invoked by unauthorised parties."

JSON only, server-to-server only (no page, no CORS: a request with an Origin header is refused).

  POST /v1/unsubscribe
    headers  X-Mauxy-Timestamp: <unix seconds>
             X-Mauxy-Signature: v1=<hex HMAC-SHA256(S2S_SECRET_<SITE>, "<timestamp>.<raw body>")>
    body     {"site_id": "simplify-erp", "email": "..."}            (the site's own form)
          or {"site_id": "simplify-erp", "token": "<cid>.<mac>"}    (link / RFC 8058 one-click in a mail)
             optional "reason" (<= 200 chars), "channel" (form | link | one_click | reply | other)
    answer   200 {"status": "unsubscribed", "contact_id": 123, "already": false}
             200 {"status": "not_found"}                    no Mautic contact with that address
             400 {"status": "error", "error": "invalid_token" | "invalid_request"}
             401 {"status": "error", "error": "unauthorized"} unknown site, bad / missing / expired /
                                                             replayed signature (one answer for all)
             429 {"status": "error", "error": "rate_limited"} per-site limit S2S_RATE_PER_MINUTE
             503 {"status": "error", "error": "mautic_unreachable"} the site may retry (idempotent)

Site identity: S2S_SITES = comma-separated allowed site ids; per site a secret S2S_SECRET_<SITE_ID
upper-case, '-' -> '_'> (>= 32 chars) in the k8s Secret mauxy-credentials. Replay: timestamp within
S2S_MAX_SKEW_SECONDS (300) of mauxy's clock AND every signature accepted once (table s2s_nonce).
Signature first, then the body is parsed: an unsigned caller learns nothing.

Mautic (OAuth2 client credentials, mautic_sink._auth): token -> GET contact by id, the token's HMAC
must match the contact's address; email -> contact search by address. Then DNC on the e-mail
channel (reason 1, comment with site + channel) unless an e-mail DNC exists already ("already": true).
Idempotent: a repeat gives the same answer and writes nothing.
Odoo (MAUTIC_OPTOUT_ODOO=blacklist, default off until Ashant's CRM write list): mail.blacklist for
the address, only if a res.partner or crm.lead with it exists; field email only (odoo_client).
Logs and action_log: the address only as SHA-256 (routing.email_hash), never in clear.

Mail tokens (for links / List-Unsubscribe that point to the BRAND site, which forwards the token):
"<mautic contact id>.<22 chars>" = id + first 128 bits of HMAC-SHA256(MAUTIC_OPTOUT_SECRET,
"mauxy-mautic-optout|v1|<id>|<address lower-case>"). Mautic cannot compute an HMAC, so mauxy
writes it into the contact field MAUTIC_OPTOUT_FIELD (admin endpoint, run before every send).
Admin (Bearer ADMIN_API_KEY): POST /api/admin/mautic-optout/tokens?dry_run=, POST
/api/admin/mautic-optout/backfill?since=&dry_run= (website-form opt-outs that reached Odoo only).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional

import aiosqlite
import httpx
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

import mautic_sink
import routing
import sinks

logger = logging.getLogger("mauxy.unsubscribe_api")

PATH = "/v1/unsubscribe"
TOKEN_SECRET = os.environ.get("MAUTIC_OPTOUT_SECRET", "")
FIELD = os.environ.get("MAUTIC_OPTOUT_FIELD", "mauxy_optout_token")
ODOO_MODE = os.environ.get("MAUTIC_OPTOUT_ODOO", "off").strip().lower()  # off | blacklist
MAX_SKEW = int(os.environ.get("S2S_MAX_SKEW_SECONDS", "300"))
RATE_PER_MINUTE = int(os.environ.get("S2S_RATE_PER_MINUTE", "120"))
MAX_BODY = 4096
MIN_SECRET = 32
CHANNELS = ("form", "link", "one_click", "reply", "other")
TOKEN_RE = re.compile(r"^([1-9][0-9]{0,11})\.([A-Za-z0-9_-]{22})$")
SITE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}$")
BATCH = 200

LogAction = Callable[..., Awaitable[None]]


# ------------------------------------------------------------------------------------ sites


def secret_env(site: str) -> str:
    return "S2S_SECRET_" + site.upper().replace("-", "_")


def sites() -> dict[str, str]:
    """Allowed site id -> secret. Read per call (env only; a site without a strong secret is off)."""
    out = {}
    for s in (x.strip() for x in os.environ.get("S2S_SITES", "").split(",")):
        sec = os.environ.get(secret_env(s), "") if s and SITE_RE.match(s) else ""
        if len(sec) >= MIN_SECRET:
            out[s] = sec
    return out


def sign(secret: str, timestamp: str, body: bytes) -> str:
    """Signature a site sends (README "Unsubscribe bridge")."""
    mac = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"v1={mac}"


_hits: dict[str, deque] = defaultdict(deque)


def _rate_ok(site: str) -> bool:
    now = time.monotonic()
    q = _hits[site]
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= RATE_PER_MINUTE:
        return False
    q.append(now)
    return True


async def _claim_nonce(db: aiosqlite.Connection, site: str, sig: str, now: int) -> bool:
    await db.execute("DELETE FROM s2s_nonce WHERE seen_at < ?", (now - 2 * MAX_SKEW - 60,))
    cur = await db.execute("INSERT OR IGNORE INTO s2s_nonce (sig_hash, site, seen_at) VALUES (?, ?, ?)",
                           (hashlib.sha256(f"{site}|{sig}".encode()).hexdigest(), site, now))
    await db.commit()
    return cur.rowcount == 1


# ------------------------------------------------------------------------------------ token


def _mac(contact_id: int, email: str) -> str:
    msg = f"mauxy-mautic-optout|v1|{int(contact_id)}|{email.strip().lower()}".encode()
    digest = hmac.new(TOKEN_SECRET.encode(), msg, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def make_token(contact_id: int, email: str) -> str:
    return f"{int(contact_id)}.{_mac(contact_id, email)}"


def parse(token: Optional[str]) -> Optional[tuple[int, str]]:
    m = TOKEN_RE.match(token or "")
    return (int(m.group(1)), m.group(2)) if m else None


def token_matches(token: str, email: str) -> bool:
    p = parse(token)
    return bool(TOKEN_SECRET and p and email and hmac.compare_digest(p[1], _mac(p[0], email)))


# ------------------------------------------------------------------------------------ Mautic / Odoo


def _contact_email(contact: dict) -> str:
    fields = contact.get("fields") or {}
    email = (fields.get("all") or {}).get("email")
    if not email:
        email = ((fields.get("core") or {}).get("email") or {}).get("value")
    return (email or "").strip().lower()


async def _contact_by_id(client: httpx.AsyncClient, cid: int) -> Optional[dict]:
    try:
        resp = await client.get(f"{mautic_sink.MAUTIC_BASE_URL}/api/contacts/{cid}", auth=mautic_sink._auth())
    except httpx.RequestError as exc:
        raise sinks.SinkTransient(f"mautic contact: {exc.__class__.__name__}") from None
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise sinks.SinkTransient(f"mautic contact_status={resp.status_code}")
    return resp.json().get("contact") or None


async def _dnc(client: httpx.AsyncClient, contact: dict, site: str, channel: str) -> bool:
    """True = DNC added now, False = an e-mail DNC existed already."""
    if mautic_sink.contact_is_dnc(contact):
        return False
    try:
        resp = await client.post(
            f"{mautic_sink.MAUTIC_BASE_URL}/api/contacts/{contact['id']}/dnc/email/add",
            json={"reason": 1, "comments": f"Abmeldung über {site} ({channel}) via mauxy"}, auth=mautic_sink._auth())
    except httpx.RequestError as exc:
        raise sinks.SinkTransient(f"mautic dnc: {exc.__class__.__name__}") from None
    if resp.status_code not in (200, 201):
        raise sinks.SinkTransient(f"mautic dnc_status={resp.status_code}")
    return True


async def _odoo_optout(email: str) -> str:
    if ODOO_MODE != "blacklist":
        return "off"
    odoo = sinks.odoo()
    async with sinks._wrap():
        if await odoo.search_read("mail.blacklist", [["email", "=", email]], ["id"], limit=1):
            return "already"
        known = (await odoo.search_read("res.partner", [["email_normalized", "=", email]], ["id"], limit=1)
                 or await odoo.search_read("crm.lead", [["email_normalized", "=", email]], ["id"], limit=1,
                                           include_archived=True))
        if not known:
            return "no_record"
        await odoo.execute("mail.blacklist", "create", [{"email": email}])
    return "blacklisted"


# ------------------------------------------------------------------------------------ router


def _err(status: int, error: str) -> JSONResponse:
    return JSONResponse({"status": "error", "error": error}, status_code=status, headers={"Cache-Control": "no-store"})


def build_router(*, admin_ok: Callable[[Request], bool], log_action: LogAction) -> APIRouter:
    router = APIRouter()

    @router.post(PATH)
    async def unsubscribe(request: Request):
        if request.headers.get("origin") is not None:  # server-to-server only, never a browser
            return _err(403, "forbidden")
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BODY:
                return _err(413, "too_large")
        ts = request.headers.get("x-mauxy-timestamp", "")
        sig = request.headers.get("x-mauxy-signature", "")
        try:
            body = json.loads(raw)
            site = body.get("site_id") if isinstance(body, dict) else None
        except (ValueError, UnicodeDecodeError):
            body, site = None, None
        secret = sites().get(site) if isinstance(site, str) else None
        now = int(time.time())
        if (secret is None or not ts.isdigit() or abs(now - int(ts)) > MAX_SKEW
                or not hmac.compare_digest(sig.encode(), sign(secret, ts, raw).encode())):
            logger.warning("S2S_UNAUTHORIZED site=%s", site if isinstance(site, str) and SITE_RE.match(site) else "?")
            return _err(401, "unauthorized")
        db = request.app.state.db
        if not await _claim_nonce(db, site, sig, now):
            logger.warning("S2S_REPLAY site=%s", site)
            return _err(401, "unauthorized")
        if not _rate_ok(site):
            return _err(429, "rate_limited")
        channel = body.get("channel") or "form"
        reason = body.get("reason") or ""
        email, token = body.get("email"), body.get("token")
        if (channel not in CHANNELS or not isinstance(reason, str) or len(reason) > 200
                or (email is None) == (token is None)
                or (email is not None and (not isinstance(email, str) or not EMAIL_RE.match(email.strip())))
                or (token is not None and not isinstance(token, str))):
            return _err(400, "invalid_request")
        if token is not None and parse(token) is None:
            return _err(400, "invalid_token")
        log = dict(action="unsubscribe", site=site)
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                if token is not None:
                    contact = await _contact_by_id(client, parse(token)[0])
                    addr = _contact_email(contact) if contact else ""
                    if not token_matches(token, addr):
                        logger.info("S2S_INVALID_TOKEN site=%s", site)
                        return _err(400, "invalid_token")
                else:
                    addr = email.strip().lower()
                    contact = await mautic_sink.MauticSubscriberSink()._contact(client, addr)
                    if contact is None:
                        await log_action(request, routing.email_hash(addr), "not_found", **log)
                        return JSONResponse({"status": "not_found"})
                added = await _dnc(client, contact, site, channel)
            odoo = await _odoo_optout(addr)
        except (sinks.SinkTransient, sinks.SinkPermanent) as exc:
            logger.error("S2S_UNSUBSCRIBE_FAILED site=%s error=%s", site, str(exc)[:200])
            return _err(503, "mautic_unreachable")
        cid = int(contact["id"])
        logger.info("S2S_UNSUBSCRIBED site=%s channel=%s contact=%s added=%s odoo=%s", site, channel, cid, added, odoo)
        await log_action(request, routing.email_hash(addr), f"unsubscribed{'' if added else '_already'} odoo:{odoo}",
                         contact_id=str(cid), error_detail=f"channel={channel}", **log)
        return JSONResponse({"status": "unsubscribed", "contact_id": cid, "already": not added},
                            headers={"Cache-Control": "no-store"})

    @router.post("/api/admin/mautic-optout/tokens")
    async def sync_tokens(request: Request, dry_run: bool = Query(True), limit: int = Query(0, ge=0)):
        """Write the mail token into every Mautic contact whose field is missing / outdated."""
        if not admin_ok(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if not TOKEN_SECRET or not mautic_sink.MAUTIC_BASE_URL:
            return JSONResponse({"error": "MAUTIC_OPTOUT_SECRET / MAUTIC_BASE_URL not set"}, status_code=503)
        seen = changed = written = no_email = start = 0
        pending: list[dict] = []
        auth, base = mautic_sink._auth(), mautic_sink.MAUTIC_BASE_URL
        async with httpx.AsyncClient(timeout=60.0) as client:
            while True:
                resp = await client.get(f"{base}/api/contacts", auth=auth, params={
                    "start": start, "limit": BATCH, "orderBy": "id", "orderByDir": "asc"})
                if resp.status_code != 200:
                    return JSONResponse({"error": f"mautic contacts_status={resp.status_code}"}, status_code=502)
                contacts = resp.json().get("contacts") or {}
                items = list(contacts.values() if isinstance(contacts, dict) else contacts)
                if not items:
                    break
                for c in items:
                    seen += 1
                    allf = (c.get("fields") or {}).get("all") or {}
                    if seen == 1 and FIELD not in allf:
                        return JSONResponse({"error": f"contact field '{FIELD}' does not exist in Mautic"}, status_code=409)
                    addr = _contact_email(c)
                    if not addr:
                        no_email += 1
                        continue
                    tok = make_token(int(c["id"]), addr)
                    if allf.get(FIELD) != tok:
                        changed += 1
                        pending.append({"id": int(c["id"]), FIELD: tok})
                start += len(items)
                if limit and seen >= limit:
                    break
            if not dry_run:
                for i in range(0, len(pending), BATCH):
                    chunk = pending[i:i + BATCH]
                    r = await client.patch(f"{base}/api/contacts/batch/edit", auth=auth, json=chunk)
                    if r.status_code not in (200, 201):
                        return JSONResponse({"error": f"mautic batch_status={r.status_code}", "written": written},
                                            status_code=502)
                    written += len(chunk)
        return {"seen": seen, "changed": changed, "written": written, "no_email": no_email, "dry_run": dry_run}

    @router.post("/api/admin/mautic-optout/backfill")
    async def backfill(request: Request, since: str = Query(..., min_length=10, max_length=32), dry_run: bool = Query(True)):
        """Website-form opt-outs since `since` (they reached Odoo only) -> Mautic DNC as well."""
        if not admin_ok(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        db = request.app.state.db
        async with db.execute(
                "SELECT DISTINCT email FROM action_log WHERE action = 'unsubscribe' AND ts >= ? "
                "AND result IN ('ok', 'not_found', 'unsubscribe_queued') AND email LIKE '%@%'", (since,)) as cur:
            emails = [r[0] for r in await cur.fetchall()]
        out = {"addresses": len(emails), "dnc_added": 0, "already_or_absent": 0, "errors": 0, "dry_run": dry_run}
        if dry_run:
            return out
        sink = mautic_sink.MauticSubscriberSink()
        for addr in emails:
            try:
                result, _ref = await sink.unsubscribe(addr)
            except sinks.SinkTransient:
                out["errors"] += 1
                continue
            out["dnc_added" if result == "ok" else ("errors" if result == "error" else "already_or_absent")] += 1
        return out

    return router
