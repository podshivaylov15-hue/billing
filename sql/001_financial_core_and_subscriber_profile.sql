
-- ISP Billing Phase 1: additive financial core
-- PostgreSQL 12+. Does not modify or delete existing rows/tables.
-- Run only after a fresh pg_dump backup and review.

BEGIN;

CREATE TABLE IF NOT EXISTS billing_cycles (
    id BIGSERIAL PRIMARY KEY,
    service_id INTEGER NOT NULL REFERENCES services(id),
    period_start DATE NOT NULL,
    period_end DATE NOT NULL,
    amount NUMERIC(14,2) NOT NULL CHECK (amount >= 0),
    status VARCHAR(16) NOT NULL DEFAULT 'open'
        CHECK (status IN ('open','charged','cancelled')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    charged_at TIMESTAMPTZ,
    ledger_entry_id BIGINT REFERENCES ledger_entries(id),
    idempotency_key VARCHAR(160) NOT NULL UNIQUE,
    CONSTRAINT ck_billing_cycle_dates CHECK (period_end > period_start),
    CONSTRAINT uq_billing_cycle_period UNIQUE (service_id, period_start, period_end)
);

CREATE INDEX IF NOT EXISTS ix_billing_cycles_service_period
    ON billing_cycles(service_id, period_start DESC);

CREATE TABLE IF NOT EXISTS billing_adjustments (
    id BIGSERIAL PRIMARY KEY,
    service_id INTEGER NOT NULL REFERENCES services(id),
    subscriber_id INTEGER NOT NULL REFERENCES subscribers(id),
    amount NUMERIC(14,2) NOT NULL CHECK (amount <> 0),
    reason VARCHAR(255) NOT NULL,
    effective_date DATE NOT NULL,
    ledger_entry_id BIGINT REFERENCES ledger_entries(id),
    created_by INTEGER REFERENCES admin_users(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    idempotency_key VARCHAR(160) NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS billing_settings (
    id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    currency VARCHAR(3) NOT NULL DEFAULT 'UZS',
    cycle_days INTEGER NOT NULL DEFAULT 30 CHECK (cycle_days BETWEEN 1 AND 366),
    prorate_by_actual_days BOOLEAN NOT NULL DEFAULT TRUE,
    debt_block_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    debt_block_threshold NUMERIC(14,2) NOT NULL DEFAULT 0 CHECK (debt_block_threshold >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO billing_settings(id) VALUES (1) ON CONFLICT (id) DO NOTHING;

-- Subscriber/service cycle anchor. Existing next_charge_on is retained.
ALTER TABLE services
    ADD COLUMN IF NOT EXISTS billing_anchor_date DATE,
    ADD COLUMN IF NOT EXISTS billing_cycle_days INTEGER NOT NULL DEFAULT 30,
    ADD COLUMN IF NOT EXISTS last_billed_through DATE;

UPDATE services
   SET billing_anchor_date = COALESCE(billing_anchor_date, started_on, next_charge_on, CURRENT_DATE)
 WHERE billing_anchor_date IS NULL;

ALTER TABLE subscribers
    ADD COLUMN IF NOT EXISTS region VARCHAR(120),
    ADD COLUMN IF NOT EXISTS district VARCHAR(120),
    ADD COLUMN IF NOT EXISTS city VARCHAR(120),
    ADD COLUMN IF NOT EXISTS mahalla VARCHAR(160),
    ADD COLUMN IF NOT EXISTS street VARCHAR(160),
    ADD COLUMN IF NOT EXISTS house VARCHAR(40),
    ADD COLUMN IF NOT EXISTS corpus VARCHAR(40),
    ADD COLUMN IF NOT EXISTS apartment VARCHAR(40),
    ADD COLUMN IF NOT EXISTS gps_lat NUMERIC(10,7),
    ADD COLUMN IF NOT EXISTS gps_lon NUMERIC(10,7),
    ADD COLUMN IF NOT EXISTS passport_enc TEXT,
    ADD COLUMN IF NOT EXISTS pinfl_enc TEXT;

CREATE TABLE IF NOT EXISTS subscriber_contacts (
    id BIGSERIAL PRIMARY KEY,
    subscriber_id INTEGER NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
    contact_type VARCHAR(24) NOT NULL DEFAULT 'phone',
    contact_value VARCHAR(180) NOT NULL,
    contact_name VARCHAR(160),
    is_primary BOOLEAN NOT NULL DEFAULT FALSE,
    note TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_subscriber_contacts_value ON subscriber_contacts(contact_value);

CREATE TABLE IF NOT EXISTS subscriber_documents (
    id BIGSERIAL PRIMARY KEY,
    subscriber_id INTEGER NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
    document_type VARCHAR(40) NOT NULL,
    file_path TEXT NOT NULL,
    original_filename VARCHAR(255) NOT NULL,
    uploaded_by INTEGER REFERENCES admin_users(id),
    uploaded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    note TEXT
);

CREATE TABLE IF NOT EXISTS service_equipment (
    id BIGSERIAL PRIMARY KEY,
    service_id INTEGER NOT NULL REFERENCES services(id) ON DELETE CASCADE,
    equipment_type VARCHAR(40) NOT NULL,
    manufacturer VARCHAR(100),
    model VARCHAR(100),
    serial_number VARCHAR(120),
    mac_address VARCHAR(32),
    ownership VARCHAR(24) NOT NULL DEFAULT 'subscriber',
    installed_at DATE,
    returned_at DATE,
    note TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_service_equipment_serial ON service_equipment(serial_number);

CREATE TABLE IF NOT EXISTS service_tickets (
    id BIGSERIAL PRIMARY KEY,
    subscriber_id INTEGER NOT NULL REFERENCES subscribers(id),
    service_id INTEGER REFERENCES services(id),
    ticket_no VARCHAR(40) NOT NULL UNIQUE,
    subject VARCHAR(200) NOT NULL,
    description TEXT,
    priority VARCHAR(16) NOT NULL DEFAULT 'normal'
        CHECK (priority IN ('low','normal','high','urgent')),
    status VARCHAR(20) NOT NULL DEFAULT 'new'
        CHECK (status IN ('new','assigned','in_progress','waiting','resolved','closed','cancelled')),
    assigned_to INTEGER REFERENCES admin_users(id),
    created_by INTEGER REFERENCES admin_users(id),
    due_at TIMESTAMPTZ,
    resolved_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_service_tickets_status_due ON service_tickets(status, due_at);

CREATE TABLE IF NOT EXISTS service_ticket_history (
    id BIGSERIAL PRIMARY KEY,
    ticket_id BIGINT NOT NULL REFERENCES service_tickets(id) ON DELETE CASCADE,
    actor_id INTEGER REFERENCES admin_users(id),
    action VARCHAR(60) NOT NULL,
    old_value TEXT,
    new_value TEXT,
    note TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

COMMIT;
