#!/usr/bin/env bash
# ISP Billing 0.3.x-0.5.x -> 0.6.0 (adds NAS settings with RADIUS secret in the web UI; includes everything from 0.4.0/0.5.0). Run as root from the unpacked directory:
#   sudo bash upgrade-0.6.0.sh
# Backs up DB and app, applies additive SQL 003, replaces application files, restarts. Does not touch
# FreeRADIUS, MikroTik, .env or venv. Gateways stay OFF until enabled in the web UI.
set -Eeuo pipefail
APP_DIR="/opt/isp-billing"; SRC="$(cd "$(dirname "$0")" && pwd)"; STAMP="$(date +%Y%m%d-%H%M%S)"
BK="/var/backups/ispbilling-upgrade"; LOG="/var/log/ispbilling-upgrade.log"
exec > >(tee -a "$LOG") 2>&1
fail(){ echo "ERROR: $*" >&2; exit 1; }
trap 'echo "Upgrade stopped on line $LINENO. Log: $LOG" >&2' ERR
[ "$(id -u)" -eq 0 ] || fail "Run as root: sudo bash upgrade-0.6.0.sh"
[ -f "$APP_DIR/.env" ] || fail "$APP_DIR/.env not found"
[ -f "$SRC/app/payments_gateway.py" ] || fail "Run from the unpacked 0.6.0 directory"
[ -f "$APP_DIR/app/radius_sync.py" ] || fail "0.3.0 is not installed: run upgrade-0.3.0.sh first"
set -a; . "$APP_DIR/.env"; set +a
[ -n "${DB_PASSWORD:-}" ] || fail "DB_PASSWORD missing in .env"
export PGPASSWORD="$DB_PASSWORD"
PSQL=(psql -h 127.0.0.1 -U ispbilling -d ispbilling -v ON_ERROR_STOP=1)
"${PSQL[@]}" -tAc "SELECT 1" >/dev/null || fail "Cannot connect to database ispbilling"
read -r -p "Upgrade to 0.6.0 (backup first)? [y/N]: " OK; [[ "$OK" =~ ^[Yy]$ ]] || fail "Cancelled"
mkdir -p "$BK"; chmod 700 "$BK"
APPBK="$BK/app-before-0.6.0-$STAMP.tgz"
pg_dump -h 127.0.0.1 -U ispbilling -Fc ispbilling > "$BK/db-before-0.6.0-$STAMP.dump"
[ -s "$BK/db-before-0.6.0-$STAMP.dump" ] || fail "Database backup is empty"
tar -czf "$APPBK" --exclude='isp-billing/venv' -C /opt isp-billing
echo "Backups: $BK ($STAMP)"
"${PSQL[@]}" -f "$SRC/sql/003_payments.sql"
"${PSQL[@]}" -f "$SRC/sql/004_subscriber_cards_company.sql"
"${PSQL[@]}" -f "$SRC/sql/005_nas_settings.sql"
restore_app(){ echo "ROLLBACK of application files..." >&2; tar -xzf "$APPBK" -C /opt; systemctl restart ispbilling || true; }
for d in app static templates scripts sql docs systemd tests; do mkdir -p "$APP_DIR/$d"; cp -a "$SRC/$d/." "$APP_DIR/$d/"; done
cp -a "$SRC/CHANGELOG.md" "$SRC/README.md" "$SRC/requirements.txt" "$APP_DIR/"
chown -R root:ispbilling "$APP_DIR"
find "$APP_DIR" -path "$APP_DIR/venv" -prune -o -type d -exec chmod 750 {} \;
find "$APP_DIR" -path "$APP_DIR/venv" -prune -o -type f -exec chmod 640 {} \;
chmod 640 "$APP_DIR/.env"
"$APP_DIR/venv/bin/python" -m py_compile "$APP_DIR"/app/*.py || { restore_app; fail "Python syntax check failed"; }
systemctl restart ispbilling ispbilling-worker
HOST="$(grep -oP -- '--host \K\S+' /etc/systemd/system/ispbilling.service 2>/dev/null || true)"; HOST="${HOST:-127.0.0.1}"
mkdir -p /var/lib/ispbilling/backups; chown -R ispbilling:ispbilling /var/lib/ispbilling; chmod 700 /var/lib/ispbilling/backups
sleep 3
if ! curl -fsS "http://${HOST}:8080/health" | grep -q '"0.6.0"'; then
  journalctl -u ispbilling -n 40 --no-pager >&2 || true; restore_app; fail "Health check failed, files restored"
fi
echo "UPGRADE TO 0.6.0 COMPLETED. Panel: Ctrl+F5, then «Обзор» (готовность), «Платёжные системы», «Настройки». Rollback: tar -xzf $APPBK -C /opt && systemctl restart ispbilling"
