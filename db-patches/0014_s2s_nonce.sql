-- 0014_s2s_nonce.sql -- unsubscribe bridge (unsubscribe_api.py, Ashant 20.12.2026: "mauxy acts as a
-- proxy to Mautic"). Replay guard of the signed server-to-server calls: one row per accepted signature,
-- kept for the replay window (S2S_MAX_SKEW_SECONDS) plus a margin, then purged. No address, no body.
CREATE TABLE IF NOT EXISTS s2s_nonce (
    sig_hash TEXT PRIMARY KEY,   -- SHA-256 of site + signature
    site     TEXT NOT NULL,
    seen_at  INTEGER NOT NULL    -- unix seconds
);
CREATE INDEX IF NOT EXISTS idx_s2s_nonce_seen ON s2s_nonce(seen_at);
