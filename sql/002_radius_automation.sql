-- ISP Billing 0.3.0: RADIUS / automation. Additive and idempotent. PostgreSQL 12+.
-- Every automation switch defaults to FALSE: applying this file changes no behaviour.
BEGIN;
CREATE TABLE IF NOT EXISTS radius_settings (
    id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    radius_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    disconnect_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    rate_change_mode VARCHAR(12) NOT NULL DEFAULT 'disconnect' CHECK (rate_change_mode IN ('disconnect','coa','next_login')),
    block_mode VARCHAR(16) NOT NULL DEFAULT 'address_list' CHECK (block_mode IN ('address_list','reject')),
    block_address_list VARCHAR(40) NOT NULL DEFAULT 'debtors',
    auto_charge_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    auto_charge_hour SMALLINT NOT NULL DEFAULT 1 CHECK (auto_charge_hour BETWEEN 0 AND 23),
    last_charge_date DATE,
    max_disconnects_per_run INTEGER NOT NULL DEFAULT 50 CHECK (max_disconnects_per_run >= 0),
    max_new_blocks_per_run INTEGER NOT NULL DEFAULT 50 CHECK (max_new_blocks_per_run >= 0),
    worker_heartbeat TIMESTAMPTZ,
    radius_server_ip VARCHAR(45) NOT NULL DEFAULT '146.158.15.254',
    notice_title VARCHAR(120) NOT NULL DEFAULT 'Доступ в интернет временно ограничен',
    notice_text VARCHAR(1000) NOT NULL DEFAULT 'На вашем лицевом счёте недостаточно средств. Пополните счёт — доступ восстановится автоматически в течение нескольких минут.',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO radius_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS radius_service_state (
    service_id INTEGER PRIMARY KEY,
    username VARCHAR(64) NOT NULL,
    last_state VARCHAR(12) NOT NULL DEFAULT 'active',
    pending_action VARCHAR(12) CHECK (pending_action IN ('disconnect','coa')),
    kick_attempts INTEGER NOT NULL DEFAULT 0,
    last_applied_at TIMESTAMPTZ,
    last_kick_at TIMESTAMPTZ,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS ix_radius_service_state_username ON radius_service_state(username);

CREATE TABLE IF NOT EXISTS automation_log (
    id BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    kind VARCHAR(32) NOT NULL,
    level VARCHAR(8) NOT NULL DEFAULT 'info' CHECK (level IN ('info','warning','error')),
    message TEXT NOT NULL,
    details TEXT
);
CREATE INDEX IF NOT EXISTS ix_automation_log_created ON automation_log(created_at DESC);

-- Used by app/advanced.py but never created by the original installer.
CREATE TABLE IF NOT EXISTS tariff_speed_periods (
    id SERIAL PRIMARY KEY,
    tariff_id INTEGER NOT NULL REFERENCES tariffs(id) ON DELETE CASCADE,
    start_time TIME NOT NULL, end_time TIME NOT NULL,
    download_mbps INTEGER NOT NULL, upload_mbps INTEGER NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_tariff_speed_periods_tariff ON tariff_speed_periods(tariff_id);
CREATE TABLE IF NOT EXISTS tariff_burst_profiles (
    tariff_id INTEGER PRIMARY KEY REFERENCES tariffs(id) ON DELETE CASCADE,
    enabled BOOLEAN NOT NULL DEFAULT FALSE,
    download_burst_limit_mbps INTEGER NOT NULL DEFAULT 0, download_burst_threshold_mbps INTEGER NOT NULL DEFAULT 0,
    download_burst_time_seconds INTEGER NOT NULL DEFAULT 0, upload_burst_limit_mbps INTEGER NOT NULL DEFAULT 0,
    upload_burst_threshold_mbps INTEGER NOT NULL DEFAULT 0, upload_burst_time_seconds INTEGER NOT NULL DEFAULT 0
);

-- Columns that newer FreeRADIUS 3.0.x SQL queries may reference (harmless nullable additions).
ALTER TABLE radacct
    ADD COLUMN IF NOT EXISTS framedipv6address INET, ADD COLUMN IF NOT EXISTS framedipv6prefix INET,
    ADD COLUMN IF NOT EXISTS framedinterfaceid TEXT, ADD COLUMN IF NOT EXISTS delegatedipv6prefix INET,
    ADD COLUMN IF NOT EXISTS class VARCHAR(64);
ALTER TABLE radpostauth
    ADD COLUMN IF NOT EXISTS calledstationid VARCHAR(50), ADD COLUMN IF NOT EXISTS callingstationid VARCHAR(50),
    ADD COLUMN IF NOT EXISTS class VARCHAR(64);
COMMIT;
