"""
Kostenlose Upgrade-Prüfung (flywheel G06, free_check_gate.md): kind `upgrade_check` of POST /api/lead.

The visitor picks version / edition / module band (step 1, no form), then leaves ONE e-mail address
(step 2) and optionally a pasted module list, the info-mail box (C-M) and a callback with phone (C-P).
They get a fixed price, checked by a person, within 24 working hours.

Flow switch UPGRADE_CHECK_FLOW (owner decision pending, default = the spec's recommendation):
  direct  the crm.lead is created at once (Art. 6 (1) b GDPR: the visitor asks for a quote). The
          address gets ONE receipt mail (server-side text only, no browser free text). The info box
          (C-M) needs its own double opt-in: the receipt mail then carries a confirmation link that
          adds the newsletter list only (the lead already exists).
  doi     exactly like the other kinds: DOI mail first, lead + newsletter after the click.

The days follow the owner's rule (days = 1 + 0.5 x (19 - version), target Odoo 20) and are computed
HERE, never taken from the browser. Modules are not in the rule: with modules > 0 the number is the
base effort only. No euros anywhere in this module (price not released, proposal 0010).

CRM: standard fields only (no x_ fields before the owner approves the write list). UTM source per
site (UPGRADE_CHECK_UTM_SOURCES), medium from the site / env, campaign UPGRADE_CHECK_CAMPAIGN. The
UTM records must exist in erp.wapsol (the bot cannot create them); missing ones are simply left out.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional
from zoneinfo import ZoneInfo

FLOW = os.environ.get("UPGRADE_CHECK_FLOW", "direct").strip().lower()
if FLOW not in ("direct", "doi"):
    FLOW = "direct"
CAMPAIGN = os.environ.get("UPGRADE_CHECK_CAMPAIGN", "g06-upgrade-2027q1").strip() or "g06-upgrade-2027q1"
SLA_HOURS = int(os.environ.get("UPGRADE_CHECK_SLA_HOURS", "24"))
HOLIDAYS = {d.strip() for d in os.environ.get("UPGRADE_CHECK_HOLIDAYS", "").split(",") if d.strip()}
TZ = ZoneInfo("Europe/Berlin")
TARGET = 20

Version = Literal["13", "14", "15", "16", "17", "18", "19", "older", "unknown"]
Edition = Literal["community", "enterprise", "unknown"]
ModuleBand = Literal["0", "1-4", "5-9", "10-19", "20+", "unknown"]

EDITION_SHORT = {"community": "CE", "enterprise": "EE", "unknown": "edition?"}
SUPPORT_END = {"16": "2025-09", "17": "2026-09", "18": "2027-09", "19": "2028-09"}


def flow() -> str:
    v = os.environ.get("UPGRADE_CHECK_FLOW", FLOW).strip().lower()
    return v if v in ("direct", "doi") else "direct"


def utm_source(site: str) -> str:
    """UPGRADE_CHECK_UTM_SOURCES = "simplify-erp=free-check,ludo=free-check-runludo"; unmapped
    site -> free-check-<site>, the default site -> free-check."""
    raw = os.environ.get("UPGRADE_CHECK_UTM_SOURCES", "simplify-erp=free-check")
    m = dict(p.split("=", 1) for p in raw.split(",") if "=" in p)
    m = {k.strip(): v.strip() for k, v in m.items() if k.strip() and v.strip()}
    return m.get(site) or ("free-check" if site == "simplify-erp" else f"free-check-{site}")


def days(version: str) -> Optional[float]:
    """The owner's rule for the upgrade to Odoo 20. None = no number (older / unknown)."""
    if not version.isdigit():
        return None
    return 1 + 0.5 * (19 - int(version))


def fmt_days(d: float, lang: str) -> str:
    s = f"{d:g}"
    return s.replace(".", ",") if lang == "de" else s


def module_floor(band: str) -> Optional[int]:
    return None if band == "unknown" else int(band.split("-")[0].rstrip("+"))


def honest_fit(edition: str, band: str) -> bool:
    """Enterprise with no own modules: Odoo's upgrade is included in the subscription."""
    return edition == "enterprise" and band == "0"


