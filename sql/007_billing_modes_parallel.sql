-- 0.8.0: режимы начисления, заморозка услуг, параллельная работа с Carbon, пакеты импорта.
-- Только добавления; существующие данные не изменяются.
BEGIN;

ALTER TABLE billing_settings ADD COLUMN IF NOT EXISTS charge_mode VARCHAR(16) NOT NULL DEFAULT 'cycle';
ALTER TABLE billing_settings ADD COLUMN IF NOT EXISTS prorate_first BOOLEAN NOT NULL DEFAULT TRUE;
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_billing_charge_mode') THEN
    ALTER TABLE billing_settings ADD CONSTRAINT ck_billing_charge_mode CHECK (charge_mode IN ('cycle','month','daily'));
  END IF;
END $$;

ALTER TABLE services ADD COLUMN IF NOT EXISTS frozen_from DATE;
ALTER TABLE services ADD COLUMN IF NOT EXISTS frozen_until DATE;
ALTER TABLE services ADD COLUMN IF NOT EXISTS router_note VARCHAR(160);

-- Если FreeRADIUS не нашёл логин в нашей базе, он молчит (Do-Not-Respond), и роутер спрашивает Carbon.
ALTER TABLE radius_settings ADD COLUMN IF NOT EXISTS silent_unknown BOOLEAN NOT NULL DEFAULT TRUE;

CREATE TABLE IF NOT EXISTS import_batches (
    id SERIAL PRIMARY KEY,
    source VARCHAR(60) NOT NULL DEFAULT 'csv',
    filename VARCHAR(200),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_by INTEGER REFERENCES admin_users(id),
    total_rows INTEGER NOT NULL DEFAULT 0,
    created_count INTEGER NOT NULL DEFAULT 0,
    skipped_count INTEGER NOT NULL DEFAULT 0,
    rolled_back_at TIMESTAMPTZ,
    note TEXT
);
ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS import_batch_id INTEGER REFERENCES import_batches(id);
ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS external_ref VARCHAR(80);
CREATE INDEX IF NOT EXISTS ix_subscribers_import_batch ON subscribers(import_batch_id);

COMMIT;
