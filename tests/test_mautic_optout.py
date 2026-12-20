"""
Abmeldung aus Mautic-Mailings über mauxy (mautic_optout.py, Ashant 20.12.2026).

  T-MOP-001..003  GET page: read-only, no Mautic call, strict headers; malformed token
  T-MOP-010..013  POST one-click (RFC 8058) + browser button: Mautic DNC, mauxy opt-out row,
                  no address stored with the token, HTML vs plain answer
  T-MOP-020..022  tampered / foreign tokens rejected (400), nothing written
  T-MOP-030..031  idempotency: repeat POST answers from the row; existing DNC not touched
  T-MOP-040..041  Mautic unreachable: 200 "received", retried, done after recovery; resume
  T-MOP-050..053  Odoo (MAUTIC_OPTOUT_ODOO=blacklist): only existing partner / lead, email field only
  T-MOP-060..064  admin: token sync (dry run, batch edit, missing field), backfill, snippet, 401
  T-MOP-070..071  Mautic OAuth2 client credentials (token cached, refreshed on 401)
Mautic is mocked with respx, Odoo is the in-memory fake. Nothing leaves the process.
"""
import re

import httpx
import pytest
import respx

import mautic_optout as mo
import mautic_sink
import odoo_client
from tests.conftest import drain

ADMIN = {"Authorization": "Bearer admin-test-key"}
ONE_CLICK = {"content": b"List-Unsubscribe=One-Click",
             "headers": {"Content-Type": "application/x-www-form-urlencoded"}}
HTML = {"Accept": "text/html,application/xhtml+xml"}
EMAIL = "kunde@example.org"
CID = 5


def contact(cid=CID, email=EMAIL, dnc=None, token=None):
    allf = {"email": email}
    if token is not None:
        allf[mo.FIELD] = token
    return {"id": cid, "fields": {"all": allf, "core": {"email": {"value": email}}}, "doNotContact": dnc or []}


def mock_contact(respx_mock, c=None, status=200):
    c = c or contact()
    return respx_mock.get(f"https://mautic.test/api/contacts/{c['id']}").mock(
        return_value=httpx.Response(status, json={"contact": c} if status == 200 else {}))


def mock_dnc(respx_mock, cid=CID, status=200):
    return respx_mock.post(f"https://mautic.test/api/contacts/{cid}/dnc/email/add").mock(
        return_value=httpx.Response(status, json={"contact": {"id": cid}}))


def url(token):
    return f"/unsubscribe?t={token}"


def optout_rows(client):
    async def q():
        db = client.app.state.db
        async with db.execute("SELECT * FROM mautic_optout") as cur:
            return [dict(r) for r in await cur.fetchall()]
    return client.portal.call(q)


def site_optout(client, email=EMAIL):
    import routing
    return client.portal.call(routing.optout_row, client.app.state.db, mo.SITE, email)


# ------------------------------------------------------------------ token

def test_token_format_and_binding():
    t = mo.make_token(CID, EMAIL)
    assert re.fullmatch(r"5\.[A-Za-z0-9_-]{22}", t)
    assert EMAIL not in t and "example" not in t
    assert mo.token_matches(t, EMAIL) and mo.token_matches(t, " KUNDE@example.org ")
    assert not mo.token_matches(t, "other@example.org")
    assert mo.make_token(6, EMAIL).split(".")[1] != t.split(".")[1]


# ------------------------------------------------------------------ GET

@respx.mock(assert_all_called=False)
def test_t_mop_001_get_page_is_read_only(respx_mock, client):
    route = respx_mock.route(host="mautic.test")
    t = mo.make_token(CID, EMAIL)
    r = client.get(url(t))
    assert r.status_code == 200
    assert f'<form id="mx-form" method="post" action="/unsubscribe?t={t}">' in r.text
    assert "Abmelden" in r.text and "Unsubscribe" in r.text
    assert not route.called and optout_rows(client) == []
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "form-action 'self'" in csp
    assert r.headers["cache-control"] == "no-store" and "noindex" in r.headers["x-robots-tag"]
    assert "http" not in r.text.replace(f"/unsubscribe?t={t}", "")  # no external resource, no tracker


@pytest.mark.parametrize("bad", ["", "abc", "5.short", "0.AAAAAAAAAAAAAAAAAAAAAA", "5.AAAAAAAAAAAAAAAAAAAAA*",
                                 "<script>.AAAAAAAAAAAAAAAAAAAAAA"])
def test_t_mop_002_get_malformed_token_invalid_page(client, bad):
    r = client.get("/unsubscribe", params={"t": bad})
    assert r.status_code == 200 and "Link ungültig" in r.text and "mx-form" not in r.text
    assert "<script>" not in r.text


def test_t_mop_003_head_like_get_no_write(client):
    r = client.head(url(mo.make_token(CID, EMAIL)))
    assert r.status_code in (200, 405) and optout_rows(client) == []


