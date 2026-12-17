"""
A3 (security tracker 17.12.2026): browsers call the newsletter endpoints WITHOUT a site key.

  T-A3-001  registered Origin, no Authorization -> the site of that Origin (challenge 200)
  T-A3-002  unknown / missing Origin without a key -> 401 (no default site)
  T-A3-003  a wrong key is 401 even from a registered Origin (no fallback for servers)
  T-A3-004  full subscribe by Origin: quiz of the site's topic, DOI pending, mail sent
  T-A3-005  unsubscribe by Origin still needs the quiz
  T-A3-006  BROWSER_ORIGIN_AUTH=false: key-only again
  T-A3-007  server callers with a key are unchanged
"""
import pytest

import main as mauxy_main
from tests.conftest import SITE_KEY

ADMIN = {"Authorization": "Bearer admin-test-key"}
ORIGIN = "https://www.site-a3.test"
PAGE = {"locale": "de", "source": "footer", "consent": True, "pageUrl": "https://site.test/de/"}


@pytest.fixture
def mapped(client):
    r = client.request_raw("PUT", "/api/admin/brands/simplify-erp", headers=ADMIN, json={"origins": [ORIGIN]})
    assert r.status_code == 200, r.text
    return client


def _solve(client, headers):
    r = client.request_raw("GET", "/api/challenge", headers=headers)
    assert r.status_code == 200, r.text
    token = r.json()["challenge"]
    topic, qid = token.split(".")[:2]
    (q,) = [q for q in mauxy_main.QUIZ_BANK[topic] if q["id"] == qid]
    return topic, {"challenge": token, "answer": q["answer"]}


def test_t_a3_001_registered_origin(mapped):
    topic, _ = _solve(mapped, {"Origin": ORIGIN})
    assert topic == "simplify-erp"


@pytest.mark.parametrize("headers", [{}, {"Origin": "https://evil.example"}, {"Origin": "null"}])
def test_t_a3_002_unknown_origin(mapped, headers):
    assert mapped.request_raw("GET", "/api/challenge", headers=headers).status_code == 401


def test_t_a3_003_wrong_key_no_fallback(mapped):
    h = {"Origin": ORIGIN, "Authorization": "Bearer not-a-site-key-000000"}
    assert mapped.request_raw("GET", "/api/challenge", headers=h).status_code == 401
    assert mapped.request_raw("GET", "/api/challenge", headers={"Origin": ORIGIN, "Authorization": "Basic eDp5"}).status_code == 401


def test_t_a3_004_subscribe_by_origin(outbox, odoo, mapped):
    _, sol = _solve(mapped, {"Origin": ORIGIN})
    r = mapped.request_raw("POST", "/api/subscribe", headers={"Origin": ORIGIN}, json={**PAGE, "email": "a3@example.com", **sol})
    assert r.status_code == 200 and r.json() == {"status": "pending_confirmation"}, r.text
    mapped.portal.call(__import__("jobs").drain)
    assert any(m["to"] == "a3@example.com" for m in outbox)


def test_t_a3_005_unsubscribe_needs_quiz(mapped):
    r = mapped.request_raw("POST", "/api/unsubscribe", headers={"Origin": ORIGIN},
                           json={"email": "a3@example.com", "challenge": "", "answer": -1, "company_website": ""})
    assert r.status_code in (409, 422)


def test_t_a3_006_switch_off(mapped, monkeypatch):
    monkeypatch.setattr(mauxy_main, "BROWSER_ORIGIN_AUTH", False)
    assert mapped.request_raw("GET", "/api/challenge", headers={"Origin": ORIGIN}).status_code == 401


def test_t_a3_007_key_unchanged(mapped):
    topic, _ = _solve(mapped, {"Authorization": f"Bearer {SITE_KEY}"})
    assert topic == "simplify-erp"
