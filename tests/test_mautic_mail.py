"""T-MM-0xx: mails via Mautic (mautic_mail.py, Ashant 21.12.2026: "mails must be sent out ONLY via Mautic")."""
import asyncio
import json

import httpx
import pytest
import respx

import mailer
import mautic_mail

BASE = "https://mautic.test"
IDS = {"text:ach@simplify-erp.com": 30, "html:ach@simplify-erp.com": 31, "simplify-erp:doi_ebics_de": 40}


@pytest.fixture
def mautic_env(monkeypatch):
    monkeypatch.setenv("MAIL_MODE", "mautic")
    monkeypatch.setenv("MAIL_FROM", "Ashant Chalasani <ach@simplify-erp.com>")
    monkeypatch.setenv("MAIL_SENDER_DOMAINS", "simplify-erp.com")
    monkeypatch.setenv("MAUTIC_MAIL_EMAILS", json.dumps(IDS))
    monkeypatch.setenv("MAIL_LOGO_URLS", json.dumps({"ach@simplify-erp.com": "https://site.test/logo.png"}))
    import mautic_sink
    monkeypatch.setattr(mautic_sink, "MAUTIC_BASE_URL", BASE)
    monkeypatch.setattr(mautic_sink, "_auth", lambda: ("u", "p"))
    monkeypatch.setattr(mailer, "_db", None)


def _send(**kw):
    return asyncio.run(mailer.send("kim@example.com", kw.pop("subject", "Betreff"), kw.pop("body", "Text"), **kw))


@respx.mock
def test_t_mm_001_named_template_with_tokens(mautic_env):
    c = respx.post(f"{BASE}/api/contacts/new").mock(return_value=httpx.Response(201, json={"contact": {"id": 9}}))
    s = respx.post(f"{BASE}/api/emails/40/contact/9/send").mock(return_value=httpx.Response(200, json={"success": True}))
    assert _send(audience="doi", template=("simplify-erp:doi_ebics_de", {"confirm_url": "https://site.test/c?t=x"}))
    assert json.loads(c.calls[0].request.content) == {"email": "kim@example.com", "tags": ["mauxy-transactional"]}
    assert json.loads(s.calls[0].request.content) == {"tokens": {"confirm_url": "https://site.test/c?t=x"}}


@respx.mock
def test_t_mm_002_generic_text_and_doi_never_html(mautic_env):
    respx.post(f"{BASE}/api/contacts/new").mock(return_value=httpx.Response(200, json={"contact": {"id": 9}}))
    s = respx.post(f"{BASE}/api/emails/30/contact/9/send").mock(return_value=httpx.Response(200, json={"success": True}))
    assert _send(audience="doi", html="<p>x</p>", template=("unknown:key", {}))
    tokens = json.loads(s.calls[0].request.content)["tokens"]
    assert tokens == {"mauxy_subject": "Betreff", "mauxy_text": "Text\n"}


@respx.mock
def test_t_mm_003_html_logo_url_and_no_click_tracking(mautic_env):
    respx.post(f"{BASE}/api/contacts/new").mock(return_value=httpx.Response(200, json={"contact": {"id": 9}}))
    s = respx.post(f"{BASE}/api/emails/31/contact/9/send").mock(return_value=httpx.Response(200, json={"success": True}))
    logo = mailer.Attachment("logo.png", b"\x89PNG\r\n\x1a\n" + b"0" * 30, "image/png", inline_cid=mailer.BRAND_LOGO_CID)
    html = f'<img src="cid:{mailer.BRAND_LOGO_CID}"><a href="https://site.test/x">x</a>'
    assert _send(audience="confirmed", html=html, attachments=[logo])
    h = json.loads(s.calls[0].request.content)["tokens"]["mauxy_html"]
    assert 'src="https://site.test/logo.png"' in h and '<a data-mautic-disable-tracking="" href=' in h


@respx.mock
def test_t_mm_004_errors_classified(mautic_env, monkeypatch):
    monkeypatch.setenv("MAIL_MAX_ATTEMPTS", "1")
    respx.post(f"{BASE}/api/contacts/new").mock(return_value=httpx.Response(503))
    assert not _send(audience="confirmed")
    respx.post(f"{BASE}/api/contacts/new").mock(return_value=httpx.Response(200, json={"contact": {"id": 9}}))
    respx.post(f"{BASE}/api/emails/30/contact/9/send").mock(return_value=httpx.Response(200, json={"success": False}))
    assert not _send(audience="confirmed", key="k2")


def test_t_mm_005_unknown_sender_refused(mautic_env, monkeypatch):
    monkeypatch.setenv("MAUTIC_MAIL_EMAILS", "{}")
    with pytest.raises(mailer.MailPermanent):
        mautic_mail.plan(mailer.build("kim@example.com", "S", "B")[0].as_bytes(), "confirmed")
