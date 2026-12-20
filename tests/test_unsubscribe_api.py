"""
Unsubscribe bridge site -> mauxy -> Mautic (unsubscribe_api.py, Ashant 20.12.2026).

  T-UB-001..004  signed call ok (email / token), JSON answer relayed, no address in logs / action_log
  T-UB-010..017  401: unknown site, weak secret, missing / bad / foreign-site signature, expired, replay,
                 body changed after signing; browser calls (Origin, preflight) 403
  T-UB-020..023  idempotency (existing DNC: no second write), not_found, invalid token, bad request
  T-UB-030..031  Mautic unreachable -> 503; per-site rate limit 429
  T-UB-040..042  Odoo mail.blacklist relay (off by default; existing partner / lead only; allowlist)
  T-UB-050..053  admin token sync, backfill, 401; OAuth2 client credentials incl. refresh on 401
  T-UB-060..061  /healthz, no page routes left
Mautic is mocked with respx, Odoo is the in-memory fake. Nothing leaves the process.
"""
import json
import logging
import re
import time

import httpx
import pytest
import respx

import mautic_sink
import odoo_client
import unsubscribe_api as ub

ADMIN = {"Authorization": "Bearer admin-test-key"}
SECRET = "s2s-simplify-erp-test-secret-0123456789abcdef"
EMAIL = "kunde@example.org"
CID = 5
SEARCH = re.compile(r"https://mautic\.test/api/contacts\?.*")


def contact(cid=CID, email=EMAIL, dnc=None, token=None):
    allf = {"email": email}
    if token is not None:
        allf[ub.FIELD] = token
    return {"id": cid, "fields": {"all": allf, "core": {"email": {"value": email}}}, "doNotContact": dnc or []}


def signed(body: dict, secret=SECRET, ts=None, raw=None):
    raw = raw if raw is not None else json.dumps(body).encode()
    ts = str(ts if ts is not None else int(time.time()))
    return {"content": raw, "headers": {"Content-Type": "application/json", "X-Mauxy-Timestamp": ts,
                                        "X-Mauxy-Signature": ub.sign(secret, ts, raw)}}


def call(client, body, **kw):
    return client.post(ub.PATH, **signed(body, **kw))


def by_email(email=EMAIL, site="simplify-erp", **extra):
    return {"site_id": site, "email": email, **extra}


def mock_search(respx_mock, c):
    return respx_mock.get(SEARCH).mock(return_value=httpx.Response(200, json={"contacts": {str(c["id"]): c} if c else {}}))


def mock_get(respx_mock, c, status=200):
    return respx_mock.get(f"https://mautic.test/api/contacts/{c['id']}").mock(
        return_value=httpx.Response(status, json={"contact": c} if status == 200 else {}))


def mock_dnc(respx_mock, cid=CID):
    return respx_mock.post(f"https://mautic.test/api/contacts/{cid}/dnc/email/add").mock(
        return_value=httpx.Response(200, json={"contact": {"id": cid}}))


@pytest.fixture(autouse=True)
def fresh_rate():
    ub._hits.clear()
    yield
    ub._hits.clear()


def action_rows(client):
    async def q():
        async with client.app.state.db.execute("SELECT * FROM action_log WHERE action = 'unsubscribe'") as cur:
            return [dict(r) for r in await cur.fetchall()]
    return client.portal.call(q)


# ------------------------------------------------------------------ ok

@respx.mock
def test_t_ub_001_email_signed_ok(respx_mock, client, caplog):
    caplog.set_level(logging.DEBUG)
    mock_search(respx_mock, contact())
    dnc = mock_dnc(respx_mock)
    r = call(client, by_email(channel="form", reason="zu viele Mails"))
    assert r.status_code == 200 and r.json() == {"status": "unsubscribed", "contact_id": CID, "already": False}
    assert dnc.call_count == 1 and b'"reason":1' in dnc.calls[0].request.content.replace(b" ", b"")
    assert EMAIL not in caplog.text
    (row,) = action_rows(client)
    assert row["site"] == "simplify-erp" and EMAIL not in json.dumps(row) and row["email"] == ub.routing.email_hash(EMAIL)


