-- 0013_selfcheck_attribution.sql -- visitor attribution for the Selbst-Check (traffic plan 17.12.2026):
-- JSON object with the optional utm_source / utm_medium / utm_campaign / utm_term / utm_content and
-- referrer_host the website sent with the submission (attribution.py; no full referrer URL, no IP).
-- Written into the crm.lead description and mapped to existing utm.* records. Same retention as the
-- row. NULL for rows of before this patch and for visits without UTM / referrer. The CTA lead kinds
-- keep these values in lead_submission.data (no schema change needed).
ALTER TABLE selfcheck_submission ADD COLUMN attribution TEXT;
