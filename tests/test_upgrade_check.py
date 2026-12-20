"""
Kostenlose Upgrade-Prüfung, kind upgrade_check of POST /api/lead (flywheel G06). Fake Odoo only.

  T-UPG-001..015  validation (tests/cases/upgrade_check_cases.json), flow direct
  T-UPG-020       direct: lead at submit (title, UTM, description), ONE receipt mail without browser text
  T-UPG-021       direct + info box: lead at once, newsletter only after its own DOI click; single use
  T-UPG-022       hot signal (version <= 17 / >= 5 modules / callback) and honest fit (EE, no modules)
  T-UPG-023       flow doi (config switch): nothing before the click, then lead + newsletter
  T-UPG-024       per-address cap also in the direct flow
  T-UPG-025       days rule, working-hours due date, UTM source per site
  T-UPG-026       lead token cannot be replayed as info-box token and vice versa
"""
import copy
import json
import re
from datetime import datetime
from pathlib import Path

import pytest

import upgrade_check
from tests.conftest import click_confirm, drain, is_neutral

HERE = Path(__file__).parent
CASES = json.loads((HERE / "cases" / "upgrade_check_cases.json").read_text(encoding="utf-8"))
ORIGIN = {"Origin": "https://site.test"}
PENDING = {"status": "pending_confirmation"}


def base(**overrides):
    b = copy.deepcopy(CASES["base"])
    b.update(overrides)
    for k, v in list(b.items()):
        if v == "{x8001}":
            b[k] = "x" * 8001
    return b


def rows(client, sql, params=()):
    async def _q(app):
        async with app.state.db.execute(sql, params) as cur:
            return [dict(r) for r in await cur.fetchall()]
    return client.portal.call(_q, client.app)


def link_of(mail):
    m = re.search(r"/api/lead/confirm\?token=(\S+)", mail["body"])
    return m and f"/api/lead/confirm?token={m.group(1)}"


@pytest.fixture
def direct(monkeypatch):
    monkeypatch.setenv("UPGRADE_CHECK_FLOW", "direct")


@pytest.fixture
def utm(odoo):
    odoo.add("utm.source", id=31, name="free-check")
    odoo.add("utm.campaign", id=32, name="g06-upgrade-2027q1")
    return odoo


@pytest.mark.parametrize("case", CASES["cases"], ids=[c["id"] for c in CASES["cases"]])
def test_upgrade_check_validation(case, client, outbox, odoo, direct):
    b = base(**case.get("set", {}))
    for k in case.get("delete", []):
        b.pop(k, None)
    resp = client.post("/api/lead", json=b, headers={"Origin": case.get("origin", "https://site.test")})
    drain(client)
    assert resp.status_code == case["expect_status"], resp.text
    if resp.status_code == 200:
        assert resp.json() == PENDING  # uniform answer, same as every other kind
    assert (len(odoo.leads()) == 1) == case["expect_lead"]
    assert (len(outbox) == 1) == case["expect_mail"]


def test_t_upg_020_direct_lead_and_receipt(client, outbox, utm, direct):
    payload = base(modules="sale\nx_geheim_bericht", company="Muster GmbH", consent_version="g06-v1",
                   page_url="https://site.test/de/odoo-upgrade")
    assert client.post("/api/lead", headers=ORIGIN, json=payload).json() == PENDING
    drain(client)
    (lead,) = utm.leads()
    assert lead["name"] == "★ Website: Upgrade check v16→v20 CE – Muster GmbH"
    assert (lead["source_id"], lead["medium_id"], lead["campaign_id"]) == (31, 12, 32)
    assert lead["email_from"] == "it@muster.example" and lead["partner_name"] == "Muster GmbH"
    desc = lead["description"]
    for s in ("Free upgrade check (G06). Submitted (flow direct, no confirmation click",
              "Effort (owner rule 1 + 0.5 x (19 - version), base, target v20): 2.5 days", "Support end of current version: 2025-09",
              "Hot signal: yes – version 16 &lt;= 17", "Info mails (C-M): no", "Consent wording version: g06-v1",
              "Email domain: muster.example", "Line: upg / Gate: g06", "x_geheim_bericht", "campaign g06-upgrade-2027q1"):
        assert s in desc, s
    (mail,) = outbox
    assert mail["to"] == "it@muster.example" and mail["subject"].startswith("Ihre kostenfreie Upgrade-Prüfung auf ")
    body = mail["body"]
    assert "Aufwand Upgrade auf Odoo 20: 2,5 Personentage (Basisaufwand; eigene Module bewerten wir in der Prüfung)" in body
    assert "Modulliste: erhalten" in body
    assert "x_geheim_bericht" not in body and "Muster GmbH" not in body  # no browser text to an unconfirmed address
    assert "€" not in body and "EUR" not in body  # no euros before 0010
    assert link_of(mail) is None  # no info box -> no confirmation link
    sub = rows(client, "SELECT status, newsletter, token_hash FROM lead_submission")[0]
    assert sub == {"status": "confirmed", "newsletter": 0, "token_hash": None}


