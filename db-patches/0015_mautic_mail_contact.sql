-- 0015_mautic_mail_contact.sql -- mails via Mautic (mautic_mail.py, Ashant 21.12.2026: "mails must be
-- sent out ONLY via Mautic"). Mautic contacts that mauxy CREATED to deliver a mail: a contact created for a
-- DOI mail (address not confirmed) is deleted from Mautic after NEWSLETTER_PENDING_DAYS unless a confirmed
-- or internal mail went to it later (keep = 1). Pre-existing contacts are never listed here. No address,
-- only its SHA-256.
CREATE TABLE IF NOT EXISTS mautic_mail_contact (
    contact_id INTEGER PRIMARY KEY,   -- Mautic contact id
    email_hash TEXT NOT NULL,         -- SHA-256 of the lower-cased address
    created_at TEXT NOT NULL,
    keep       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_mautic_mail_contact_created ON mautic_mail_contact(created_at);