# ------------------------------------------------------------------ POST

@respx.mock
def test_t_mop_010_one_click_post(respx_mock, client):
    mock_contact(respx_mock)
    dnc = mock_dnc(respx_mock)
    t = mo.make_token(CID, EMAIL)
    r = client.post(url(t), **ONE_CLICK)
    assert r.status_code == 200 and r.text == "unsubscribed"
    assert dnc.call_count == 1
    body = dnc.calls[0].request.content
    assert b'"reason":1' in body.replace(b" ", b"")
    (row,) = optout_rows(client)
    assert row["state"] == "done" and row["token"] is None and row["mautic_result"] == "dnc_added"
    assert row["odoo_result"] == "off"
    assert EMAIL not in str(row)
    assert site_optout(client)["source"] == "self"


@respx.mock
def test_t_mop_011_browser_button_gets_html(respx_mock, client):
    mock_contact(respx_mock)
    mock_dnc(respx_mock)
    r = client.post(url(mo.make_token(CID, EMAIL)), data={"List-Unsubscribe": "One-Click"}, headers=HTML)
    assert r.status_code == 200 and "Sie sind abgemeldet" in r.text and "mx-form" not in r.text


@respx.mock
def test_t_mop_012_post_without_body_works(respx_mock, client):
    mock_contact(respx_mock)
    mock_dnc(respx_mock)
    r = client.post(url(mo.make_token(CID, EMAIL)))
    assert r.status_code == 200


def test_t_mop_013_oversized_body_rejected(client):
    r = client.post(url(mo.make_token(CID, EMAIL)), content=b"x" * 5000)
    assert r.status_code == 413 and optout_rows(client) == []


# ------------------------------------------------------------------ tampering

@respx.mock
def test_t_mop_020_tampered_mac_rejected(respx_mock, client):
    mock_contact(respx_mock)
    dnc = mock_dnc(respx_mock)
    t = mo.make_token(CID, EMAIL)
    bad = t[:-1] + ("A" if t[-1] != "A" else "B")
    r = client.post(url(bad), **ONE_CLICK)
    assert r.status_code == 400 and r.text == "invalid token"
    assert not dnc.called and site_optout(client) is None
    assert optout_rows(client)[0]["state"] == "invalid" and optout_rows(client)[0]["token"] is None


@respx.mock
def test_t_mop_021_token_of_other_contact_rejected(respx_mock, client):
    """MAC of contact 5 with the id of contact 6: someone tries to opt out another person."""
    mock_contact(respx_mock, contact(cid=6, email="andere@example.org"))
    dnc = mock_dnc(respx_mock, cid=6)
    mac = mo.make_token(CID, EMAIL).split(".")[1]
    r = client.post(url(f"6.{mac}"), headers=HTML)
    assert r.status_code == 400 and "Link ungültig" in r.text and not dnc.called


@respx.mock
def test_t_mop_022_unknown_contact_and_malformed(respx_mock, client):
    mock_contact(respx_mock, contact(cid=77), status=404)
    assert client.post(url(mo.make_token(77, EMAIL)), **ONE_CLICK).status_code == 400
    assert client.post("/unsubscribe?t=nonsense", **ONE_CLICK).status_code == 400


# ------------------------------------------------------------------ idempotency

@respx.mock
def test_t_mop_030_repeat_post_is_idempotent(respx_mock, client):
    get = mock_contact(respx_mock)
    dnc = mock_dnc(respx_mock)
    t = mo.make_token(CID, EMAIL)
    for _ in range(3):
        r = client.post(url(t), **ONE_CLICK)
        assert r.status_code == 200 and r.text == "unsubscribed"
    assert get.call_count == 1 and dnc.call_count == 1 and len(optout_rows(client)) == 1


@respx.mock
def test_t_mop_031_existing_dnc_not_touched(respx_mock, client):
    mock_contact(respx_mock, contact(dnc=[{"channel": "email", "reason": 2}]))
    dnc = mock_dnc(respx_mock)
    r = client.post(url(mo.make_token(CID, EMAIL)), **ONE_CLICK)
    assert r.status_code == 200 and not dnc.called
    assert optout_rows(client)[0]["mautic_result"] == "already_dnc"


# ------------------------------------------------------------------ Mautic unreachable

@respx.mock
def test_t_mop_040_mautic_down_then_recovers(respx_mock, client):
    get = respx_mock.get(f"https://mautic.test/api/contacts/{CID}")
    get.mock(return_value=httpx.Response(503))
    dnc = mock_dnc(respx_mock)
    t = mo.make_token(CID, EMAIL)
    r = client.request_nodrain("POST", url(t), **ONE_CLICK)
    assert r.status_code == 200 and r.text == "received"
    assert optout_rows(client)[0]["state"] == "queued"
    get.mock(return_value=httpx.Response(200, json={"contact": contact()}))
    drain(client)
    assert optout_rows(client)[0]["state"] == "done" and dnc.call_count == 1
    assert client.post(url(t), **ONE_CLICK).text == "unsubscribed"


