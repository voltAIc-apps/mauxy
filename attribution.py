"""
Visitor attribution for every lead kind (traffic plan 17.12.2026, "UTM passthrough").

The website reads utm_* from the landing URL and the referring host (first touch, kept in memory
only: no cookie, no storage) and sends them with the lead. mauxy

  * validates them (short single-line strings, host names only: no full referrer URL, no query),
  * writes them as one "Attribution:" line into the crm.lead description (nothing is lost, even
    when no matching UTM record exists in Odoo), and
  * offers them to the Odoo sink as `visitor_utm`: source / medium / campaign are mapped to EXISTING
    utm.* records by name. Order per field: gate (lead-level utm_*, e.g. upgrade_check) > visitor >
    routed target > env default; the first name that exists in Odoo wins (the bot cannot create).
"""
from typing import Annotated, Optional

from pydantic import BaseModel, StringConstraints

UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content")
FIELDS = UTM_KEYS + ("referrer_host",)

Utm = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f<>]+$")]
Host = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, min_length=1, max_length=253,
                                        pattern=r"^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*$")]


class Fields(BaseModel):
    """Mixin for the lead request models (all optional; extra="forbid" stays on the subclasses)."""
    utm_source: Optional[Utm] = None
    utm_medium: Optional[Utm] = None
    utm_campaign: Optional[Utm] = None
    utm_term: Optional[Utm] = None
    utm_content: Optional[Utm] = None
    referrer_host: Optional[Host] = None


def of(d: dict) -> dict:
    """The attribution values of a stored payload dict (empty dict when none)."""
    return {k: d[k] for k in FIELDS if d.get(k)}


def line(a: dict) -> Optional[str]:
    """'Attribution: utm_source=…; utm_medium=…; referrer=host' or None."""
    if not a:
        return None
    parts = [f"{k}={a[k]}" for k in UTM_KEYS if a.get(k)]
    if a.get("referrer_host"):
        parts.append(f"referrer={a['referrer_host']}")
    return "Attribution: " + "; ".join(parts)


def visitor_utm(a: dict) -> dict:
    """source / medium / campaign for the CRM sink (term / content stay in the description)."""
    return {k: a[k] for k in ("utm_source", "utm_medium", "utm_campaign") if a.get(k)}
