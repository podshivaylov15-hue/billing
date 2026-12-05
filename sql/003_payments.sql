-- 0.4.0: payment gateways (Payme Merchant API, Paynet UWS) and manual payment methods. Additive and idempotent.
CREATE TABLE IF NOT EXISTS payment_gateways (
    provider        varchar(20) PRIMARY KEY,
    enabled         boolean NOT NULL DEFAULT false,
    merchant_id     varchar(128) NOT NULL DEFAULT '',
    login           varchar(96)  NOT NULL DEFAULT '',
    secret_enc      text,
    service_id      varchar(64)  NOT NULL DEFAULT '',
    account_field   varchar(40)  NOT NULL DEFAULT 'account_no',
    min_amount      numeric(14,2) NOT NULL DEFAULT 1000,
    max_amount      numeric(14,2) NOT NULL DEFAULT 10000000,
    allowed_ips     text NOT NULL DEFAULT '',
    updated_at      timestamptz NOT NULL DEFAULT now()
);
INSERT INTO payment_gateways (provider, login) VALUES ('payme','Paycom') ON CONFLICT (provider) DO NOTHING;
INSERT INTO payment_gateways (provider) VALUES ('paynet') ON CONFLICT (provider) DO NOTHING;

CREATE TABLE IF NOT EXISTS gateway_transactions (
    id              bigserial PRIMARY KEY,
    provider        varchar(20) NOT NULL,
    external_id     varchar(128) NOT NULL,
    subscriber_id   integer NOT NULL REFERENCES subscribers(id),
    amount_tiyin    bigint NOT NULL,
    state           integer NOT NULL,
    reason          integer,
    create_time     bigint NOT NULL,
    perform_time    bigint NOT NULL DEFAULT 0,
    cancel_time     bigint NOT NULL DEFAULT 0,
    payment_id      bigint,
    UNIQUE (provider, external_id)
);
CREATE INDEX IF NOT EXISTS ix_gateway_tx_sub ON gateway_transactions (subscriber_id);
CREATE INDEX IF NOT EXISTS ix_gateway_tx_time ON gateway_transactions (provider, create_time);

CREATE TABLE IF NOT EXISTS payment_methods (
    code        varchar(20) PRIMARY KEY,
    title       varchar(80) NOT NULL,
    enabled     boolean NOT NULL DEFAULT true,
    sort_order  integer NOT NULL DEFAULT 100
);
INSERT INTO payment_methods (code, title, sort_order) VALUES
 ('cash','Наличные',10),('bank','Банковский перевод',20),('terminal','Терминал / карта',30),
 ('payme_manual','Payme (внесён вручную)',40),('paynet_manual','Paynet (внесён вручную)',50),('other','Другое',90)
ON CONFLICT (code) DO NOTHING;

ALTER TABLE payments ADD COLUMN IF NOT EXISTS reference varchar(120);
ALTER TABLE payments ADD COLUMN IF NOT EXISTS cancelled_at timestamptz;
ALTER TABLE payments ADD COLUMN IF NOT EXISTS cancel_reason varchar(255);
