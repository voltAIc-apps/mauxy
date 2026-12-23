"""
T-KA-0xx: monitor alerts Uptime Kuma -> mauxy -> Mautic admin mail (kuma_alert.py, Ashant 23.12.2026;
spec simplify-erp-gtm/infra/kuma_alert_spec.md "Acceptance").

  T-KA-001..004  token: unset 403, short 403, missing / wrong 401, browser call 403
  T-KA-010..012  body: invalid JSON / foreign source / wrong version / too large -> 400; strings cleaned
  T-KA-020..023  send: one Mautic send per recipient, tag internal-admin, HTML escaped, no token / address in logs
  T-KA-030..032  DOWN, duplicate DOWN deduplicated, UP with downtime; reminder after 30 min
  T-KA-040       PENDING / MAINTENANCE logged only
  T-KA-050       flapping: 4 mails / hour, then one "muted" mail, then rate_limited
  T-KA-060       20 DOWNs in one minute -> 12 mails + 1 digest
  T-KA-070..071  test alert: always sent, "[Kuma TEST]", not counted; admin override -> test recipients only
  T-KA-080       Mautic down for every recipient -> 502, row 'failed' (next alert is not deduplicated)
Mautic is mocked with respx. Nothing leaves the process.
"""
import json
import logging
import re

import httpx
import pytest
import respx

import kuma_alert
import mautic_sink

BASE = "https://mautic.test"
TOKEN = "kuma-test-token-0123456789abcdef0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
RCPTS = "a@example.org,b@example.org,c@example.org"
SEND = re.compile(rf"{BASE}/api/emails/35/contact/(\d+)/send")


@pytest.fixture
def kuma(monkeypatch):
    monkeypatch.setenv("KUMA_ALERT_TOKEN", TOKEN)
    monkeypatch.setenv("KUMA_ALERT_RECIPIENTS", RCPTS)
    monkeypatch.setenv("KUMA_ALERT_TEST_RECIPIENTS", "test@example.org")
    monkeypatch.setattr(mautic_sink, "MAUTIC_BASE_URL", BASE)
    monkeypatch.setattr(mautic_sink, "_auth", lambda: ("u", "p"))


@pytest.fixture
def mautic():
    with respx.mock(assert_all_called=False) as m:
        ids = {}

        def contact(request):
            addr = json.loads(request.content)["email"]
            ids.setdefault(addr, 100 + len(ids))
            return httpx.Response(201, json={"contact": {"id": ids[addr]}})

        m.post(f"{BASE}/api/contacts/new").mock(side_effect=contact)
        m.send = m.post(SEND).mock(return_value=httpx.Response(200, json={"success": True}))
        m.ids = ids
        yield m


def body(mid=7, status=0, name="simplify-erp.de", msg="timeout", **kw):
    b = {"v": 1, "source": "uptime.re-cloud.io", "monitor_id": mid, "monitor_name": name, "monitor_type": "http",
         "status": status, "time": "2026-12-23 10:00:00", "msg": msg, "summary": msg}
    b.update(kw)
    return b


def post(client, b, headers=AUTH):
    return client.post("/api/alert/kuma", json=b, headers=headers)


def mails(m):
    return [json.loads(c.request.content)["tokens"] for c in m.send.calls]


def subjects(m):
    return [t["mauxy_subject"] for t in mails(m)]


# -- token ---------------------------------------------------------------------------------------
def test_t_ka_001_unset_token_403(client, monkeypatch):
    monkeypatch.delenv("KUMA_ALERT_TOKEN", raising=False)
    assert post(client, body()).status_code == 403


def test_t_ka_002_short_token_403(client, monkeypatch):
    monkeypatch.setenv("KUMA_ALERT_TOKEN", "short")
    assert post(client, body(), {"Authorization": "Bearer short"}).status_code == 403


def test_t_ka_003_missing_or_wrong_token_401(client, kuma):
    assert post(client, body(), {}).status_code == 401
    assert post(client, body(), {"Authorization": "Bearer " + "x" * 42}).status_code == 401
    assert post(client, body(), {"Authorization": TOKEN}).status_code == 401


