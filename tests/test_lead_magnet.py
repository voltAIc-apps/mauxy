"""
Lead magnet EBICS-Leitfaden (Tobi gate variant B, Ashant 20.12.2026):
  T-LM-001  source ebics-leitfaden -> DOI mail with the gate text (no guide link before the click)
  T-LM-002  click -> guide mail with the PDF link (audience confirmed), redirect ?leitfaden=ebics,
            consent text version in the action log
  T-LM-003  without EBICS_GUIDE_URL the normal newsletter DOI is used (fail safe)
"""
import re

import main as mauxy_main
from tests.conftest import WEB_KEY, click_confirm, drain

URL = "https://simplify-erp.de/downloads/test/EBICS-Leitfaden.pdf"


def _subscribe(client, source="ebics-leitfaden", email="lm@example.com"):
    r = client.post("/api/subscribe", headers={"Authorization": f"Bearer {WEB_KEY}"}, json={
        "email": email, "locale": "de", "source": source, "consent": True, "pageUrl": "https://site.test/de/ebics"})
    assert r.status_code == 200, r.text
    drain(client)


def test_t_lm_001_002_guide_after_click(client, outbox, odoo, monkeypatch):
    monkeypatch.setitem(mauxy_main.LEAD_MAGNETS["ebics-leitfaden"], "url", URL)
    _subscribe(client)
    (doi,) = [m for m in outbox if m["to"] == "lm@example.com"]
    assert doi["subject"] == "Bitte bestätigen: Infomail und EBICS-Leitfaden"
    assert URL not in doi["body"] and "{" not in doi["body"]
    link = re.search(r"(/api/confirm\?token=\S+)", doi["body"]).group(1)
    resp = click_confirm(client, link)
    assert resp.status_code == 303 and resp.headers["location"].endswith("/de/newsletter/confirmed?leitfaden=ebics")
    drain(client)
    mails = [m for m in outbox if m["to"] == "lm@example.com" and m["subject"] == "Ihr EBICS-Leitfaden für Odoo"]
    assert len(mails) == 1 and URL in mails[0]["body"]


def test_t_lm_003_no_url_normal_doi(client, outbox, odoo, monkeypatch):
    monkeypatch.setitem(mauxy_main.LEAD_MAGNETS["ebics-leitfaden"], "url", "")
    _subscribe(client, email="lm2@example.com")
    (doi,) = [m for m in outbox if m["to"] == "lm2@example.com"]
    assert doi["subject"] == mauxy_main.NEWSLETTER_DOI["de"][0]
