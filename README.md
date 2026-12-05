# ISP Billing 0.11.2

## Установка одной командой (Ubuntu Server)

```bash
curl -fsSL https://raw.githubusercontent.com/podshivaylov15-hue/billing/main/get.sh | sudo bash
```

Подходит для любого сервера Ubuntu / Debian — привязки к конкретному IP нет:

- IP-адрес сервера определяется автоматически, установщик показывает его и даёт исправить; порт панели по умолчанию 8080;
- если PostgreSQL нет — он будет установлен; существующие базы данных не изменяются (создаётся отдельная база `ispbilling`);
- сразу устанавливается полная версия 0.11.2: схема БД, FreeRADIUS, службы worker / заглушка / DNS, ежедневный бэкап;
- если биллинг уже установлен (`/opt/isp-billing`), вместо установки запускается `upgrade-0.11.2.sh` с резервной копией БД.

Без вопросов (кроме пароля администратора):

```bash
curl -fsSL https://raw.githubusercontent.com/podshivaylov15-hue/billing/main/get.sh | sudo ISP_YES=1 ISP_PUBLIC_IP=1.2.3.4 ISP_PORT=8080 bash
```

Все адреса хранятся в `/opt/isp-billing/.env` (`PUBLIC_IP`, `APP_PORT`, `BILLING_HOST`, `NOTICE_LISTEN`, `DNS_LISTEN`, `STUB_IP`); после изменения: `systemctl restart ispbilling ispbilling-worker ispbilling-notice ispbilling-dns`.

Архив релиза: https://github.com/podshivaylov15-hue/billing/releases/latest

---

# ISP Billing — server installer 0.2.0

A first installable release for an ISP billing platform, adapted to the supplied Carbon Billing 5 screenshots and to the stated server:

- Ubuntu 20.04.1 LTS (`webserver`)
- Public service address: `203.0.113.10:8080`
- Existing PostgreSQL 12 cluster on port 5432
- MikroTik CCR2116 at `203.0.113.1` (to be integrated later)
- Initial subscriber target: about 1,000
- Payment channels planned: cash, Payme, Paynet

## What this release contains

### Working now
- Web login with password hashing (`scrypt`), signed session cookie, role checks and CSRF token on write requests.
- Dashboard: subscriber count, active subscribers, debtors, monthly receipts, integration status.
- Subscribers and contracts: account number, contract number, contacts/address, subscriber state, PPPoE login field, tariff assignment.
- Tariff directory: monthly price, download/upload speeds, description.
- Cashier operations: cash and bank-transfer receipt, immediate credit to the personal account, receipt number, transaction ledger.
- Personal account ledger: credit/debit, balance correction (admin/operator), operation history.
- Monthly billing preview and execution with a source key to prevent repeat charges for the same service and month.
- NAS/router register, IP pools, debtor report, CSV export, staff roles and audit journal.
- PostgreSQL schema for application data and standard FreeRADIUS SQL tables.
- Systemd service, daily PostgreSQL backup (14-day retention), health endpoint.
- FreeRADIUS and PostgreSQL module installation. FreeRADIUS remains stopped until MikroTik/NAS settings are intentionally applied.

### Not enabled / still requires a separate integration and acceptance test
- Live MikroTik API commands, PPPoE RADIUS authentication, CoA/Disconnect, live RADIUS accounting from CCR2116.
- Automatic service suspension/reactivation against the live router. This release only records subscriber status and account balance.
- Payme Merchant API and Paynet UWS production transaction handlers. The payment methods are not allowed to credit online payments in this release. The required gateway authentication, transaction lifecycle, cancellation/refunds, idempotency, IP restrictions, HTTPS and provider acceptance tests must be completed before live payments.
- Full contract documents, invoice/act PDF generation, discounts/loyalty, CRM/tickets, switch inventory, VLAN provisioning, SNMP/NetFlow, SMS/Telegram notifications, self-care subscriber portal.

The package is deliberately marked 0.2.0; it is not a claim of a finished production billing system.

## Install on the server

1. Transfer `isp-billing-full.zip` to the server.
2. Unpack it, then run:

   ```bash
   cd /path/to/isp-billing-full
   chmod +x install.sh
   sudo bash install.sh
   ```

