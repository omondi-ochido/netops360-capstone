-- Add company_id to config_backups for tenant isolation of backup records.
-- Apply after the core schema and the company_user_invitations migration.
BEGIN;

ALTER TABLE config_backups ADD COLUMN IF NOT EXISTS company_id uuid;

CREATE INDEX IF NOT EXISTS idx_config_backups_company_id
    ON config_backups (company_id) WHERE company_id IS NOT NULL;

-- Backfill: derive company ownership from the device's company_id.
-- Existing records whose device has no company_id remain unassigned (NULL)
-- and are therefore invisible to company-scoped users until reviewed.
UPDATE config_backups cb
SET company_id = d.company_id
FROM devices d
WHERE cb.device_id = d.id
  AND cb.company_id IS NULL
  AND d.company_id IS NOT NULL;

INSERT INTO schema_migrations(version)
VALUES ('202611290001_config_backups_company_id')
ON CONFLICT (version) DO NOTHING;
COMMIT;
