"""
SMTP -> Mautic bridge (Ashant 21.12.2026: "Cal.com and slyy.ai forms to Mautic? Yes"). Apps that can only
send SMTP (Cal.com / meetly, slyy-web) point their SMTP host at this listener inside the cluster
(Service mauxy-smtp, port SMTP_BRIDGE_PORT, default 2525). Every accepted message is re-sent through the
Mautic API as an administrative mail (generic Mautic emails "text:<from>" / "html:<from>" of
MAUTIC_MAIL_EMAILS, header X-Bus-Transport: email_admin -> sent at once, not via the content queue).

Rules (no open relay):
  - AUTH required (PLAIN / LOGIN). SMTP_BRIDGE_USERS = JSON {user: {"sha256": <hex of the password>,
    "from": ["addr", ...]}}: the From header address and the envelope sender must be in that user's list.
  - Only clients inside the cluster can reach it (ClusterIP Service, no ingress). No TLS (in-cluster hop).
  - Recipients: every RCPT gets its own Mautic send (Cc included); max SMTP_BRIDGE_MAX_RCPT per message.
  - Attachments (Cal.com invite.ics, ...): served for SMTP_BRIDGE_ATTACHMENT_TTL seconds under an
    unguessable mauxy URL (GET /api/bridge/attachment/{token}/{name}), attached via a temporary unpublished
    remote Mautic asset, the asset is deleted right after the send.
  - Inline cid: images are dropped (Mautic emails reference hosted images only).
Logs: message counts, recipient hash prefix, Mautic email id; never bodies, subjects or addresses.
"""
from __future__ import annotations

import asyncio
import email
import email.policy
import email.utils
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from typing import Optional

from aiosmtpd.smtp import SMTP, AuthResult, LoginPassword

import mautic_mail

logger = logging.getLogger("mauxy.smtp_bridge")

_ATT: dict[str, tuple[float, bytes, str, str]] = {}  # token -> (expires, content, mime, filename)
_A_TAG = re.compile(r"<a\b(?![^>]*data-mautic-disable-tracking)", re.I)
_CID_IMG = re.compile(r"<img\b[^>]*src=[\"']cid:[^\"']*[\"'][^>]*>", re.I)


def users() -> dict:
    try:
        v = json.loads(os.environ.get("SMTP_BRIDGE_USERS", "") or "{}")
        return v if isinstance(v, dict) else {}
    except ValueError:
        logger.error("SMTP_BRIDGE_USERS invalid JSON")
        return {}


def enabled() -> bool:
    return bool(users())


def _ttl() -> int:
    return int(os.environ.get("SMTP_BRIDGE_ATTACHMENT_TTL", "600"))


def _max_rcpt() -> int:
    return int(os.environ.get("SMTP_BRIDGE_MAX_RCPT", "5"))


def attachment(token: str) -> Optional[tuple[bytes, str, str]]:
    now = time.monotonic()
    for k in [k for k, v in _ATT.items() if v[0] < now]:
        _ATT.pop(k, None)
    v = _ATT.get(token)
    return (v[1], v[2], v[3]) if v else None


def _check_login(user: str, password: str) -> bool:
    u = users().get(user)
    if not isinstance(u, dict) or not u.get("sha256"):
        return False
    return hmac.compare_digest(hashlib.sha256(password.encode()).hexdigest(), str(u["sha256"]).lower())


class _Auth:
    def __call__(self, server, session, envelope, mechanism, auth_data):
        if isinstance(auth_data, LoginPassword):
            user, pw = auth_data.login.decode(errors="replace"), auth_data.password.decode(errors="replace")
            if _check_login(user, pw):
                return AuthResult(success=True, auth_data=user)
        return AuthResult(success=False, handled=False)


def _split(msg) -> tuple[str, Optional[str], list]:
    text = html = None
    files = []
    for p in msg.walk():
        if p.is_multipart():
            continue
        ctype = p.get_content_type()
        disp = (p.get_content_disposition() or "")
        if ctype == "text/plain" and text is None and disp != "attachment":
            text = p.get_content().replace("\r\n", "\n")
        elif ctype == "text/html" and html is None and disp != "attachment":
            html = p.get_content().replace("\r\n", "\n")
        elif p.get("Content-ID") and disp != "attachment":
            continue  # inline image: dropped
        else:
            name = p.get_filename() or ("invite.ics" if ctype == "text/calendar" else "anhang")
            data = p.get_payload(decode=True) or b""
            if data:
                files.append((re.sub(r"[^A-Za-z0-9._-]", "_", name)[:80] or "anhang", ctype, data))
    if text is None and html is not None:
        text = re.sub(r"<[^>]+>", " ", html)
        text = re.sub(r"[ \t]+", " ", text)
    return text or "", html, files