@respx.mock
def test_t_ub_002_token_signed_ok(respx_mock, client):
    mock_get(respx_mock, contact())
    mock_dnc(respx_mock)
    r = call(client, {"site_id": "slyy", "token": ub.make_token(CID, EMAIL), "channel": "one_click"},
             secret="s2s-slyy-test-secret-0123456789abcdef-xyz")
    assert r.status_code == 200 and r.json()["status"] == "unsubscribed"


def test_t_ub_003_token_format():
    t = ub.make_token(CID, EMAIL)
    assert re.fullmatch(r"5\.[A-Za-z0-9_-]{22}", t) and "example" not in t
    assert ub.token_matches(t, " KUNDE@example.org") and not ub.token_matches(t, "x@example.org")


def test_t_ub_004_sign_helper_documented_form():
    assert ub.sign("k" * 32, "1766224800", b"{}").startswith("v1=") and len(ub.sign("k" * 32, "1", b"")) == 67


# ------------------------------------------------------------------ 401 / 403

@pytest.mark.respx(assert_all_called=False)
@pytest.mark.parametrize("case", ["unknown_site", "weak_secret", "missing_sig", "bad_sig", "other_site_secret",
                                  "expired", "future", "body_changed", "not_json", "no_ts"])
def test_t_ub_010_unauthorized(respx_mock, client, case):
    route = respx_mock.route(host="mautic.test")
    body = by_email()
    if case == "unknown_site":
        kw = signed(by_email(site="evil"))
    elif case == "weak_secret":
        kw = signed(by_email(site="weak-site"), secret="too-short")
    elif case == "missing_sig":
        kw = signed(body); del kw["headers"]["X-Mauxy-Signature"]
    elif case == "bad_sig":
        kw = signed(body); kw["headers"]["X-Mauxy-Signature"] = "v1=" + "0" * 64
    elif case == "other_site_secret":
        kw = signed(body, secret="s2s-slyy-test-secret-0123456789abcdef-xyz")
    elif case == "expired":
        kw = signed(body, ts=int(time.time()) - 301)
    elif case == "future":
        kw = signed(body, ts=int(time.time()) + 301)
    elif case == "body_changed":
        kw = signed(body); kw["content"] = json.dumps(by_email("andere@example.org")).encode()
    elif case == "not_json":
        kw = signed({}, raw=b"email=x")
    else:
        kw = signed(body); del kw["headers"]["X-Mauxy-Timestamp"]
    r = client.post(ub.PATH, **kw)
    assert r.status_code == 401 and r.json() == {"status": "error", "error": "unauthorized"}
    assert not route.called


@respx.mock
def test_t_ub_011_replay_rejected(respx_mock, client):
    mock_search(respx_mock, contact())
    mock_dnc(respx_mock)
    kw = signed(by_email())
    assert client.post(ub.PATH, **kw).status_code == 200
    r = client.post(ub.PATH, **kw)
    assert r.status_code == 401


def test_t_ub_012_browser_calls_refused(client):
    kw = signed(by_email())
    kw["headers"]["Origin"] = "https://site.test"
    assert client.post(ub.PATH, **kw).status_code == 403
    pre = client.options(ub.PATH, headers={"Origin": "https://site.test", "Access-Control-Request-Method": "POST"})
    assert pre.status_code == 403 and "access-control-allow-origin" not in pre.headers


# ------------------------------------------------------------------ idempotency / results

@respx.mock
def test_t_ub_020_idempotent(respx_mock, client):
    state = {"dnc": []}

    def get_contact(request):
        return httpx.Response(200, json={"contacts": {"5": contact(dnc=state["dnc"])}})
    respx_mock.get(SEARCH).mock(side_effect=get_contact)

    def add(request):
        state["dnc"] = [{"channel": "email", "reason": 1}]
        return httpx.Response(200, json={})
    dnc = respx_mock.post(f"https://mautic.test/api/contacts/{CID}/dnc/email/add").mock(side_effect=add)
    now = int(time.time())
    a = call(client, by_email(), ts=now)
    b = call(client, by_email(), ts=now - 1)  # the site repeats the request (new signature)
    c = call(client, by_email(), ts=now - 2)
    assert a.json() == {"status": "unsubscribed", "contact_id": CID, "already": False}
    assert b.json() == c.json() == {"status": "unsubscribed", "contact_id": CID, "already": True}
    assert dnc.call_count == 1


