"""
Mail delivery via Mautic (MAIL_MODE=mautic). Ashant 21.12.2026: "mails must be sent out ONLY via
Mautic (not directly mc1)". mauxy builds and checks every mail exactly as before (mailer.build: policy,
outbox, idempotency, retries); this module is only the last hop: instead of SMTP it
  1. upserts the recipient as a Mautic contact (POST /api/contacts/new, tag MAUTIC_MAIL_TAG; only the
     e-mail address is sent, existing contacts keep every field),
  2. sends a Mautic email to that contact (POST /api/emails/{id}/contact/{cid}/send) with tokens.

Which Mautic email (MAUTIC_MAIL_EMAILS, JSON {key: email id}, created in Mautic, type "template",
"send to DNC" on: these are requested, transactional mails):
  named    the mail carries X-Mauxy-Template: <key> + X-Mauxy-Tokens (JSON): the content lives in Mautic
           (e.g. "simplify-erp:doi_ebics_de" with {confirm_url}); tokens fill the variable parts.
  generic  every other mail: "text:<from address>" (subject {mauxy_subject}, plain text {mauxy_text}) or,
           when the mail has an HTML part, "html:<from address>" (+ {mauxy_html}). The From of a Mautic
           email is fixed, so there is one pair per sender address. No key for the sender -> refused.
  DOI mails (audience doi) never use an HTML email (Ashant 21.12.2026: plain text, fewer spam signals).

Links: token values are not turned into Mautic click-tracking links (verified 21.12.2026); every <a> in
an HTML part also gets data-mautic-disable-tracking. Inline images: the brand logo (cid) is replaced by
MAIL_LOGO_URLS[from address] (hosted PNG); any other inline image or attachment -> plain text only.

Privacy: contacts this module CREATED for a DOI mail (address not confirmed) are recorded in
mautic_mail_contact and deleted from Mautic after NEWSLETTER_PENDING_DAYS unless a confirmed or internal
mail went to them later (purge_unconfirmed, hourly from main.pending_purger). Pre-existing contacts are
never deleted.

Errors: network / 5xx / 429 -> MailTransient (mailer retries with backoff); 4xx or success=false ->
MailPermanent. Credentials come from mautic_sink (MAUTIC_BASE_URL, OAuth2 client credentials), never logged.
"""
from __future__ import annotations

import base64
import email
import email.policy
import email.utils
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

logger = logging.getLogger("mauxy.mautic_mail")

TEMPLATE_HEADER = "X-Mauxy-Template"
TOKENS_HEADER = "X-Mauxy-Tokens"


def _json_env(name: str) -> dict:
    try:
        v = json.loads(os.environ.get(name, "") or "{}")
        return v if isinstance(v, dict) else {}
    except ValueError:
        logger.error("MAUTIC_MAIL_CONFIG_INVALID var=%s", name)
        return {}


def emails() -> dict:
    return _json_env("MAUTIC_MAIL_EMAILS")


def logo_urls() -> dict:
    return _json_env("MAIL_LOGO_URLS")


def tag() -> str:
    return os.environ.get("MAUTIC_MAIL_TAG", "mauxy-transactional").strip() or "mauxy-transactional"


def has_template(key: str) -> bool:
    return key in emails()


def template_headers(key: str, tokens: dict[str, str]) -> dict[str, str]:
    """Headers mailer.build adds to the MIME (never leave mauxy: Mautic gets tokens, not the MIME)."""
    raw = json.dumps(tokens, ensure_ascii=False, separators=(",", ":")).encode()
    return {TEMPLATE_HEADER: key, TOKENS_HEADER: base64.b64encode(raw).decode("ascii")}


_A_TAG = re.compile(r"<a\b(?![^>]*data-mautic-disable-tracking)", re.I)


def _parts(msg: email.message.EmailMessage) -> tuple[Optional[str], Optional[str], list]:
    text = html = None
    others = []
    for p in msg.walk():
        if p.is_multipart():
            continue
        ctype = p.get_content_type()
        if ctype == "text/plain" and text is None and not p.get_filename():
            text = p.get_content().replace("\r\n", "\n")
        elif ctype == "text/html" and html is None:
            html = p.get_content().replace("\r\n", "\n")
        else:
            others.append(p)
    return text, html, others


