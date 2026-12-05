-- 0.7.0: address-list for ACTIVE subscribers (e.g. Carbon-style "crb_auth_list"). Additive, idempotent.
ALTER TABLE radius_settings ADD COLUMN IF NOT EXISTS allow_address_list VARCHAR(40) NOT NULL DEFAULT '';
