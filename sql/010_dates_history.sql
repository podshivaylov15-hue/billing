-- 0.10.0: даты оплаты/отключения, история сессий (по данным роутера), автоподстановка IP.
ALTER TABLE services ADD COLUMN IF NOT EXISTS pay_due_on date;
ALTER TABLE services ADD COLUMN IF NOT EXISTS disconnect_on date;
ALTER TABLE radius_settings ADD COLUMN IF NOT EXISTS auto_ip boolean NOT NULL DEFAULT true;

CREATE TABLE IF NOT EXISTS session_history (
    id          bigserial PRIMARY KEY,
    login       varchar(64) NOT NULL,
    service_id  integer,
    ip          varchar(45),
    caller_id   varchar(64),
    router      varchar(100),
    started_at  timestamptz NOT NULL,
    last_seen   timestamptz NOT NULL,
    ended_at    timestamptz,
    end_reason  varchar(60)
);
CREATE INDEX IF NOT EXISTS ix_session_history_login ON session_history (login, started_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS uq_session_history_open ON session_history (login) WHERE ended_at IS NULL;