def plan(mime: bytes, audience: str) -> tuple[int, dict, str]:
    """(Mautic email id, tokens, recipient) for one built mail. Raises MailPermanent when no Mautic email fits."""
    from mailer import MailPermanent, BRAND_LOGO_CID
    msg = email.message_from_bytes(mime, policy=email.policy.default)
    rcpt = email.utils.parseaddr(str(msg["To"]))[1]
    sender = email.utils.parseaddr(str(msg["From"]))[1].lower()
    ids = emails()
    key = str(msg.get(TEMPLATE_HEADER) or "")
    if key and key in ids:
        try:
            tokens = json.loads(base64.b64decode(str(msg.get(TOKENS_HEADER) or "e30=")))
        except ValueError:
            raise MailPermanent("template tokens invalid") from None
        return int(ids[key]), {k: str(v) for k, v in tokens.items()}, rcpt
    text, html, others = _parts(msg)
    if html is not None and audience != "doi":
        logo = logo_urls().get(sender)
        inline = [p for p in others if p.get("Content-ID")]
        only_logo = all(p.get("Content-ID", "").strip("<>") == BRAND_LOGO_CID for p in inline) and len(inline) == len(others)
        if only_logo and (logo or not inline) and f"html:{sender}" in ids:
            if logo:
                html = html.replace(f"cid:{BRAND_LOGO_CID}", logo)
            html = _A_TAG.sub('<a data-mautic-disable-tracking=""', html)
            return int(ids[f"html:{sender}"]), {"mauxy_subject": str(msg["Subject"] or ""), "mauxy_text": text or "",
                                                "mauxy_html": html}, rcpt
        logger.warning("MAUTIC_MAIL_TEXT_ONLY reason=%s", "no_html_email" if only_logo else "attachments")
    if f"text:{sender}" not in ids:
        raise MailPermanent("no Mautic email for sender")
    return int(ids[f"text:{sender}"]), {"mauxy_subject": str(msg["Subject"] or ""), "mauxy_text": text or ""}, rcpt


def _client() -> httpx.AsyncClient:
    import mautic_sink
    return httpx.AsyncClient(base_url=mautic_sink.MAUTIC_BASE_URL.rstrip("/"), auth=mautic_sink._auth(),
                             timeout=30.0, headers={"User-Agent": "mauxy"})


def _raise_for(resp: httpx.Response, what: str) -> None:
    from mailer import MailPermanent, MailTransient
    if resp.status_code >= 500 or resp.status_code == 429:
        raise MailTransient(f"mautic {what} {resp.status_code}")
    if resp.status_code >= 400:
        raise MailPermanent(f"mautic {what} {resp.status_code}")


def _email_hash(addr: str) -> str:
    return hashlib.sha256(addr.lower().encode()).hexdigest()


async def deliver(mime: bytes, audience: str, db=None) -> None:
    """Upsert contact + Mautic send. Raises MailTransient / MailPermanent (mailer classifies retries)."""
    email_id, tokens, rcpt = plan(mime, audience)
    await send_prepared(email_id, tokens, rcpt, audience, db)


async def send_prepared(email_id: int, tokens: dict, rcpt: str, audience: str, db=None,
                        asset_ids: tuple = (), tags: Optional[list] = None) -> int:
    """Contact upsert + POST /api/emails/{id}/contact/{cid}/send (optional Mautic asset attachments).
    tags: contact tags (default [MAUTIC_MAIL_TAG]). Returns the Mautic contact id."""
    from mailer import MailPermanent, MailTransient
    try:
        async with _client() as client:
            r = await client.post("/api/contacts/new", json={"email": rcpt, "tags": list(tags or [tag()])})
            _raise_for(r, "contact")
            cid = int(r.json()["contact"]["id"])
            created = r.status_code == 201
            if db is not None:
                await _record(db, cid, rcpt, created, audience)
            payload = {"tokens": tokens, **({"assetAttachments": list(asset_ids)} if asset_ids else {})}
            s = await client.post(f"/api/emails/{email_id}/contact/{cid}/send", json=payload)
            _raise_for(s, "send")
            body = s.json()
            if not body.get("success"):
                raise MailPermanent("mautic send refused")
    except (httpx.TimeoutException, httpx.NetworkError) as exc:
        raise MailTransient(f"mautic {exc.__class__.__name__}") from None
    except (KeyError, ValueError, TypeError):
        raise MailPermanent("mautic response invalid") from None
    logger.info("MAUTIC_MAIL_SENT email_id=%s contact=%s created=%s", email_id, cid, int(created))
    return cid


async def _record(db, cid: int, rcpt: str, created: bool, audience: str) -> None:
    keep = 1 if audience in ("confirmed", "internal") else 0
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if created:
        await db.execute("INSERT OR IGNORE INTO mautic_mail_contact (contact_id, email_hash, created_at, keep) "
                         "VALUES (?, ?, ?, ?)", (cid, _email_hash(rcpt), now, keep))
    elif keep:
        await db.execute("UPDATE mautic_mail_contact SET keep = 1 WHERE contact_id = ?", (cid,))
    await db.commit()


async def purge_unconfirmed(db, days: int) -> int:
    """Delete Mautic contacts that mauxy created for a DOI mail and that never got a confirmed mail."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    async with db.execute("SELECT contact_id FROM mautic_mail_contact WHERE keep = 0 AND created_at < ?",
                          (cutoff,)) as cur:
        ids = [r[0] for r in await cur.fetchall()]
    if not ids:
        return 0
    done = 0
    async with _client() as client:
        for cid in ids:
            r = await client.delete(f"/api/contacts/{cid}/delete")
            if r.status_code in (200, 404):
                await db.execute("DELETE FROM mautic_mail_contact WHERE contact_id = ?", (cid,))
                done += 1
    await db.commit()
    return done
