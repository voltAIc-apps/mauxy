"""T-SB-0xx: SMTP -> Mautic bridge (smtp_bridge.py, Ashant 21.12.2026: Cal.com / slyy-web via Mautic)."""
import asyncio
import hashlib
import json
import smtplib
from email.message import EmailMessage

import httpx
import pytest
import respx

import mautic_mail
import smtp_bridge

BASE = "https://mautic.test"


@pytest.fixture
def bridge_env(monkeypatch):
    monkeypatch.setenv("SMTP_BRIDGE_USERS", json.dumps({"meetly": {"sha256": hashlib.sha256(b"pw").hexdigest(),
                                                                  "from": ["ach@simplify-erp.com"]}}))
    monkeypatch.setenv("MAUTIC_MAIL_EMAILS", json.dumps({"html:ach@simplify-erp.com": 32, "text:ach@simplify-erp.com": 31}))
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://mauxy.test")
    import mautic_sink
    monkeypatch.setattr(mautic_sink, "MAUTIC_BASE_URL", BASE)
    monkeypatch.setattr(mautic_sink, "_auth", lambda: ("u", "p"))


def _run(port_holder, msg, login=("meetly", "pw"), rcpts=None):
    async def main():
        srv = await smtp_bridge.start(None)
        port = srv.sockets[0].getsockname()[1]
        def client():
            with smtplib.SMTP("127.0.0.1", port, timeout=10) as s:
                if login:
                    s.login(*login)
                return s.send_message(msg, to_addrs=rcpts)
        try:
            return await asyncio.to_thread(client)
        finally:
            srv.close()
    return asyncio.run(main())


def _msg(frm="Meetly <ach@simplify-erp.com>"):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = frm, "gast@example.com", "Buchung bestätigt"
    m.set_content("Hallo")
    m.add_alternative('<p>Hallo <a href="https://x.test">x</a></p>', subtype="html")
    m.add_attachment(b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n", maintype="text", subtype="calendar", filename="invite.ics")
    return m


@respx.mock
def test_t_sb_001_html_with_ics_via_mautic(bridge_env, monkeypatch):
    monkeypatch.setenv("SMTP_BRIDGE_PORT", "0")
    respx.post(f"{BASE}/api/contacts/new").mock(return_value=httpx.Response(201, json={"contact": {"id": 5}}))
    asset = respx.post(f"{BASE}/api/assets/new").mock(return_value=httpx.Response(201, json={"asset": {"id": 77}}))
    send = respx.post(f"{BASE}/api/emails/32/contact/5/send").mock(return_value=httpx.Response(200, json={"success": True}))
    drop = respx.delete(f"{BASE}/api/assets/77/delete").mock(return_value=httpx.Response(200, json={"asset": {}}))
    _run(None, _msg())
    body = json.loads(send.calls[0].request.content)
    assert body["assetAttachments"] == [77] and 'data-mautic-disable-tracking=""' in body["tokens"]["mauxy_html"]
    remote = json.loads(asset.calls[0].request.content)["file"]
    assert remote.startswith("https://mauxy.test/api/bridge/attachment/") and remote.endswith("/invite.ics")
    assert drop.called


def test_t_sb_002_wrong_password_and_foreign_sender_refused(bridge_env, monkeypatch):
    monkeypatch.setenv("SMTP_BRIDGE_PORT", "0")
    with pytest.raises(smtplib.SMTPAuthenticationError):
        _run(None, _msg(), login=("meetly", "nope"))
    with pytest.raises(smtplib.SMTPDataError):
        _run(None, _msg(frm="x@evil.test"))
    with pytest.raises(smtplib.SMTPSenderRefused):
        _run(None, _msg(), login=None)


def test_t_sb_003_attachment_url_get_and_head(client):
    smtp_bridge._ATT["tok"] = (10**12, b"BEGIN:VCALENDAR", "text/calendar", "invite.ics")
    assert client.head("/api/bridge/attachment/tok/invite.ics").status_code == 200
    r = client.get("/api/bridge/attachment/tok/invite.ics")
    assert r.status_code == 200 and r.content == b"BEGIN:VCALENDAR" and r.headers["content-type"].startswith("text/calendar")
    assert client.get("/api/bridge/attachment/tok/other.ics").status_code == 404
    assert client.get("/api/bridge/attachment/nope/invite.ics").status_code == 404
