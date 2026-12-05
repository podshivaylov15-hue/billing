-- 0.8.1: паспортные и личные данные абонента (номер паспорта и ПИНФЛ хранятся зашифрованными в passport_enc / pinfl_enc).
BEGIN;
ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS passport_issued_by TEXT;
ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS passport_issued_on DATE;
ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS passport_dept_code VARCHAR(20);
ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS birth_date DATE;
ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS phone2 VARCHAR(40);
ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS registration_address TEXT;
COMMIT;
