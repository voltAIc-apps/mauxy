"""
Abmeldung aus Mautic-Mailings über mauxy (Ashant 20.12.2026: "Mauxy should handle Unsubscribes").

Every Mautic mail carries a link and the RFC 8058 headers that point here:

  List-Unsubscribe:      <https://<mauxy>/unsubscribe?t={contactfield=mauxy_optout_token}>, <mailto:...>
  List-Unsubscribe-Post: List-Unsubscribe=One-Click
  footer link:           <a href="https://<mauxy>/unsubscribe?t={contactfield=mauxy_optout_token}"
                            data-mautic-disable-tracking="true">...</a>

Token: "<mautic contact id>.<22 chars base64url>" = the contact id plus the first 128 bits of
HMAC-SHA256(MAUTIC_OPTOUT_SECRET, "mauxy-mautic-optout|v1|<id>|<email lower-case>"). No address in
the URL, not guessable, bound to the address (a changed address invalidates the old token). Mautic
cannot compute an HMAC, so mauxy writes the token into the contact field MAUTIC_OPTOUT_FIELD
(admin endpoint below, run before every send) and the mail uses {contactfield=...}.

  GET  /unsubscribe?t=     read-only (mail scanners prefetch links): a bilingual page with ONE
                           button (form POST to the same URL). Nothing is checked against Mautic,
                           nothing is written. Malformed token -> the invalid page.
  POST /unsubscribe?t=     RFC 8058 one-click (body List-Unsubscribe=One-Click) or the button.
                           No login, no cookie, no Origin check (the token is the capability).
                           Verify the token against the contact's address in Mautic, then
                             1. Mautic: DNC (email, reason 1 = unsubscribed) unless any e-mail DNC exists
                             2. mauxy: site_optout row for site MAUTIC_OPTOUT_SITE (hashed address)
                             3. Odoo (MAUTIC_OPTOUT_ODOO=blacklist, default off): mail.blacklist
                                entry for the address, ONLY if a res.partner or crm.lead with it
                                exists (= is_blacklisted on partner + lead); nothing else written
                           Idempotent per token (row in mautic_optout); a repeat answers from the
                           row without calls. Mautic / Odoo unreachable: the row stays queued and
                           is retried with backoff (also after a restart); the person still gets
                           200 "received". Bad / foreign token: 400.
  Responses: HTML for browsers (Accept text/html), plain text for mailbox providers. No tracking,
  no external resources, strict CSP, no-store, noindex (confirm_page helpers).

Admin (Bearer ADMIN_API_KEY):
  POST /api/admin/mautic-optout/tokens?dry_run=1   write the token into every Mautic contact whose
                                                   field is missing / outdated (batch edit)
  POST /api/admin/mautic-optout/backfill?since=    Mautic DNC for every address that unsubscribed
                                                   through the website form since `since`
                                                   (action_log; those opt-outs reached Odoo only)
  GET  /api/admin/mautic-optout/mail-snippet       the header values + footer link for Mautic
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional

import aiosqlite
import httpx
from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

import confirm_page
import jobs
import lead_sync
import mautic_sink
import routing
import sinks

logger = logging.getLogger("mauxy.mautic_optout")

SECRET = os.environ.get("MAUTIC_OPTOUT_SECRET", "")
FIELD = os.environ.get("MAUTIC_OPTOUT_FIELD", "mauxy_optout_token")
SITE = os.environ.get("MAUTIC_OPTOUT_SITE", "mautic")
ODOO_MODE = os.environ.get("MAUTIC_OPTOUT_ODOO", "off").strip().lower()  # off | blacklist
MAILTO = os.environ.get("MAUTIC_OPTOUT_MAILTO", "")  # e.g. abmelden@simplify-erp.com ('' = no mailto)
RATE_LIMIT = os.environ.get("MAUTIC_OPTOUT_RATE_LIMIT", "120/minute")
PATH = "/unsubscribe"
TOKEN_RE = re.compile(r"^([1-9][0-9]{0,11})\.([A-Za-z0-9_-]{22})$")
MAX_BODY = 2048
DNC_COMMENT = "Abmeldung über mauxy (Mail-Link / List-Unsubscribe)"
BATCH = 200

LogAction = Callable[..., Awaitable[None]]


def enabled() -> bool:
    return bool(SECRET) and bool(mautic_sink.MAUTIC_BASE_URL)


# ------------------------------------------------------------------------------------ token


def _mac(contact_id: int, email: str) -> str:
    msg = f"mauxy-mautic-optout|v1|{int(contact_id)}|{email.strip().lower()}".encode()
    digest = hmac.new(SECRET.encode(), msg, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def make_token(contact_id: int, email: str) -> str:
    return f"{int(contact_id)}.{_mac(contact_id, email)}"


def parse(token: Optional[str]) -> Optional[tuple[int, str]]:
    m = TOKEN_RE.match(token or "")
    return (int(m.group(1)), m.group(2)) if m else None


def token_matches(token: str, email: str) -> bool:
    p = parse(token)
    return bool(p and email and hmac.compare_digest(p[1], _mac(p[0], email)))


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------------------------------ Mautic


def _contact_email(contact: dict) -> str:
    fields = contact.get("fields") or {}
    email = (fields.get("all") or {}).get("email")
    if not email:
        email = ((fields.get("core") or {}).get("email") or {}).get("value")
    return (email or "").strip().lower()


async def _get_contact(client: httpx.AsyncClient, contact_id: int) -> Optional[dict]:
    """The contact or None (404). Raises SinkTransient (network / 5xx / auth)."""
    try:
        resp = await client.get(f"{mautic_sink.MAUTIC_BASE_URL}/api/contacts/{contact_id}", auth=mautic_sink._auth())
    except httpx.RequestError as exc:
        raise sinks.SinkTransient(f"mautic contact: {exc.__class__.__name__}") from None
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise sinks.SinkTransient(f"mautic contact_status={resp.status_code}")
    return resp.json().get("contact") or None


async def _mautic_dnc(client: httpx.AsyncClient, contact: dict) -> str:
    if mautic_sink.contact_is_dnc(contact):
        return "already_dnc"
    try:
        resp = await client.post(
            f"{mautic_sink.MAUTIC_BASE_URL}/api/contacts/{contact['id']}/dnc/email/add",
            json={"reason": 1, "comments": DNC_COMMENT}, auth=mautic_sink._auth())
    except httpx.RequestError as exc:
        raise sinks.SinkTransient(f"mautic dnc: {exc.__class__.__name__}") from None
    if resp.status_code not in (200, 201):
        raise sinks.SinkTransient(f"mautic dnc_status={resp.status_code}")
    return "dnc_added"


# ------------------------------------------------------------------------------------ Odoo


async def _odoo_optout(email: str) -> str:
    """Blacklist the address of an EXISTING partner / lead (module doc). 'off' when disabled."""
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


# ------------------------------------------------------------------------------------ processing


async def _row(db: aiosqlite.Connection, token_hash: str) -> Optional[dict]:
    async with db.execute("SELECT * FROM mautic_optout WHERE token_hash = ?", (token_hash,)) as cur:
        r = await cur.fetchone()
    return dict(r) if r else None


async def _enqueue(db: aiosqlite.Connection, token: str, contact_id: int) -> dict:
    th = _hash(token)
    await db.execute("INSERT OR IGNORE INTO mautic_optout (token_hash, token, contact_id, created_at) VALUES (?, ?, ?, ?)",
                     (th, token, contact_id, _now()))
    await db.commit()
    return await _row(db, th)


async def process(db: aiosqlite.Connection, token_hash: str, log_action: Optional[LogAction] = None,
                  request: Optional[Request] = None) -> str:
    """One attempt for a queued row. Returns the row state (done | invalid | queued | failed)."""
    row = await _row(db, token_hash)
    if row is None or row["state"] != "queued":
        return row["state"] if row else "invalid"
    token = row["token"] or ""
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            contact = await _get_contact(client, row["contact_id"])
            email = _contact_email(contact) if contact else ""
            if not token_matches(token, email):
                await db.execute("UPDATE mautic_optout SET state = 'invalid', token = NULL, done_at = ? WHERE token_hash = ?",
                                 (_now(), token_hash))
                await db.commit()
                logger.info("MAUTIC_OPTOUT_INVALID contact=%s", row["contact_id"])
                return "invalid"
            mres = row["mautic_result"] or await _mautic_dnc(client, contact)
        await db.execute("UPDATE mautic_optout SET mautic_result = ? WHERE token_hash = ?", (mres, token_hash))
        await db.commit()
        await routing.record_optout(db, SITE, email)
        ores = row["odoo_result"] or await _odoo_optout(email)
    except (sinks.SinkTransient, sinks.SinkPermanent) as exc:
        attempts = row["attempts"] + 1
        final = isinstance(exc, sinks.SinkPermanent) or attempts >= lead_sync.MAX_ATTEMPTS
        nxt = None if final else (datetime.now(timezone.utc) + timedelta(seconds=lead_sync.backoff(attempts))).isoformat()
        await db.execute("UPDATE mautic_optout SET attempts = ?, last_error = ?, next_attempt_at = ?, state = ? "
                         "WHERE token_hash = ?", (attempts, str(exc)[:200], nxt, "failed" if final else "queued", token_hash))
        await db.commit()
        logger.error("MAUTIC_OPTOUT_RETRY contact=%s attempts=%d final=%s error=%s",
                     row["contact_id"], attempts, final, str(exc)[:200])
        if not final:
            jobs.spawn(_retry_later(db, token_hash, lead_sync.backoff(attempts)), name=f"mautic_optout:{row['contact_id']}")
        return "failed" if final else "queued"
    await db.execute("UPDATE mautic_optout SET state = 'done', token = NULL, odoo_result = ?, done_at = ?, last_error = NULL "
                     "WHERE token_hash = ?", (ores, _now(), token_hash))
    await db.commit()
    logger.info("MAUTIC_OPTOUT_DONE contact=%s mautic=%s odoo=%s", row["contact_id"], mres, ores)
    if log_action and request is not None:
        await log_action(request, email, f"mautic:{mres} odoo:{ores}", contact_id=str(row["contact_id"]),
                         action="unsubscribe", site=SITE)
    return "done"


async def _retry_later(db: aiosqlite.Connection, token_hash: str, delay: float) -> None:
    import asyncio
    if delay > 0:
        await asyncio.sleep(delay)
    await process(db, token_hash)


async def resume(db: aiosqlite.Connection) -> int:
    """Queued rows of before a restart (lifespan)."""
    async with db.execute("SELECT token_hash FROM mautic_optout WHERE state = 'queued'") as cur:
        rows = [r[0] for r in await cur.fetchall()]
    for th in rows:
        jobs.spawn(process(db, th), name="mautic_optout:resume")
    return len(rows)


async def purge(db: aiosqlite.Connection) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=lead_sync.RETENTION_DAYS)).isoformat(timespec="seconds")
    await db.execute("DELETE FROM mautic_optout WHERE state != 'queued' AND done_at IS NOT NULL AND done_at < ?", (cutoff,))
    await db.commit()


# ------------------------------------------------------------------------------------ pages
# Page copy: draft (Cody), to be confirmed by Walter. Formal "Sie".

TITLE = "Abmelden / Unsubscribe"
PAGES = {
    "ask": (
        "Von E-Mails abmelden",
        "Mit einem Klick auf „Abmelden“ erhalten Sie von uns keine Werbe-E-Mails mehr an diese Adresse.",
        "Unsubscribe from e-mails",
        "Click “Unsubscribe” and we will stop sending marketing e-mails to this address.",
    ),
    "done": (
        "Sie sind abgemeldet",
        "Wir senden Ihnen keine Werbe-E-Mails mehr an diese Adresse. Sie müssen nichts weiter tun.",
        "You are unsubscribed",
        "We will not send marketing e-mails to this address again. There is nothing else you need to do.",
    ),
    "queued": (
        "Abmeldung eingegangen",
        "Ihre Abmeldung ist bei uns eingegangen und wird in den nächsten Minuten wirksam. Sie müssen nichts weiter tun.",
        "Unsubscribe received",
        "We have received your request; it takes effect within the next few minutes. There is nothing else you need to do.",
    ),
    "invalid": (
        "Link ungültig",
        "Dieser Abmeldelink ist ungültig. Es wurde nichts geändert. Schreiben Sie uns bitte eine kurze Antwort auf die E-Mail, "
        "dann tragen wir Sie von Hand aus.",
        "Link invalid",
        "This unsubscribe link is invalid. Nothing was changed. Please reply to the e-mail and we will remove you by hand.",
    ),
}


STYLE = confirm_page.STYLE + "h2{font-size:1.1rem;margin:1.75rem 0 .75rem}"


def _html(kind: str, action: str = "", status: int = 200) -> HTMLResponse:
    h_de, t_de, h_en, t_en = PAGES[kind]
    form = ""
    if kind == "ask":
        form = (f'<form id="mx-form" method="post" action="{html.escape(action)}">'
                '<input id="mx-oneclick" type="hidden" name="List-Unsubscribe" value="One-Click">'
                '<button id="mx-confirm" type="submit">Abmelden / Unsubscribe</button></form>')
    inner = (f'<h1 id="mx-heading">{html.escape(h_de)}</h1><p id="mx-text">{html.escape(t_de)}</p>{form}'
             f'<h2 id="mx-heading-en" lang="en">{html.escape(h_en)}</h2>'
             f'<p id="mx-text-en" lang="en">{html.escape(t_en)}</p>')
    return HTMLResponse(confirm_page._page("de", TITLE, inner, style=STYLE), status_code=status,
                        headers=confirm_page._headers("'self'" if kind == "ask" else "'none'", STYLE))


_PLAIN = {"done": "unsubscribed", "queued": "received", "invalid": "invalid token", "failed": "received"}


def _answer(request: Request, state: str) -> HTMLResponse | PlainTextResponse:
    status = 400 if state == "invalid" else 200
    if "text/html" in request.headers.get("accept", ""):
        return _html({"failed": "queued"}.get(state, state), status=status)
    return PlainTextResponse(_PLAIN[state], status_code=status, headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------------------------ router


def build_router(*, limiter, admin_ok: Callable[[Request], bool], log_action: LogAction) -> APIRouter:
    router = APIRouter()

    @router.get(PATH)
    @limiter.limit(RATE_LIMIT)
    async def unsubscribe_page(request: Request, t: str = Query("", max_length=64)):
        if not enabled() or parse(t) is None:
            return _html("invalid")
        return _html("ask", action=f"{PATH}?t={t}")

    @router.post(PATH)
    @limiter.limit(RATE_LIMIT)
    async def unsubscribe_post(request: Request, t: str = Query("", max_length=64)):
        size = 0
        async for chunk in request.stream():  # body = "List-Unsubscribe=One-Click"; content not needed
            size += len(chunk)
            if size > MAX_BODY:
                return PlainTextResponse("too large", status_code=413)
        p = parse(t)
        if not enabled():
            return JSONResponse({"status": "service_unavailable"}, status_code=503)
        if p is None:
            return _answer(request, "invalid")
        db = request.app.state.db
        row = await _enqueue(db, t, p[0])
        if row["state"] == "queued" and not row["attempts"]:
            state = await process(db, row["token_hash"], log_action, request)
        else:
            state = row["state"]  # repeat: answer from the row, no calls (idempotent)
        return _answer(request, state)

    @router.get("/api/admin/mautic-optout/mail-snippet")
    async def mail_snippet(request: Request):
        if not admin_ok(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
        url = f"{base}{PATH}?t={{contactfield={FIELD}}}"
        lu = f"<{url}>" + (f", <mailto:{MAILTO}?subject=Abmeldung%20{{contactfield={FIELD}}}>" if MAILTO else "")
        return {"headers": {"List-Unsubscribe": lu, "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"},
                "footer_link": f'<a href="{url}" data-mautic-disable-tracking="true">PLATZHALTER</a>',
                "text_part": f"PLATZHALTER: {url}"}

    @router.post("/api/admin/mautic-optout/tokens")
    async def sync_tokens(request: Request, dry_run: bool = Query(True), limit: int = Query(0, ge=0)):
        """Write the token into every contact whose field is missing / outdated (Mautic batch edit)."""
        if not admin_ok(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if not enabled():
            return JSONResponse({"error": "MAUTIC_OPTOUT_SECRET / MAUTIC_BASE_URL not set"}, status_code=503)
        seen = changed = written = no_email = 0
        start = 0
        pending: list[dict] = []
        auth = mautic_sink._auth()
        base = mautic_sink.MAUTIC_BASE_URL
        async with httpx.AsyncClient(timeout=60.0) as client:
            while True:
                resp = await client.get(f"{base}/api/contacts", auth=auth, params={
                    "start": start, "limit": BATCH, "orderBy": "id", "orderByDir": "asc"})
                if resp.status_code != 200:
                    return JSONResponse({"error": f"mautic contacts_status={resp.status_code}", "seen": seen,
                                         "written": written}, status_code=502)
                contacts = resp.json().get("contacts") or {}
                items = contacts.values() if isinstance(contacts, dict) else contacts
                if not items:
                    break
                for c in items:
                    seen += 1
                    allf = (c.get("fields") or {}).get("all") or {}
                    if seen == 1 and FIELD not in allf:
                        return JSONResponse({"error": f"contact field '{FIELD}' does not exist in Mautic"}, status_code=409)
                    email = _contact_email(c)
                    if not email:
                        no_email += 1
                        continue
                    tok = make_token(int(c["id"]), email)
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
                        return JSONResponse({"error": f"mautic batch_status={r.status_code}", "seen": seen,
                                             "changed": changed, "written": written}, status_code=502)
                    written += len(chunk)
        logger.info("MAUTIC_OPTOUT_TOKENS seen=%d changed=%d written=%d dry_run=%s", seen, changed, written, dry_run)
        return {"seen": seen, "changed": changed, "written": written, "no_email": no_email, "dry_run": dry_run}

    @router.post("/api/admin/mautic-optout/backfill")
    async def backfill(request: Request, since: str = Query(..., min_length=10, max_length=32), dry_run: bool = Query(True)):
        """Website-form opt-outs since `since` (they reached Odoo only) -> Mautic DNC as well."""
        if not admin_ok(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        db = request.app.state.db
        async with db.execute(
                "SELECT DISTINCT email FROM action_log WHERE action = 'unsubscribe' AND ts >= ? AND site != ? "
                "AND result IN ('ok', 'not_found', 'unsubscribe_queued')", (since, SITE)) as cur:
            emails = [r[0] for r in await cur.fetchall() if r[0]]
        out = {"addresses": len(emails), "dnc_added": 0, "already_or_absent": 0, "errors": 0, "dry_run": dry_run}
        if dry_run:
            return out
        sink = mautic_sink.MauticSubscriberSink()
        for email in emails:
            try:
                result, _ref = await sink.unsubscribe(email)
            except sinks.SinkTransient:
                out["errors"] += 1
                continue
            out["dnc_added" if result == "ok" else ("errors" if result == "error" else "already_or_absent")] += 1
        logger.info("MAUTIC_OPTOUT_BACKFILL %s", out)
        return out

    return router
