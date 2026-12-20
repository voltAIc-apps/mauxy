-- 0014_mautic_optout.sql -- Abmeldung aus Mautic-Mailings über mauxy (Ashant 20.12.2026: "Mauxy should
-- handle Unsubscribes"). One row per opt-out token that was POSTed (RFC 8058 one-click or the button
-- of the GET page): idempotent per token, retried with backoff while Mautic / Odoo are unreachable,
-- resumed after a restart. No e-mail address here: the token (contact id + HMAC) is kept only until
-- the row is done or invalid, then cleared. Rows are deleted after LEAD_RETENTION_DAYS.
CREATE TABLE IF NOT EXISTS mautic_optout (
    token_hash      TEXT PRIMARY KEY,          -- SHA-256 of the token
    token           TEXT,                      -- cleared when done / invalid
    contact_id      INTEGER NOT NULL,
    state           TEXT NOT NULL DEFAULT 'queued',  -- queued | done | invalid | failed
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    created_at      TEXT NOT NULL,
    done_at         TEXT,
    mautic_result   TEXT,                      -- dnc_added | already_dnc
    odoo_result     TEXT,                      -- off | blacklisted | already | no_record
    last_error      TEXT
);
CREATE INDEX IF NOT EXISTS idx_mautic_optout_state ON mautic_optout(state);