@respx.mock
def test_t_mop_041_retries_exhausted_and_resume(respx_mock, client):
    respx_mock.get(f"https://mautic.test/api/contacts/{CID}").mock(return_value=httpx.Response(503))
    t = mo.make_token(CID, EMAIL)
    client.post(url(t), **ONE_CLICK)  # drains: all retries fail
    (row,) = optout_rows(client)
    assert row["state"] == "failed" and row["attempts"] == 3 and row["token"]  # kept for a manual retry


# ------------------------------------------------------------------ Odoo

@pytest.fixture
def blacklist_mode(monkeypatch):
    monkeypatch.setattr(mo, "ODOO_MODE", "blacklist")


@respx.mock
def test_t_mop_050_odoo_blacklist_existing_partner(respx_mock, client, odoo, blacklist_mode):
    odoo.add("res.partner", name="Kunde", email=EMAIL)
    mock_contact(respx_mock)
    mock_dnc(respx_mock)
    assert client.post(url(mo.make_token(CID, EMAIL)), **ONE_CLICK).status_code == 200
    (w,) = odoo.writes_to("mail.blacklist")
    assert w[1] == "create" and w[2] == [{"email": EMAIL}]
    assert optout_rows(client)[0]["odoo_result"] == "blacklisted"
    assert not [c for c in odoo.writes_to("res.partner")] and not odoo.writes_to("crm.lead")


@respx.mock
def test_t_mop_051_odoo_existing_lead_only(respx_mock, client, odoo, blacklist_mode):
    odoo.add("crm.lead", name="Lead", email_from=EMAIL)
    mock_contact(respx_mock)
    mock_dnc(respx_mock)
    client.post(url(mo.make_token(CID, EMAIL)), **ONE_CLICK)
    assert len(odoo.writes_to("mail.blacklist")) == 1


@respx.mock
def test_t_mop_052_odoo_no_record_no_write_and_already(respx_mock, client, odoo, blacklist_mode):
    mock_contact(respx_mock)
    mock_dnc(respx_mock)
    client.post(url(mo.make_token(CID, EMAIL)), **ONE_CLICK)
    assert odoo.writes_to("mail.blacklist") == [] and optout_rows(client)[0]["odoo_result"] == "no_record"
    odoo.add("mail.blacklist", email="zwei@example.org")
    odoo.add("res.partner", name="Zwei", email="zwei@example.org")
    mock_contact(respx_mock, contact(cid=8, email="zwei@example.org"))
    mock_dnc(respx_mock, cid=8)
    client.post(url(mo.make_token(8, "zwei@example.org")), **ONE_CLICK)
    assert odoo.writes_to("mail.blacklist") == []


def test_t_mop_053_odoo_client_allows_email_field_only():
    c = odoo_client.OdooClient.__new__(odoo_client.OdooClient)
    c._guard("mail.blacklist", "create", [{"email": EMAIL}])
    for vals in ({"email": EMAIL, "active": False}, {}, None):
        with pytest.raises(odoo_client.OdooRefused):
            c._guard("mail.blacklist", "create", [vals])
    with pytest.raises(odoo_client.OdooRefused):
        c._guard("mail.blacklist", "write", [[1], {"email": "x@y.de"}])
    with pytest.raises(odoo_client.OdooRefused):
        c._guard("res.partner", "write", [[1], {"is_blacklisted": True}])


# ------------------------------------------------------------------ admin

def contacts_page(items):
    return httpx.Response(200, json={"total": len(items), "contacts": {str(c["id"]): c for c in items}})


@respx.mock
def test_t_mop_060_token_sync(respx_mock, client):
    good = mo.make_token(2, "b@example.org")
    pages = [contacts_page([contact(1, "a@example.org", token=""), contact(2, "b@example.org", token=good),
                            contact(3, "", token="")]), contacts_page([])]
    respx_mock.get("https://mautic.test/api/contacts").mock(side_effect=pages * 2)
    batch = respx_mock.patch("https://mautic.test/api/contacts/batch/edit").mock(return_value=httpx.Response(200, json={}))
    r = client.post("/api/admin/mautic-optout/tokens", headers=ADMIN)
    assert r.json() == {"seen": 3, "changed": 1, "written": 0, "no_email": 1, "dry_run": True} and not batch.called
    r = client.post("/api/admin/mautic-optout/tokens?dry_run=false", headers=ADMIN)
    assert r.json()["written"] == 1
    import json
    assert json.loads(batch.calls[0].request.content) == [{"id": 1, mo.FIELD: mo.make_token(1, "a@example.org")}]