class Handler:
    async def handle_DATA(self, server, session, envelope):
        user = session.auth_data if isinstance(session.auth_data, str) else None
        if not user:
            return "530 5.7.0 Authentication required"
        allowed = {a.lower() for a in (users().get(user, {}).get("from") or [])}
        try:
            msg = email.message_from_bytes(envelope.content, policy=email.policy.default)
        except Exception:
            return "554 5.6.0 Message not parseable"
        sender = email.utils.parseaddr(str(msg["From"] or ""))[1].lower()
        if sender not in allowed or (envelope.mail_from or "").lower() not in allowed | {""}:
            logger.warning("SMTP_BRIDGE_SENDER_REFUSED user=%s", user)
            return "550 5.7.1 Sender not allowed"
        rcpts = list(dict.fromkeys(r.lower() for r in envelope.rcpt_tos))
        if not rcpts or len(rcpts) > _max_rcpt():
            return "550 5.5.3 Too many recipients"
        ids = mautic_mail.emails()
        text, html, files = _split(msg)
        subject = str(msg["Subject"] or "")
        if html is not None and f"html:{sender}" in ids:
            email_id = int(ids[f"html:{sender}"])
            html = _A_TAG.sub('<a data-mautic-disable-tracking=""', _CID_IMG.sub("", html))
            tokens = {"mauxy_subject": subject, "mauxy_text": text, "mauxy_html": html}
        elif f"text:{sender}" in ids:
            email_id = int(ids[f"text:{sender}"])
            tokens = {"mauxy_subject": subject, "mauxy_text": text}
        else:
            logger.error("SMTP_BRIDGE_NO_MAUTIC_EMAIL user=%s", user)
            return "550 5.7.1 No Mautic email for this sender"
        from mailer import MailPermanent, MailTransient
        try:
            assets = await self._assets(files)
            try:
                for r in rcpts:
                    await mautic_mail.send_prepared(email_id, tokens, r, "confirmed", server_db(), tuple(assets))
            finally:
                await self._drop_assets(assets)
        except MailTransient as exc:
            logger.warning("SMTP_BRIDGE_TEMPFAIL user=%s error=%s", user, str(exc)[:80])
            return "451 4.3.0 Try again later"
        except MailPermanent as exc:
            logger.error("SMTP_BRIDGE_FAILED user=%s error=%s", user, str(exc)[:80])
            return "554 5.3.0 Delivery refused"
        logger.info("SMTP_BRIDGE_SENT user=%s email_id=%s rcpts=%d attachments=%d", user, email_id, len(rcpts), len(files))
        return "250 2.0.0 Queued via Mautic"

    async def _assets(self, files) -> list:
        if not files:
            return []
        base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
        out = []
        async with mautic_mail._client() as client:
            for name, ctype, data in files:
                tok = secrets.token_urlsafe(24)
                _ATT[tok] = (time.monotonic() + _ttl(), data, ctype, name)
                r = await client.post("/api/assets/new", json={
                    "title": f"mauxy tmp {tok[:8]}", "storageLocation": "remote",
                    "remotePath": f"{base}/api/bridge/attachment/{tok}/{name}", "isPublished": True})
                mautic_mail._raise_for(r, "asset")
                out.append(int(r.json()["asset"]["id"]))
        return out

    async def _drop_assets(self, ids) -> None:
        if not ids:
            return
        async with mautic_mail._client() as client:
            for i in ids:
                try:
                    await client.delete(f"/api/assets/{i}/delete")
                except Exception:
                    logger.warning("SMTP_BRIDGE_ASSET_DELETE_FAILED id=%s", i)


_db = None


def server_db():
    return _db


async def start(db) -> Optional[asyncio.AbstractServer]:
    """lifespan: listen when SMTP_BRIDGE_USERS is set."""
    global _db
    if not enabled():
        return None
    _db = db
    port = int(os.environ.get("SMTP_BRIDGE_PORT", "2525"))
    loop = asyncio.get_running_loop()
    handler = Handler()
    srv = await loop.create_server(
        lambda: SMTP(handler, authenticator=_Auth(), auth_required=True, auth_require_tls=False,
                     hostname="mauxy-smtp", data_size_limit=10 * 1024 * 1024),
        host="0.0.0.0", port=port)
    logger.info("SMTP_BRIDGE_LISTENING port=%d users=%d", port, len(users()))
    return srv
