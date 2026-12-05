-- 0.11.0: DNS-подмена для должников и белый список доменов (оплата Payme/Paynet без пополнения через кассу).
ALTER TABLE radius_settings ADD COLUMN IF NOT EXISTS dns_hijack boolean NOT NULL DEFAULT true;
ALTER TABLE radius_settings ADD COLUMN IF NOT EXISTS whitelist_domains text NOT NULL DEFAULT E'payme.uz\ncheckout.paycom.uz\npaycom.uz\npaynet.uz';