@respx.mock
def test_t_mop_061_token_sync_needs_field(respx_mock, client):
    c = contact(1, "a@example.org")  # no token field in Mautic
    respx_mock.get("https://mautic.test/api/contacts").mock(return_value=contacts_page([c]))
    r = client.post("/api/admin/mautic-optout/tokens?dry_run=false", headers=ADMIN)
    assert r.status_code == 409


@respx.mock
def test_t_mop_062_backfill_website_optouts(respx_mock, client):
    async def seed():
        db = client.app.state.db
        for email, result, site in (("w1@example.org", "ok", "simplify-erp"), ("w2@example.org", "quiz_failed", "simplify-erp"),
                                    ("w3@example.org", "unsubscribe_queued", "simplify-web")):
            await db.execute("INSERT INTO action_log (ts, email, source_origin, source_ip, result, action, site) "
                             "VALUES ('2026-12-18T10:00:00+00:00', ?, '', '', ?, 'unsubscribe', ?)", (email, result, site))
        await db.commit()
    client.portal.call(seed)
    search = respx_mock.get(re.compile(r"https://mautic\.test/api/contacts\?.*")).mock(side_effect=[
        httpx.Response(200, json={"contacts": {"9": contact(9, "w1@example.org")}}),
        httpx.Response(200, json={"contacts": {}})])
    dnc = mock_dnc(respx_mock, cid=9)
    r = client.post("/api/admin/mautic-optout/backfill?since=2026-12-17", headers=ADMIN)
    assert r.json()["addresses"] == 2 and r.json()["dry_run"] is True and not search.called
    r = client.post("/api/admin/mautic-optout/backfill?since=2026-12-17&dry_run=false", headers=ADMIN)
    assert r.json() == {"addresses": 2, "dnc_added": 1, "already_or_absent": 1, "errors": 0, "dry_run": False}
    assert dnc.call_count == 1


def test_t_mop_063_snippet(client, monkeypatch):
    monkeypatch.setattr(mo, "MAILTO", "abmelden@simplify-erp.com")
    j = client.get("/api/admin/mautic-optout/mail-snippet", headers=ADMIN).json()
    lu = j["headers"]["List-Unsubscribe"]
    assert lu.startswith("<https://mauxy.test/unsubscribe?t={contactfield=mauxy_optout_token}>, <mailto:abmelden@")
    assert j["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert 'data-mautic-disable-tracking="true"' in j["footer_link"]


def test_t_mop_064_admin_needs_key(client):
    for m, p in (("GET", "/api/admin/mautic-optout/mail-snippet"), ("POST", "/api/admin/mautic-optout/tokens"),
                 ("POST", "/api/admin/mautic-optout/backfill?since=2026-12-17")):
        assert client.request(m, p).status_code == 401


# ------------------------------------------------------------------ OAuth2

@respx.mock
def test_t_mop_070_oauth2_client_credentials(respx_mock, client, monkeypatch):
    monkeypatch.setattr(mautic_sink, "MAUTIC_CLIENT_ID", "cid")
    monkeypatch.setattr(mautic_sink, "MAUTIC_CLIENT_SECRET", "csecret")
    monkeypatch.setattr(mautic_sink, "_oauth", mautic_sink._ClientCredentials())
    tok = respx_mock.post("https://mautic.test/oauth/v2/token").mock(
        return_value=httpx.Response(200, json={"access_token": "AT1", "expires_in": 3600}))
    get = mock_contact(respx_mock)
    mock_dnc(respx_mock)
    client.post(url(mo.make_token(CID, EMAIL)), **ONE_CLICK)
    assert tok.call_count == 1  # cached for the DNC call
    assert get.calls[0].request.headers["authorization"] == "Bearer AT1"
    assert b"grant_type=client_credentials" in tok.calls[0].request.content


@respx.mock
def test_t_mop_071_oauth2_refresh_on_401(respx_mock, client, monkeypatch):
    monkeypatch.setattr(mautic_sink, "MAUTIC_CLIENT_ID", "cid")
    monkeypatch.setattr(mautic_sink, "MAUTIC_CLIENT_SECRET", "csecret")
    monkeypatch.setattr(mautic_sink, "_oauth", mautic_sink._ClientCredentials())
    respx_mock.post("https://mautic.test/oauth/v2/token").mock(side_effect=[
        httpx.Response(200, json={"access_token": "OLD", "expires_in": 3600}),
        httpx.Response(200, json={"access_token": "NEW", "expires_in": 3600})])
    respx_mock.get(f"https://mautic.test/api/contacts/{CID}").mock(side_effect=[
        httpx.Response(401), httpx.Response(200, json={"contact": contact()})])
    mock_dnc(respx_mock)
    assert client.post(url(mo.make_token(CID, EMAIL)), **ONE_CLICK).text == "unsubscribed"