3. The installer asks for confirmation, administrator login and password. Choose a unique password of at least 12 characters.
4. On successful installation open:

   `http://203.0.113.10:8080`

5. Check service state:

   ```bash
   systemctl status ispbilling --no-pager
   curl http://203.0.113.10:8080/health
   journalctl -u ispbilling -n 100 --no-pager
   ```

## Non-destructive installation behaviour

The installer:
- creates a separate database named `ispbilling` and DB role `ispbilling`;
- uses the existing local PostgreSQL cluster and connects to `127.0.0.1`;
- does not drop, rename, migrate or alter `iqro` or `faceid.texnoxizmat.uz`;
- does not change `postgresql.conf`, `pg_hba.conf`, PostgreSQL listen addresses, Docker state, UFW, iptables, network interfaces or MikroTik;
- does not start FreeRADIUS. It installs FreeRADIUS packages and prepares RADIUS SQL tables for later integration;
- does not replace a non-empty `/opt/isp-billing` silently: it first saves a tar backup in `/var/backups/ispbilling-installer/`.

If an existing `ispbilling` database belongs to another role, the installer stops rather than changing ownership.

## Security note — public IP and HTTP

The requested panel URL is initially HTTP on a public IP. HTTP does not encrypt logins, session cookies or subscriber data. Do not use the panel over untrusted networks or enter live payment secrets until HTTPS is enabled. Prefer HTTPS or a VPN/private management network.

No firewall is modified automatically because UFW is inactive on the supplied server and enabling it blindly could interrupt existing access. Check upstream filtering and allow only the required TCP port 8080 from authorized networks where possible.

### Optional HTTPS without a domain

Let's Encrypt now supports public certificates for IP addresses, but these are short-lived (160 hours). Certbot 5.4+ is required, and the IP must be reachable for the HTTP-01 challenge on TCP port 80. If port 80 is available and inbound validation is possible, run:

```bash
sudo /usr/local/sbin/ispbilling-enable-ip-tls admin@example.com
```

The helper configures HTTPS on the same port 8080 and a renewal deploy hook. After activation, use:

`https://203.0.113.10:8080`

Keep the Certbot renewal timer enabled and verify certificate renewal. If IP certificate issuance or automated renewal is not available in your environment, use a VPN or an appropriate certificate authority rather than exposing HTTP credentials.

## Backups and restore

Daily backup:

```bash
sudo /usr/local/sbin/ispbilling-backup
ls -lh /var/backups/ispbilling
```

Restore (destructive to the target database; do this only after a verified backup and planned maintenance):

```bash
sudo -u postgres dropdb ispbilling
sudo -u postgres createdb -O ispbilling ispbilling
sudo bash -c 'set -a; . /opt/isp-billing/.env; set +a; export PGPASSWORD="$DB_PASSWORD"; pg_restore -h 127.0.0.1 -U ispbilling -d ispbilling /var/backups/ispbilling/FILE.dump'
systemctl restart ispbilling
```

## Directories and services

- Application: `/opt/isp-billing`
- Environment file: `/opt/isp-billing/.env` (root-owned, mode 640)
- Systemd unit: `/etc/systemd/system/ispbilling.service`
- Backup files: `/var/backups/ispbilling`
- Install log: `/var/log/ispbilling-install.log`
- App log: `journalctl -u ispbilling`

## Next integration stages

1. Confirm the exact RouterOS version, active PPP profiles and current RADIUS setup.
2. Configure FreeRADIUS SQL module, add the CCR2116 as a NAS with a new shared secret, then test one lab PPPoE user.
3. Add RADIUS accounting and validate Start/Interim/Stop packets before moving subscribers.
4. Implement Paynet UWS v3.4 and Payme Merchant API with provider test credentials, callback authentication, idempotency, duplicate handling, transaction status, reversals/cancellations and statement reconciliation.
5. Test billing-cycle rules and suspension/reactivation in a lab before production rollout.

## Default roles

- `admin`: full management, staff, router and IP pool records, balance adjustments, billing runs and audit.
- `operator`: subscriber/service operations and permitted balance adjustments.
- `cashier`: view subscribers and accept manual cash/bank payments; no manual balance corrections.

Use the staff page to create individual accounts. Do not share the administrator login.
