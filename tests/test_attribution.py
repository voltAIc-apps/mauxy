"""
Visitor attribution (attribution.py, traffic plan 17.12.2026): utm_* + referrer host on every lead kind.

  T-ATT-001  contact: attribution line in the description, existing utm.* records mapped
  T-ATT-002  unknown UTM names fall back to routing / env defaults (bot cannot create records)
  T-ATT-003  upgrade_check: the gate's source / campaign win, the visitor's medium is used
  T-ATT-004  Selbst-Check: stored with the submission, in the lead description and UTM fields
  T-ATT-005  validation: control characters, full referrer URLs, unknown keys -> 422
  T-ATT-006  without attribution nothing changes (no line, defaults)
"""
import pytest

from tests.conftest import click_confirm, drain
from tests.test_leads import COMPLETE, base, submit_and_confirm, token_of

ORIGIN = {"Origin": "https://site.test"}
ATT = {"utm_source": "linkedin", "utm_medium": "social", "utm_campaign": "w01-nav", "utm_term": "odoo 17 support",
       "utm_content": "post-a", "referrer_host": "WWW.LinkedIn.com"}


@pytest.fixture
def utm(odoo):
    odoo.add("utm.source", id=41, name="linkedin")
    odoo.add("utm.medium", id=42, name="social")
    odoo.add("utm.campaign", id=43, name="w01-nav")
    return odoo


def test_t_att_001_contact(client, outbox, utm):
    submit_and_confirm(client, outbox, base("contact", **ATT))
    (lead,) = utm.leads()
    assert (lead["source_id"], lead["medium_id"], lead["campaign_id"]) == (41, 42, 43)
    assert ("Attribution: utm_source=linkedin; utm_medium=social; utm_campaign=w01-nav; utm_term=odoo 17 support; "
            "utm_content=post-a; referrer=www.linkedin.com") in lead["description"]


def test_t_att_002_unknown_names_fall_back(client, outbox, odoo):
    submit_and_confirm(client, outbox, base("contact", utm_source="newsletter-x", utm_medium="print"))
    (lead,) = odoo.leads()
    assert (lead["source_id"], lead["medium_id"]) == (11, 12)  # env defaults simplify-erp.de / Website
    assert "Attribution: utm_source=newsletter-x; utm_medium=print" in lead["description"]


def test_t_att_003_upgrade_check_gate_wins(client, outbox, utm, monkeypatch):
    monkeypatch.setenv("UPGRADE_CHECK_FLOW", "direct")
    utm.add("utm.source", id=31, name="free-check")
    utm.add("utm.campaign", id=32, name="g06-upgrade-2027q1")
    payload = {"kind": "upgrade_check", "email": "it@muster.example", "lang": "de", "version": "16", **ATT}
    assert client.post("/api/lead", headers=ORIGIN, json=payload).status_code == 200
    drain(client)
    (lead,) = utm.leads()
    assert (lead["source_id"], lead["medium_id"], lead["campaign_id"]) == (31, 42, 32)
    assert "utm_campaign=w01-nav" in lead["description"]


def test_t_att_004_selfcheck(client, outbox, utm):
    payload = {"kind": "selfcheck", "email": "bob@example.com", "lang": "de", "picks": ["mail"], "answers": COMPLETE,
               "rules_version": "x", "consent": True, "company": "Muster GmbH", "salutation": "none", "name": "Bob Beispiel", **ATT}
    assert client.post("/api/lead", headers=ORIGIN, json=payload).status_code == 200
    drain(client)
    click_confirm(client, f"/api/selfcheck/confirm?token={token_of(outbox[0], '/api/selfcheck/confirm')}")
    drain(client)
    (lead,) = utm.leads()
    assert (lead["source_id"], lead["medium_id"], lead["campaign_id"]) == (41, 42, 43)
    assert "referrer=www.linkedin.com" in lead["description"]


@pytest.mark.parametrize("bad", [{"utm_source": "a\nb"}, {"utm_source": "x" * 101}, {"utm_campaign": "<script>"},
                                 {"referrer_host": "https://evil.example/path?q=1"}, {"referrer_host": "a b"},
                                 {"utm_id": "1"}, {"gclid": "abc"}])
def test_t_att_005_validation(bad, client, outbox, odoo):
    assert client.post("/api/lead", headers=ORIGIN, json=base("contact", **bad)).status_code == 422
    sc = {"kind": "selfcheck", "email": "bob@example.com", "lang": "de", "picks": ["mail"], "answers": COMPLETE,
          "rules_version": "x", "consent": True, "name": "Bob Beispiel", **bad}
    assert client.post("/api/lead", headers=ORIGIN, json=sc).status_code == 422


def test_t_att_006_without_attribution(client, outbox, odoo):
    submit_and_confirm(client, outbox, base("contact"))
    (lead,) = odoo.leads()
    assert "Attribution:" not in lead["description"]
    assert (lead["source_id"], lead["medium_id"]) == (11, 12)
