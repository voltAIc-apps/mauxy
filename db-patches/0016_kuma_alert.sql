-- 0016_kuma_alert.sql -- monitor alerts Uptime Kuma -> mauxy -> Mautic admin mail (kuma_alert.py,
-- Ashant 23.12.2026 "Yes. But Cody + Machiavelli"; spec simplify-erp-gtm/infra/kuma_alert_spec.md).
-- One row per accepted webhook: the decision (sent / deduplicated / ...) drives de-duplication, the
-- per-monitor and global caps and the digest. No addresses, no token; rows older than 24 h are pruned.
CREATE TABLE IF NOT EXISTS kuma_alert (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           REAL    NOT NULL,            -- received (unix seconds, mauxy clock)
    monitor_id   INTEGER NOT NULL,
    monitor_name TEXT    NOT NULL,
    status       INTEGER NOT NULL,            -- 0 DOWN, 1 UP, 2 PENDING, 3 MAINTENANCE, -1 test
    kuma_time    TEXT    NOT NULL DEFAULT '',
    msg          TEXT    NOT NULL DEFAULT '',
    decision     TEXT    NOT NULL,            -- sent | flapping | deduplicated | muted | ignored | digest_queued | failed | test
    is_test      INTEGER NOT NULL DEFAULT 0,
    digested     INTEGER NOT NULL DEFAULT 0   -- digest_queued rows: 1 once part of a digest mail
);
CREATE INDEX IF NOT EXISTS idx_kuma_alert_monitor ON kuma_alert(monitor_id, ts);
CREATE INDEX IF NOT EXISTS idx_kuma_alert_ts ON kuma_alert(ts);

-- flapping monitors: no mail until `until` (unix seconds)
CREATE TABLE IF NOT EXISTS kuma_alert_mute (
    monitor_id INTEGER PRIMARY KEY,
    until      REAL    NOT NULL
);
