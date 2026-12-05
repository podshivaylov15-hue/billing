#!/usr/bin/env bash
set -euo pipefail
set -a; . /opt/isp-billing/.env; set +a
IP_ADDR="${PUBLIC_IP:?PUBLIC_IP missing in /opt/isp-billing/.env}"
PORT="${APP_PORT:-8080}"; HOST="${APP_HOST:-0.0.0.0}"
EMAIL="${1:-}"
if [ "$(id -u)" -ne 0 ]; then echo "Run as root" >&2; exit 1; fi
if [ -z "$EMAIL" ]; then echo "Usage: $0 admin@example.com" >&2; exit 1; fi
if ! command -v certbot >/dev/null 2>&1; then echo "Certbot not found. Install Certbot >= 5.4 with IP certificate support." >&2; exit 1; fi
if command -v snap >/dev/null 2>&1; then snap refresh certbot >/dev/null 2>&1 || true; fi
VER=$(certbot --version 2>&1 | grep -oE '[0-9]+\.[0-9]+(\.[0-9]+)?' | head -1 || true)
if [ -z "$VER" ] || [ "$(printf '%s\n' 5.4 "$VER" | sort -V | head -1)" != "5.4" ]; then
  echo "Certbot >= 5.4 is required for IP address certificates; found ${VER:-unknown}." >&2; exit 1
fi
if ss -ltn | grep -qE 'LISTEN +[^ ]+ +[^ ]*:80[[:space:]]'; then
  echo "Port 80 is busy. Stop the service on port 80 before certificate issuance." >&2; exit 1
fi
certbot certonly --standalone --preferred-profile shortlived --ip-address "$IP_ADDR" \
  --email "$EMAIL" --agree-tos --non-interactive --keep-until-expiring
CERT="/etc/letsencrypt/live/$IP_ADDR/fullchain.pem"
KEY="/etc/letsencrypt/live/$IP_ADDR/privkey.pem"
[ -r "$CERT" ] && [ -r "$KEY" ] || { echo "Certificate files not found" >&2; exit 1; }
mkdir -p /etc/systemd/system/ispbilling.service.d
cat > /etc/systemd/system/ispbilling.service.d/tls.conf <<UNIT
[Service]
ExecStart=
ExecStart=/opt/isp-billing/venv/bin/uvicorn app.main:app --host $HOST --port $PORT --workers 2 --ssl-certfile=$CERT --ssl-keyfile=$KEY
UNIT
mkdir -p /etc/letsencrypt/renewal-hooks/deploy
cat > /etc/letsencrypt/renewal-hooks/deploy/ispbilling-reload.sh <<'HOOK'
#!/bin/sh
systemctl restart ispbilling.service
HOOK
chmod 700 /etc/letsencrypt/renewal-hooks/deploy/ispbilling-reload.sh
sed -i 's/^COOKIE_SECURE=.*/COOKIE_SECURE=true/' /opt/isp-billing/.env
chmod 640 /opt/isp-billing/.env
systemctl daemon-reload
systemctl restart ispbilling
systemctl enable --now snap.certbot.renew.timer >/dev/null 2>&1 || true
systemctl enable --now certbot.timer >/dev/null 2>&1 || true
printf '\nTLS enabled. Open https://%s:%s\nCertificate lifetime is about 160 hours; automatic renewal must remain enabled.\n' "$IP_ADDR" "$PORT"