@respx.mock
def test_t_ub_021_not_found(respx_mock, client):
    mock_search(respx_mock, None)
    r = call(client, by_email("nobody@example.org"))
    assert r.status_code == 200 and r.json() == {"status": "not_found"}


@respx.mock(assert_all_called=False)
def test_t_ub_022_invalid_token(respx_mock, client):
    mock_get(respx_mock, contact(cid=6, email="andere@example.org"))
    dnc = mock_dnc(respx_mock, cid=6)
    mac = ub.make_token(CID, EMAIL).split(".")[1]
    r = call(client, {"site_id": "simplify-erp", "token": f"6.{mac}"})
    assert r.status_code == 400 and r.json()["error"] == "invalid_token" and not dnc.called
    assert call(client, {"site_id": "simplify-erp", "token": "garbage"}).json()["error"] == "invalid_token"
    mock_get(respx_mock, contact(cid=77), status=404)
    assert call(client, {"site_id": "simplify-erp", "token": ub.make_token(77, EMAIL)}).status_code == 400


@pytest.mark.parametrize("body", [
    {"site_id": "simplify-erp"},
    {"site_id": "simplify-erp", "email": EMAIL, "token": "5.AAAAAAAAAAAAAAAAAAAAAA"},
    {"site_id": "simplify-erp", "email": "no-at-sign"},
    {"site_id": "simplify-erp", "email": EMAIL, "channel": "fax"},
    {"site_id": "simplify-erp", "email": EMAIL, "reason": "x" * 201},
])
def test_t_ub_023_bad_request(client, body):
    r = call(client, body)
    assert r.status_code == 400 and r.json()["error"] == "invalid_request"


# ------------------------------------------------------------------ outage / rate

@respx.mock
def test_t_ub_030_mautic_down_503(respx_mock, client):
    respx_mock.get(SEARCH).mock(return_value=httpx.Response(502))
    r = call(client, by_email())
    assert r.status_code == 503 and r.json() == {"status": "error", "error": "mautic_unreachable"}


@respx.mock
def test_t_ub_031_rate_limit_per_site(respx_mock, client, monkeypatch):
    monkeypatch.setattr(ub, "RATE_PER_MINUTE", 2)
    mock_search(respx_mock, None)
    codes = [call(client, by_email(f"a{i}@example.org")).status_code for i in range(3)]
    assert codes == [200, 200, 429]
    other = call(client, {"site_id": "slyy", "email": EMAIL}, secret="s2s-slyy-test-secret-0123456789abcdef-xyz")
    assert other.status_code == 200  # limit is per site


# ------------------------------------------------------------------ Odoo

@respx.mock
def test_t_ub_040_odoo_off_by_default(respx_mock, client, odoo):
    odoo.add("res.partner", name="Kunde", email=EMAIL)
    mock_search(respx_mock, contact())
    mock_dnc(respx_mock)
    assert call(client, by_email()).status_code == 200
    assert odoo.writes_to("mail.blacklist") == []


@respx.mock
def test_t_ub_041_odoo_blacklist_existing_only(respx_mock, client, odoo, monkeypatch):
    monkeypatch.setattr(ub, "ODOO_MODE", "blacklist")
    mock_search(respx_mock, contact())
    mock_dnc(respx_mock)
    call(client, by_email())
    assert odoo.writes_to("mail.blacklist") == []  # no partner / lead with this address
    odoo.add("crm.lead", name="Lead", email_from=EMAIL)
    call(client, by_email(), ts=int(time.time()) - 2)
    (w,) = odoo.writes_to("mail.blacklist")
    assert w[1] == "create" and w[2] == [{"email": EMAIL}]
    call(client, by_email(), ts=int(time.time()) - 3)
    assert len(odoo.writes_to("mail.blacklist")) == 1  # already blacklisted


def test_t_ub_042_odoo_client_allows_email_field_only():
    c = odoo_client.OdooClient.__new__(odoo_client.OdooClient)
    c._guard("mail.blacklist", "create", [{"email": EMAIL}])
    for vals in ({"email": EMAIL, "active": False}, {}, None):
        with pytest.raises(odoo_client.OdooRefused):
            c._guard("mail.blacklist", "create", [vals])
    with pytest.raises(odoo_client.OdooRefused):
        c._guard("mail.blacklist", "write", [[1], {"email": "x@y.de"}])


# ------------------------------------------------------------------ admin / OAuth2

