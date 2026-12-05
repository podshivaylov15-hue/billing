-- 0.9.0: передача состояния на MikroTik (API), режим «предоплата», блокировка за долг включена по умолчанию.
BEGIN;

-- Включаем блокировку за долг один раз — при первом применении этой миграции.
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'radius_settings' AND column_name = 'push_enabled') THEN
    UPDATE billing_settings SET debt_block_enabled = TRUE WHERE id = 1;
  END IF;
END $$;

ALTER TABLE radius_settings ADD COLUMN IF NOT EXISTS push_enabled BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE radius_settings ADD COLUMN IF NOT EXISTS push_kick BOOLEAN NOT NULL DEFAULT TRUE;

CREATE TABLE IF NOT EXISTS router_push_state (
    service_id INTEGER PRIMARY KEY REFERENCES services(id) ON DELETE CASCADE,
    last_state VARCHAR(16),
    last_ip VARCHAR(45),
    router_id INTEGER,
    pushed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_error TEXT
);

ALTER TABLE billing_settings DROP CONSTRAINT IF EXISTS ck_billing_charge_mode;
ALTER TABLE billing_settings ADD CONSTRAINT ck_billing_charge_mode CHECK (charge_mode IN ('cycle','month','daily','prepaid'));

COMMIT;
