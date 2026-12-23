"""
Monitor alerts: Uptime Kuma -> mauxy -> Mautic admin mail (Ashant 23.12.2026 "Yes. But Cody + Machiavelli";
spec simplify-erp-gtm/infra/kuma_alert_spec.md). Mails only via Mautic (Ashant 21.12.2026), never SMTP.

  POST /api/alert/kuma   Authorization: Bearer <KUMA_ALERT_TOKEN>, JSON body (spec "Payload", max 16 KB)
  202 {"status": "sent" | "deduplicated" | "rate_limited" | "digest_queued" | "ignored"}
  400 invalid body, 401 wrong / missing token, 403 disabled (no token configured) or browser call,
  502 Mautic failed for every recipient.

Least privilege: the token can only send this one alert mail (Mautic email KUMA_ALERT_EMAIL_ID, default 35,
admin transport) to the fixed list KUMA_ALERT_RECIPIENTS (deployment env; the payload never chooses
recipients). Recipients are upserted as Mautic contacts tagged KUMA_ALERT_TAG (internal-admin), which is
in no content segment. Test override (acceptance only): header X-Mauxy-Admin: <ADMIN_API_KEY> together
with a valid Kuma token sends to KUMA_ALERT_TEST_RECIPIENTS instead.

Volume rules (state in SQLite, survives restarts, rows older than 24 h pruned):
  - test (monitor_id 0 or status -1): always sent, subject "[Kuma TEST]", not counted.
  - PENDING (2) / MAINTENANCE (3): logged only ("ignored").
  - de-duplication: same (monitor, status) as the monitor's last DOWN/UP and already mailed within
    KUMA_DEDUPE_SECONDS (1800) -> "deduplicated". A status change is always mailed.
  - flapping: per monitor at most KUMA_MONITOR_HOURLY (4) mails per hour; the next one becomes one
    "flapping, muted 60 min" mail, then the monitor is muted ("rate_limited").
  - global: at most KUMA_GLOBAL_MAX (12) mails per KUMA_GLOBAL_WINDOW (600 s); beyond that the alert is
    queued and one digest mail goes out when the oldest queued alert is a window old ("digest_queued").
Logs: monitor id, status, decision, Mautic email id, recipient hash prefix. Never token, bodies or addresses.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

import mautic_mail

logger = logging.getLogger("mauxy.kuma_alert")

PATH = "/api/alert/kuma"
MAX_BODY = 16 * 1024
STATUS_NAMES = {0: "DOWN", 1: "UP", 2: "PENDING", 3: "MAINTENANCE", -1: "TEST"}
LIMITS = {"monitor_name": 100, "monitor_type": 30, "time": 40, "msg": 300, "summary": 300}
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_lock = asyncio.Lock()


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def token() -> str:
    return os.environ.get("KUMA_ALERT_TOKEN", "").strip()


def _list(name: str) -> list[str]:
    return [a.strip().lower() for a in os.environ.get(name, "").split(",") if "@" in a]


def recipients() -> list[str]:
    return _list("KUMA_ALERT_RECIPIENTS")


def test_recipients() -> list[str]:
    return _list("KUMA_ALERT_TEST_RECIPIENTS")


def email_id() -> int:
    return _env_int("KUMA_ALERT_EMAIL_ID", 35)


def contact_tag() -> str:
    return os.environ.get("KUMA_ALERT_TAG", "internal-admin").strip() or "internal-admin"


def source() -> str:
    return os.environ.get("KUMA_ALERT_SOURCE", "uptime.re-cloud.io")


def dashboard() -> str:
    return os.environ.get("KUMA_DASHBOARD_URL", "https://uptime.re-cloud.io/dashboard").rstrip("/")


def _clean(v, limit: int) -> str:
    return _CTRL.sub(" ", str(v if v is not None else "")).strip()[:limit]


def parse(raw: bytes) -> Optional[dict]:
    """Validated, cleaned payload or None. Only the spec fields are kept."""
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(body, dict) or body.get("v") != 1 or body.get("source") != source():
        return None
    try:
        mid, status = int(body.get("monitor_id")), int(body.get("status"))
    except (TypeError, ValueError):
        return None
    if mid < 0 or mid > 10_000_000 or status not in STATUS_NAMES:
        return None
    out = {"monitor_id": mid, "status": status}
    for k, n in LIMITS.items():
        out[k] = _clean(body.get(k), n)
    out["monitor_name"] = out["monitor_name"] or f"monitor {mid}"
    return out


# -- time ----------------------------------------------------------------------------------------
def _last_sunday(year: int, month: int) -> datetime:
    d = datetime(year, month, 31 if month in (3, 10) else 30, 1, tzinfo=timezone.utc)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def berlin(dt: datetime) -> str:
    """Europe/Berlin without tzdata (slim image): CEST between the last Sundays of March and October, 01:00 UTC."""
    summer = _last_sunday(dt.year, 3) <= dt < _last_sunday(dt.year, 10)
    return (dt + timedelta(hours=2 if summer else 1)).strftime("%Y-%m-%d %H:%M ") + ("CEST" if summer else "CET")


def _times(ts: float) -> tuple[str, str]:
    dt = datetime.fromtimestamp(ts, timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M UTC"), berlin(dt)


def _duration(seconds: float) -> str:
    m = max(1, int(round(seconds / 60)))
    return f"{m} min" if m < 120 else f"{m // 60} h {m % 60} min"


# -- mail ----------------------------------------------------------------------------------------
def _render(subject: str, rows: list[tuple[str, str]], link: Optional[str], lines: list[str] = ()) -> dict:
    text = [subject, ""] + [f"{k}: {v}" for k, v in rows] + ([""] + list(lines) if lines else [])
    if link:
        text += ["", link]
    h = [f'<p id="kuma-title"><strong>{html.escape(subject)}</strong></p>',
         '<table id="kuma-rows" cellpadding="4" cellspacing="0">']
    h += [f"<tr><td><strong>{html.escape(k)}</strong></td><td>{html.escape(v)}</td></tr>" for k, v in rows]
    h.append("</table>")
    if lines:
        h.append('<ul id="kuma-list">' + "".join(f"<li>{html.escape(x)}</li>" for x in lines) + "</ul>")
    if link:
        e = html.escape(link, quote=True)
        h.append(f'<p id="kuma-link"><a data-mautic-disable-tracking="" href="{e}">{e}</a></p>')
    return {"mauxy_subject": subject, "mauxy_text": "\n".join(text), "mauxy_html": "\n".join(h)}


def alert_mail(a: dict, ts: float, *, test: bool = False, down_for: Optional[float] = None,
               flapping: bool = False) -> dict:
    name, state = a["monitor_name"], STATUS_NAMES.get(a["status"], str(a["status"]))
    if test:
        subject = f"[Kuma TEST] {name}"
    elif flapping:
        subject = f"[Kuma] {name} flapping, muted 60 min"
    else:
        subject = f"[Kuma] {state} {name}" + (f" (down {_duration(down_for)})" if down_for is not None else "")
    utc, ber = _times(ts)
    rows = [("Monitor", name), ("Status", state), ("Time (UTC)", utc), ("Time (Berlin)", ber)]
    if a.get("time"):
        rows.append(("Kuma time", a["time"]))
    if down_for is not None:
        rows.append(("Downtime", _duration(down_for)))
    if a.get("msg"):
        rows.append(("Message", a["msg"]))
    if a.get("summary") and a.get("summary") != a.get("msg"):
        rows.append(("Summary", a["summary"]))
    link = f"{dashboard()}/{a['monitor_id']}" if a["monitor_id"] else None
    return _render(subject, rows, link)


def digest_mail(items: list) -> dict:
    subject = f"[Kuma] {len(items)} alerts (digest)"
    lines = [f"{r['monitor_name']}: {STATUS_NAMES.get(r['status'], r['status'])} at {_times(r['ts'])[0]}"
             + (f" ({r['msg']})" if r["msg"] else "") for r in items]
    utc, ber = _times(time.time())
    return _render(subject, [("Alerts", str(len(items))), ("Sent (UTC)", utc), ("Sent (Berlin)", ber)],
                   dashboard(), lines)


def _hash(addr: str) -> str:
    return hashlib.sha256(addr.encode()).hexdigest()[:8]


async def deliver(tokens: dict, rcpts: list[str], db) -> int:
    """One Mautic send per recipient; returns how many went out."""
    from mailer import MailPermanent, MailTransient
    ok = 0
    for r in rcpts:
        try:
            await mautic_mail.send_prepared(email_id(), tokens, r, "internal", db, tags=[contact_tag()])
            ok += 1
        except (MailTransient, MailPermanent) as exc:
            logger.error("KUMA_ALERT_SEND_FAILED email_id=%s rcpt=%s error=%s", email_id(), _hash(r), str(exc)[:80])
    return ok


# -- decision ------------------------------------------------------------------------------------
async def _one(db, sql: str, args: tuple):
    async with db.execute(sql, args) as cur:
        return await cur.fetchone()


async def decide(db, a: dict, now: float) -> tuple[str, dict]:
    """(decision, mail options). Caller holds _lock."""
    mid, status = a["monitor_id"], a["status"]
    if mid == 0 or status == -1:
        return "test", {"test": True}
    if status in (2, 3):
        return "ignored", {}
    last = await _one(db, "SELECT status FROM kuma_alert WHERE monitor_id = ? AND status IN (0, 1) AND is_test = 0 "
                          "ORDER BY id DESC LIMIT 1", (mid,))
    if last is not None and last[0] == status:
        dup = await _one(db, "SELECT 1 FROM kuma_alert WHERE monitor_id = ? AND status = ? AND is_test = 0 AND ts > ? "
                             "AND decision IN ('sent', 'flapping', 'digest_queued') LIMIT 1",
                         (mid, status, now - _env_int("KUMA_DEDUPE_SECONDS", 1800)))
        if dup:
            return "deduplicated", {}
    mute = await _one(db, "SELECT until FROM kuma_alert_mute WHERE monitor_id = ?", (mid,))
    if mute and mute[0] > now:
        return "muted", {}
    opts: dict = {}
    if status == 1:
        start = await _one(db, "SELECT MIN(ts) FROM kuma_alert WHERE monitor_id = ? AND status = 0 AND is_test = 0 "
                               "AND ts > COALESCE((SELECT MAX(ts) FROM kuma_alert WHERE monitor_id = ? AND status = 1 "
                               "AND is_test = 0), 0)", (mid, mid))
        if start and start[0]:
            opts["down_for"] = now - start[0]
    hourly = await _one(db, "SELECT COUNT(*) FROM kuma_alert WHERE monitor_id = ? AND is_test = 0 AND ts > ? "
                            "AND decision IN ('sent', 'flapping')", (mid, now - 3600))
    if hourly[0] >= _env_int("KUMA_MONITOR_HOURLY", 4):
        await db.execute("INSERT OR REPLACE INTO kuma_alert_mute (monitor_id, until) VALUES (?, ?)", (mid, now + 3600))
        return "flapping", {"flapping": True}
    glob = await _one(db, "SELECT COUNT(*) FROM kuma_alert WHERE is_test = 0 AND ts > ? AND decision IN ('sent', 'flapping')",
                      (now - _env_int("KUMA_GLOBAL_WINDOW", 600),))
    if glob[0] >= _env_int("KUMA_GLOBAL_MAX", 12):
        return "digest_queued", {}
    return "sent", opts


RESPONSE = {"test": "sent", "sent": "sent", "flapping": "sent", "deduplicated": "deduplicated",
            "muted": "rate_limited", "digest_queued": "digest_queued", "ignored": "ignored"}


async def handle(db, a: dict, rcpts: list[str], now: Optional[float] = None) -> tuple[int, str]:
    now = time.time() if now is None else now
    async with _lock:
        decision, opts = await decide(db, a, now)
        cur = await db.execute(
            "INSERT INTO kuma_alert (ts, monitor_id, monitor_name, status, kuma_time, msg, decision, is_test) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (now, a["monitor_id"], a["monitor_name"], a["status"], a["time"], a["msg"], decision, int(decision == "test")))
        row_id = cur.lastrowid
        await db.commit()
    logger.info("KUMA_ALERT monitor=%s status=%s decision=%s", a["monitor_id"], a["status"], decision)
    if decision not in ("test", "sent", "flapping"):
        return 202, RESPONSE[decision]
    ok = await deliver(alert_mail(a, now, **opts), rcpts, db)
    if not ok:
        await db.execute("UPDATE kuma_alert SET decision = 'failed' WHERE id = ?", (row_id,))
        if decision == "flapping":
            await db.execute("DELETE FROM kuma_alert_mute WHERE monitor_id = ?", (a["monitor_id"],))
        await db.commit()
        return 502, "mautic_failed"
    logger.info("KUMA_ALERT_SENT monitor=%s email_id=%s rcpts=%d/%d", a["monitor_id"], email_id(), ok, len(rcpts))
    return 202, RESPONSE[decision]


async def flush_digest(db, now: Optional[float] = None) -> int:
    """Send one digest when the oldest queued alert is a window old. Returns the number of alerts in it."""
    now = time.time() if now is None else now
    async with _lock:
        async with db.execute("SELECT id, ts, monitor_name, status, msg FROM kuma_alert "
                              "WHERE decision = 'digest_queued' AND digested = 0 ORDER BY id") as cur:
            items = [dict(zip(("id", "ts", "monitor_name", "status", "msg"), r)) for r in await cur.fetchall()]
        if not items or items[0]["ts"] > now - _env_int("KUMA_GLOBAL_WINDOW", 600):
            return 0
        await db.executemany("UPDATE kuma_alert SET digested = 1 WHERE id = ?", [(i["id"],) for i in items])
        await db.commit()
    ok = await deliver(digest_mail(items), recipients(), db)
    logger.info("KUMA_ALERT_DIGEST alerts=%d email_id=%s rcpts=%d/%d", len(items), email_id(), ok, len(recipients()))
    return len(items)


async def prune(db, now: Optional[float] = None) -> None:
    now = time.time() if now is None else now
    await db.execute("DELETE FROM kuma_alert WHERE ts < ? AND NOT (decision = 'digest_queued' AND digested = 0)",
                     (now - 86400,))
    await db.execute("DELETE FROM kuma_alert_mute WHERE until < ?", (now,))
    await db.commit()


async def worker(db) -> None:
    """lifespan task: digest + prune every KUMA_WORKER_SECONDS (30)."""
    while True:
        await asyncio.sleep(_env_int("KUMA_WORKER_SECONDS", 30))
        if not token():
            continue
        try:
            await flush_digest(db)
            await prune(db)
        except Exception as exc:  # never kill the loop
            logger.error("KUMA_ALERT_WORKER_ERROR error=%s", exc.__class__.__name__)


# -- router --------------------------------------------------------------------------------------
def _resp(status: int, value: str) -> JSONResponse:
    key = "status" if status == 202 else "error"
    return JSONResponse({key: value}, status_code=status, headers={"Cache-Control": "no-store"})


def build_router(*, admin_key: Callable[[], str]) -> APIRouter:
    router = APIRouter()

    @router.post(PATH)
    async def kuma(request: Request):
        if request.headers.get("origin") is not None:  # server-to-server only
            return _resp(403, "forbidden")
        secret = token()
        if len(secret) < 32:
            if secret:
                logger.error("KUMA_ALERT_TOKEN too short, endpoint disabled")
            return _resp(403, "disabled")
        if not hmac.compare_digest(request.headers.get("authorization", "").encode(), f"Bearer {secret}".encode()):
            logger.warning("KUMA_ALERT_UNAUTHORIZED")
            return _resp(401, "unauthorized")
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BODY:
                return _resp(400, "too_large")
        a = parse(raw)
        if a is None:
            return _resp(400, "invalid_body")
        rcpts = recipients()
        admin = admin_key()
        override = request.headers.get("x-mauxy-admin")
        if override is not None:
            if not admin or not hmac.compare_digest(override.encode(), admin.encode()) or not test_recipients():
                return _resp(401, "unauthorized")
            rcpts = test_recipients()
            logger.info("KUMA_ALERT_TEST_RECIPIENTS rcpts=%d", len(rcpts))
        if not rcpts:
            logger.error("KUMA_ALERT_RECIPIENTS empty")
            return _resp(502, "no_recipients")
        status, value = await handle(request.app.state.db, a, rcpts)
        return _resp(status, value)

    return router