def contacts_page(items):
    return httpx.Response(200, json={"total": len(items), "contacts": {str(c["id"]): c for c in items}})


@respx.mock
def test_t_ub_050_token_sync(respx_mock, client):
    good = ub.make_token(2, "b@example.org")
    pages = [contacts_page([contact(1, "a@example.org", token=""), contact(2, "b@example.org", token=good),
                            contact(3, "", token="")]), contacts_page([])]
    respx_mock.get("https://mautic.test/api/contacts").mock(side_effect=pages * 2)
    batch = respx_mock.patch("https://mautic.test/api/contacts/batch/edit").mock(return_value=httpx.Response(200, json={}))
    assert client.post("/api/admin/mautic-optout/tokens", headers=ADMIN).json() == {
        "seen": 3, "changed": 1, "written": 0, "no_email": 1, "dry_run": True}
    assert client.post("/api/admin/mautic-optout/tokens?dry_run=false", headers=ADMIN).json()["written"] == 1
    assert json.loads(batch.calls[0].request.content) == [{"id": 1, ub.FIELD: ub.make_token(1, "a@example.org")}]
    respx_mock.get("https://mautic.test/api/contacts").mock(return_value=contacts_page([contact(1, "a@example.org")]))
    assert client.post("/api/admin/mautic-optout/tokens?dry_run=false", headers=ADMIN).status_code == 409


@respx.mock
def test_t_ub_051_backfill(respx_mock, client):
    async def seed():
        db = client.app.state.db
        for email, result in (("w1@example.org", "ok"), ("w2@example.org", "quiz_failed"), ("w3@example.org", "unsubscribe_queued")):
            await db.execute("INSERT INTO action_log (ts, email, source_origin, source_ip, result, action, site) "
                             "VALUES ('2026-12-18T10:00:00+00:00', ?, '', '', ?, 'unsubscribe', 'simplify-web')", (email, result))
        await db.commit()
    client.portal.call(seed)
    respx_mock.get(SEARCH).mock(side_effect=[
        httpx.Response(200, json={"contacts": {"9": contact(9, "w1@example.org")}}), httpx.Response(200, json={"contacts": {}})])
    mock_dnc(respx_mock, cid=9)
    assert client.post("/api/admin/mautic-optout/backfill?since=2026-12-17", headers=ADMIN).json()["addresses"] == 2
    assert client.post("/api/admin/mautic-optout/backfill?since=2026-12-17&dry_run=false", headers=ADMIN).json() == {
        "addresses": 2, "dnc_added": 1, "already_or_absent": 1, "errors": 0, "dry_run": False}


def test_t_ub_052_admin_needs_key(client):
    assert client.post("/api/admin/mautic-optout/tokens").status_code == 401
    assert client.post("/api/admin/mautic-optout/backfill?since=2026-12-17").status_code == 401


@respx.mock
def test_t_ub_053_oauth2(respx_mock, client, monkeypatch):
    monkeypatch.setattr(mautic_sink, "MAUTIC_CLIENT_ID", "cid")
    monkeypatch.setattr(mautic_sink, "MAUTIC_CLIENT_SECRET", "csecret")
    monkeypatch.setattr(mautic_sink, "_oauth", mautic_sink._ClientCredentials())
    tok = respx_mock.post("https://mautic.test/oauth/v2/token").mock(side_effect=[
        httpx.Response(200, json={"access_token": "OLD", "expires_in": 3600}),
        httpx.Response(200, json={"access_token": "NEW", "expires_in": 3600})])
    search = respx_mock.get(SEARCH).mock(side_effect=[httpx.Response(401), httpx.Response(200, json={"contacts": {"5": contact()}})])
    dnc = mock_dnc(respx_mock)
    assert call(client, by_email()).json()["status"] == "unsubscribed"
    assert tok.call_count == 2 and b"grant_type=client_credentials" in tok.calls[0].request.content
    assert search.calls[1].request.headers["authorization"] == "Bearer NEW"
    assert dnc.calls[0].request.headers["authorization"] == "Bearer NEW"


# ------------------------------------------------------------------ probes / no pages

def test_t_ub_060_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ready"}


def test_t_ub_061_no_page_routes(client):
    assert client.get("/unsubscribe?t=5.AAAAAAAAAAAAAAAAAAAAAA").status_code == 404
    assert client.get(ub.PATH).status_code == 405
