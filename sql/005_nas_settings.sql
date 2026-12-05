-- 0.6.0: per-NAS settings editable in the web UI (like Carbon NAS page). Additive, idempotent.
ALTER TABLE routers ADD COLUMN IF NOT EXISTS coa_port integer NOT NULL DEFAULT 3799;
ALTER TABLE routers ADD COLUMN IF NOT EXISTS ppp_interfaces varchar(200) NOT NULL DEFAULT '';
ALTER TABLE routers ADD COLUMN IF NOT EXISTS radius_sync boolean NOT NULL DEFAULT true;
ALTER TABLE routers ADD COLUMN IF NOT EXISTS note varchar(255) NOT NULL DEFAULT '';