def test_t_upg_021_info_box_needs_its_own_click(client, outbox, odoo, direct):
    client.post("/api/lead", headers=ORIGIN, json=base(newsletter=True))
    drain(client)
    assert len(odoo.leads()) == 1 and odoo.db["mailing.contact"] == {}
    assert "Info mails (C-M): requested, own double opt-in pending" in odoo.leads()[0]["description"]
    link = link_of(outbox[0])
    assert link and "Informationen zum Upgrade per E-Mail" in outbox[0]["body"]
    r = click_confirm(client, link)
    drain(client)
    assert r.status_code == 303 and r.headers["location"] == "https://site.test/de/anfrage/bestaetigt?art=upgrade_check_info"
    assert len(odoo.leads()) == 1  # still one lead
    (contact,) = odoo.db["mailing.contact"].values()
    assert contact["email"] == "it@muster.example"
    assert is_neutral(click_confirm(client, link))  # single use
    drain(client)
    assert len(odoo.db["mailing.subscription"]) == 1


def test_t_upg_022_hot_and_honest_fit(client, outbox, odoo, direct):
    client.post("/api/lead", headers=ORIGIN, json=base(version="19", edition="enterprise", modules_band="0"))
    drain(client)
    (lead,) = odoo.leads()
    assert lead["name"].startswith("Website: Upgrade check v19→v20 EE")  # not hot
    assert "Honest fit (Enterprise, no own modules: upgrade included in the Odoo subscription): yes" in lead["description"]
    assert "Hot signal: no" in lead["description"]
    assert "1 Personentag\n" in outbox[0]["body"] and "Basisaufwand" not in outbox[0]["body"]
    assert upgrade_check.hot("19", "5-9", False) == ["5-9 own modules"]
    assert upgrade_check.hot("19", "0", True) == ["callback requested"]
    assert upgrade_check.hot("18", "1-4", False) == []


def test_t_upg_023_doi_flow_switch(client, outbox, odoo, monkeypatch):
    monkeypatch.setenv("UPGRADE_CHECK_FLOW", "doi")
    client.post("/api/lead", headers=ORIGIN, json=base(newsletter=True))
    drain(client)
    assert odoo.leads() == [] and odoo.calls == []
    (mail,) = outbox
    assert "eine Anfrage zur kostenfreien Upgrade-Prüfung" in mail["body"]
    r = click_confirm(client, link_of(mail))
    drain(client)
    assert r.headers["location"] == "https://site.test/de/anfrage/bestaetigt?art=upgrade_check"
    (lead,) = odoo.leads()
    assert "Confirmed by double opt-in" in lead["description"] and "Info mails (C-M): yes (confirmed)" in lead["description"]
    assert len(odoo.db["mailing.contact"]) == 1


def test_t_upg_024_cap_direct(client, outbox, odoo, direct):
    for _ in range(5):
        assert client.post("/api/lead", headers=ORIGIN, json=base()).json() == PENDING
    drain(client)
    assert len(odoo.leads()) == 3 and len(outbox) == 3  # MAX_PENDING_PER_EMAIL, silent


def test_t_upg_025_rules(monkeypatch):
    assert [upgrade_check.days(v) for v in ("19", "18", "17", "16", "15", "14", "13")] == [1, 1.5, 2, 2.5, 3, 3.5, 4]
    assert upgrade_check.days("older") is None and upgrade_check.days("unknown") is None
    tz = upgrade_check.TZ
    fri = datetime(2027, 1, 8, 15, 0, tzinfo=tz)   # Friday 15:00 -> Monday 15:00
    assert upgrade_check.due(fri) == datetime(2027, 1, 11, 15, 0, tzinfo=tz)
    sat = datetime(2027, 1, 9, 10, 0, tzinfo=tz)   # weekend: clock starts Monday 00:00
    assert upgrade_check.due(sat) == datetime(2027, 1, 12, 0, 0, tzinfo=tz)
    monkeypatch.setattr(upgrade_check, "HOLIDAYS", {"2027-01-11"})
    assert upgrade_check.due(fri) == datetime(2027, 1, 12, 15, 0, tzinfo=tz)
    assert upgrade_check.fmt_due(datetime(2027, 1, 11, 15, 0, tzinfo=tz), "de") == "Montag, 11.01.2027, 15:00 Uhr"
    monkeypatch.setenv("UPGRADE_CHECK_UTM_SOURCES", "simplify-erp=free-check,ludo=free-check-runludo")
    assert upgrade_check.utm_source("ludo") == "free-check-runludo"
    assert upgrade_check.utm_source("simplify-erp") == "free-check"
    assert upgrade_check.utm_source("re-cloud") == "free-check-re-cloud"


def test_t_upg_026_tokens_do_not_cross(client, outbox, odoo, monkeypatch, token_signer):
    monkeypatch.setenv("UPGRADE_CHECK_FLOW", "direct")
    client.post("/api/lead", headers=ORIGIN, json=base(newsletter=True))
    drain(client)
    lid = rows(client, "SELECT id FROM lead_submission")[0]["id"]
    import leads_api
    forged = leads_api._signer.dumps({"l": lid, "b": "simplify-erp"})  # lead token for a confirmed row
    assert is_neutral(click_confirm(client, f"/api/lead/confirm?token={forged}"))
    drain(client)
    assert len(odoo.leads()) == 1 and odoo.db["mailing.contact"] == {}