def test_t_ka_004_browser_call_403(client, kuma):
    assert post(client, body(), {**AUTH, "Origin": "https://site.test"}).status_code == 403


# -- body ----------------------------------------------------------------------------------------
def test_t_ka_010_invalid_bodies_400(client, kuma):
    for b in (body(source="evil.example"), body(v=2), body(status=9), body(monitor_id="x"), [1, 2]):
        assert post(client, b).status_code == 400, b
    r = client.post("/api/alert/kuma", content=b"{nope", headers={**AUTH, "Content-Type": "application/json"})
    assert r.status_code == 400
    r = client.post("/api/alert/kuma", content=b"x" * (17 * 1024), headers={**AUTH, "Content-Type": "application/json"})
    assert r.status_code == 400


def test_t_ka_011_strings_cleaned_and_cut():
    a = kuma_alert.parse(json.dumps(body(name="a\r\nBcc: x@y" + "n" * 200, msg="m" * 900)).encode())
    assert "\n" not in a["monitor_name"] and len(a["monitor_name"]) == 100 and len(a["msg"]) == 300


def test_t_ka_012_html_escaped(client, kuma, mautic):
    assert post(client, body(name="<script>x</script>", msg='<img src=x onerror="a">')).json() == {"status": "sent"}
    h = mails(mautic)[0]["mauxy_html"]
    assert "<script>" not in h and "<img" not in h and "&lt;script&gt;" in h


# -- send ----------------------------------------------------------------------------------------
def test_t_ka_020_one_send_per_recipient_tagged(client, kuma, mautic, caplog):
    caplog.set_level(logging.DEBUG)
    r = post(client, body())
    assert r.status_code == 202 and r.json() == {"status": "sent"}
    assert mautic.send.call_count == 3 and set(mautic.ids) == set(RCPTS.split(","))
    contacts = [json.loads(c.request.content) for c in mautic.calls if c.request.url.path == "/api/contacts/new"]
    assert all(c["tags"] == ["internal-admin"] for c in contacts)
    t = mails(mautic)[0]
    assert t["mauxy_subject"] == "[Kuma] DOWN simplify-erp.de"
    assert "https://uptime.re-cloud.io/dashboard/7" in t["mauxy_text"] and "Time (Berlin)" in t["mauxy_text"]
    log = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith(("mauxy", "main")))
    assert TOKEN not in log and "a@example.org" not in log and "timeout" not in log


def test_t_ka_021_payload_cannot_choose_recipients(client, kuma, mautic):
    post(client, body(to="evil@example.org", recipients=["evil@example.org"]))
    assert "evil@example.org" not in mautic.ids


def test_t_ka_022_berlin_time():
    from datetime import datetime, timezone
    assert kuma_alert.berlin(datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)) == "2026-12-23 11:00 CET"
    assert kuma_alert.berlin(datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)) == "2026-07-01 12:00 CEST"
    assert kuma_alert.berlin(datetime(2026, 3, 29, 0, 59, tzinfo=timezone.utc)).endswith("CET")
    assert kuma_alert.berlin(datetime(2026, 3, 29, 1, 0, tzinfo=timezone.utc)).endswith("CEST")
    assert kuma_alert.berlin(datetime(2026, 10, 25, 1, 0, tzinfo=timezone.utc)).endswith("CET")


# -- dedupe / recovery ---------------------------------------------------------------------------
def _handle(client, b, now):
    a = kuma_alert.parse(json.dumps(b).encode())
    return client.portal.call(kuma_alert.handle, client.app.state.db, a, kuma_alert.recipients(), now)


def test_t_ka_030_down_dedupe_up(client, kuma, mautic):
    t0 = 1_800_000_000
    assert _handle(client, body(mid=11), t0) == (202, "sent")
    assert _handle(client, body(mid=11), t0 + 60) == (202, "deduplicated")
    assert _handle(client, body(mid=11, status=1, msg="200 OK"), t0 + 12 * 60) == (202, "sent")
    assert subjects(mautic)[::3] == ["[Kuma] DOWN simplify-erp.de", "[Kuma] UP simplify-erp.de (down 12 min)"]


