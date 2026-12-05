-- 0.5.0: subscriber card settings, groups, equipment, company/document settings, payment lookup. Additive, idempotent.
CREATE TABLE IF NOT EXISTS subscriber_groups (
    id serial PRIMARY KEY,
    name varchar(100) NOT NULL UNIQUE,
    comment varchar(255) NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS subscriber_settings (
    subscriber_id      integer PRIMARY KEY REFERENCES subscribers(id) ON DELETE CASCADE,
    warn_threshold     numeric(14,2),
    disconnect_threshold numeric(14,2),
    never_disconnect   boolean NOT NULL DEFAULT false,
    unlimited_until    date,
    discount_percent   numeric(5,2) NOT NULL DEFAULT 0 CHECK (discount_percent >= 0 AND discount_percent <= 100),
    group_id           integer REFERENCES subscriber_groups(id) ON DELETE SET NULL,
    note               text NOT NULL DEFAULT '',
    updated_at         timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS subscriber_equipment (
    id serial PRIMARY KEY,
    subscriber_id integer NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
    kind varchar(40) NOT NULL DEFAULT 'ONU',
    model varchar(120) NOT NULL DEFAULT '',
    serial varchar(80) NOT NULL DEFAULT '',
    mac varchar(40) NOT NULL DEFAULT '',
    status varchar(30) NOT NULL DEFAULT 'выдано',
    comment varchar(255) NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_equipment_sub ON subscriber_equipment (subscriber_id);
CREATE TABLE IF NOT EXISTS company_settings (
    key varchar(60) PRIMARY KEY,
    value text NOT NULL DEFAULT ''
);
INSERT INTO company_settings (key, value) VALUES
 ('company_name',''),('legal_name',''),('tax_id',''),('address',''),('phone',''),('bank_details',''),
 ('director',''),('receipt_footer','Спасибо за оплату!'),('contract_template','')
ON CONFLICT (key) DO NOTHING;
ALTER TABLE payment_gateways ADD COLUMN IF NOT EXISTS account_lookup varchar(20) NOT NULL DEFAULT 'account_no';
ALTER TABLE payment_gateways ADD COLUMN IF NOT EXISTS sandbox boolean NOT NULL DEFAULT true;