def hot(version: str, band: str, callback: bool) -> list[str]:
    """Reasons for the "Heißes Signal" (spec §2): version <= 17, >= 5 own modules, callback wanted."""
    why = []
    if version.isdigit() and int(version) <= 17:
        why.append(f"version {version} <= 17")
    if (module_floor(band) or 0) >= 5:
        why.append(f"{band} own modules")
    if callback:
        why.append("callback requested")
    return why


def _working(d: datetime) -> bool:
    return d.weekday() < 5 and d.date().isoformat() not in HOLIDAYS


def due(start: datetime, hours: int = SLA_HOURS) -> datetime:
    """start + `hours` of the clock that runs Mon-Fri only (Berlin; UPGRADE_CHECK_HOLIDAYS skipped).
    Submitted on a weekend: the clock starts Monday 00:00."""
    t = start.astimezone(TZ)
    left = timedelta(hours=hours)
    while left > timedelta(0):
        day_end = (t + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        if not _working(t):
            t = day_end
            continue
        step = min(left, day_end - t)
        t += step
        left -= step
    return t


DAY_NAMES = {"de": ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"),
             "en": ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")}


def fmt_due(t: datetime, lang: str) -> str:
    name = DAY_NAMES[lang][t.weekday()]
    if lang == "de":
        return f"{name}, {t:%d.%m.%Y}, {t:%H:%M} Uhr"
    return f"{name}, {t:%Y-%m-%d}, {t:%H:%M} (Berlin time)"


# ----------------------------------------------------------------------------- texts
# PLACEHOLDER copy until Walter's microcopy is delivered (spec §4, due 21.12.). Server-side text
# only: nothing the browser typed is echoed (the receipt mail goes to an unconfirmed address).

VERSION_TEXT = {"older": {"de": "älter als 13", "en": "older than 13"}, "unknown": {"de": "weiß nicht", "en": "not sure"}}
EDITION_TEXT = {"community": {"de": "Community", "en": "Community"}, "enterprise": {"de": "Enterprise", "en": "Enterprise"},
                "unknown": {"de": "weiß nicht", "en": "not sure"}}
BAND_TEXT = {"unknown": {"de": "weiß nicht", "en": "not sure"}}

RECEIPT = {
    "de": ("Ihre kostenfreie Upgrade-Prüfung auf {site}",
           "Guten Tag,\n\nvielen Dank für Ihre Anfrage zur kostenfreien Upgrade-Prüfung auf {site}.\n\n"
           "Ihre Angaben:\n{facts}\n\n"
           "Ihren von uns geprüften Festpreis erhalten Sie bis {due} an diese Adresse. "
           "Die Prüfung ist kostenfrei und unverbindlich.\n\n"
           "Modulliste nachreichen: Antworten Sie einfach auf unsere Festpreis-Mail mit der Liste "
           "(Odoo: Apps, Filter entfernen, Listenansicht, alle auswählen, Exportieren).{nl}\n\n"
           "Wenn die Anfrage nicht von Ihnen stammt, antworten Sie kurz auf diese Mail; dann löschen wir "
           "Ihre Angaben.{footer}"),
    "en": ("Your free upgrade check on {site}",
           "Hello,\n\nthank you for requesting the free upgrade check on {site}.\n\n"
           "Your details:\n{facts}\n\n"
           "You will receive a fixed price, checked by one of our experts, at this address by {due}. "
           "The check is free and without obligation.\n\n"
           "To add your module list, simply reply to our fixed-price mail with the list "
           "(Odoo: Apps, remove the filter, list view, select all, export).{nl}\n\n"
           "If this request was not yours, reply briefly to this mail and we will delete your details.{footer}"),
}
NL_CONFIRM = {
    "de": "\n\nSie möchten außerdem Informationen zum Upgrade per E-Mail. Bitte bestätigen Sie das mit diesem Link "
          "(gilt {hours} Stunden, einmal verwendbar):\n{link}\nOhne Bestätigung senden wir nur den Festpreis.",
    "en": "\n\nYou also asked for upgrade information by e-mail. Please confirm this with the link below "
          "(valid for {hours} hours, single use):\n{link}\nWithout confirmation we only send the fixed price.",
}


def facts(d: dict, lang: str) -> str:
    v, e, b = d["version"], d["edition"], d["modules_band"]
    version = VERSION_TEXT[v][lang] if v in VERSION_TEXT else f"Odoo {v}"
    band = BAND_TEXT[b][lang] if b in BAND_TEXT else b
    dd = days(v)
    if lang == "de":
        lines = [f"- Aktuelle Version: {version}", f"- Edition: {EDITION_TEXT[e][lang]}", f"- Eigene Module: {band}"]
        if dd is not None:
            lines.append(f"- Aufwand Upgrade auf Odoo {TARGET}: {fmt_days(dd, lang)} Personentag" + ("" if dd == 1 else "e")
                         + (" (Basisaufwand; eigene Module bewerten wir in der Prüfung)" if b != "0" else ""))
        if d.get("modules"):
            lines.append("- Modulliste: erhalten")
        if d.get("callback"):
            lines.append("- Rückruf: erwünscht")
    else:
        lines = [f"- Current version: {version}", f"- Edition: {EDITION_TEXT[e][lang]}", f"- Own modules: {band}"]
        if dd is not None:
            lines.append(f"- Effort for the upgrade to Odoo {TARGET}: {fmt_days(dd, lang)} person-day" + ("" if dd == 1 else "s")
                         + (" (base effort; we assess your own modules in the check)" if b != "0" else ""))
        if d.get("modules"):
            lines.append("- Module list: received")
        if d.get("callback"):
            lines.append("- Callback: requested")
    return "\n".join(lines)


def receipt_mail(*, site_label: str, footer: str, lang: str, d: dict, submitted: datetime,
                 nl_link: Optional[str], nl_hours: int) -> tuple[str, str]:
    subject, body = RECEIPT[lang]
    nl = NL_CONFIRM[lang].format(hours=nl_hours, link=nl_link) if nl_link else ""
    return subject.format(site=site_label), body.format(
        site=site_label, facts=facts(d, lang), due=fmt_due(due(submitted), lang), nl=nl,
        footer=f"\n\n{footer}" if footer else "")


# ----------------------------------------------------------------------------- CRM text (English, operator)


def lead_parts(d: dict, email: str, *, newsletter_state: str) -> tuple[str, str, list[str]]:
    """(title, head, body lines) of the crm.lead. newsletter_state: the C-M line of the description."""
    v, e, b = d["version"], d["edition"], d["modules_band"]
    domain = email.rsplit("@", 1)[-1]
    who = d.get("company") or domain
    why = hot(v, b, bool(d.get("callback")))
    src = f"v{v}" if v.isdigit() else ("<v13" if v == "older" else "v?")
    title = f"{'★ ' if why else ''}Website: Upgrade check {src}→v{TARGET} {EDITION_SHORT[e]} – {who}"
    head = "Free upgrade check (G06)"
    dd = days(v)
    body = [f"Current version: {v}", f"Edition: {e}", f"Own / third-party modules: {b}",
            f"Effort (owner rule 1 + 0.5 x (19 - version), base, target v{TARGET}): " + (f"{dd:g} days" if dd is not None else "no number (to be clarified)"),
            f"Support end of current version: {SUPPORT_END.get(v, '-')}",
            f"Honest fit (Enterprise, no own modules: upgrade included in the Odoo subscription): {'yes' if honest_fit(e, b) else 'no'}",
            f"Hot signal: {'yes – ' + '; '.join(why) + ' (SDR/AM within 4 working hours)' if why else 'no'}",
            f"Callback (C-P): {'yes' if d.get('callback') else 'no'}",
            f"Info mails (C-M): {newsletter_state}",
            f"Consent wording version: {d.get('consent_version') or '-'}",
            f"Email domain: {domain}",
            "Line: upg / Gate: g06"]
    if d.get("modules"):
        body += ["", "Module list (as pasted):", d["modules"]]
    else:
        body += ["", "Module list: not attached (may follow by reply)"]
    return title, head, body


def now() -> datetime:
    return datetime.now(timezone.utc)