def test_t_ka_031_reminder_after_window(client, kuma, mautic):
    t0 = 1_800_100_000
    assert _handle(client, body(mid=12), t0) == (202, "sent")
    assert _handle(client, body(mid=12), t0 + 1801) == (202, "sent")


def test_t_ka_032_status_change_always_sent(client, kuma, mautic):
    t0 = 1_800_200_000
    assert [_handle(client, body(mid=13, status=s), t0 + i)[1] for i, s in enumerate((0, 1, 0))] == ["sent"] * 3


def test_t_ka_040_pending_maintenance_ignored(client, kuma, mautic):
    assert post(client, body(mid=14, status=2)).json() == {"status": "ignored"}
    assert post(client, body(mid=14, status=3)).json() == {"status": "ignored"}
    assert mautic.send.call_count == 0


# -- caps ----------------------------------------------------------------------------------------
def test_t_ka_050_flapping_muted(client, kuma, mautic):
    t0 = 1_800_300_000
    out = [_handle(client, body(mid=15, status=i % 2), t0 + i * 60)[1] for i in range(7)]
    assert out == ["sent"] * 5 + ["rate_limited"] * 2
    assert subjects(mautic)[-1] == "[Kuma] simplify-erp.de flapping, muted 60 min"
    assert mautic.send.call_count == 5 * 3


def test_t_ka_060_burst_twelve_plus_digest(client, kuma, mautic):
    t0 = 1_800_400_000
    out = [_handle(client, body(mid=100 + i, name=f"m{i}"), t0 + i * 3)[1] for i in range(20)]
    assert out.count("sent") == 12 and out.count("digest_queued") == 8
    db = client.app.state.db
    assert client.portal.call(kuma_alert.flush_digest, db, t0 + 120) == 0  # window not over yet
    assert client.portal.call(kuma_alert.flush_digest, db, t0 + 36 + 600) == 8
    assert client.portal.call(kuma_alert.flush_digest, db, t0 + 1300) == 0  # only once
    s = subjects(mautic)
    assert len(s) == 13 * 3 and s[-1] == "[Kuma] 8 alerts (digest)"
    assert "m12: DOWN" in mails(mautic)[-1]["mauxy_text"]


# -- test alert / override -----------------------------------------------------------------------
def test_t_ka_070_test_alert_not_counted(client, kuma, mautic):
    for _ in range(3):
        assert post(client, body(mid=0, status=-1, name="test")).json() == {"status": "sent"}
    assert subjects(mautic)[0] == "[Kuma TEST] test" and mautic.send.call_count == 9
    assert post(client, body(mid=16)).json() == {"status": "sent"}


def test_t_ka_071_admin_override_test_recipients(client, kuma, mautic):
    r = post(client, body(mid=0, status=-1), {**AUTH, "X-Mauxy-Admin": "admin-test-key"})
    assert r.json() == {"status": "sent"} and list(mautic.ids) == ["test@example.org"] and mautic.send.call_count == 1
    assert post(client, body(mid=0, status=-1), {**AUTH, "X-Mauxy-Admin": "wrong"}).status_code == 401
    assert post(client, body(mid=0, status=-1), {"X-Mauxy-Admin": "admin-test-key"}).status_code == 401


# -- failure -------------------------------------------------------------------------------------
def test_t_ka_080_mautic_down_502(client, kuma):
    with respx.mock(assert_all_called=False) as m:
        m.post(f"{BASE}/api/contacts/new").mock(return_value=httpx.Response(503))
        assert post(client, body(mid=17)).status_code == 502
        m.post(f"{BASE}/api/contacts/new").mock(return_value=httpx.Response(201, json={"contact": {"id": 1}}))
        m.post(SEND).mock(return_value=httpx.Response(200, json={"success": True}))
        assert post(client, body(mid=17)).json() == {"status": "sent"}
