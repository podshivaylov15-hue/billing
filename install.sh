#!/usr/bin/env bash
set -Eeuo pipefail

APP_DIR="/opt/isp-billing"
PUBLIC_IP="146.158.15.254"
APP_PORT="8080"
LOG_FILE="/var/log/ispbilling-install.log"
exec > >(tee -a "$LOG_FILE") 2>&1

fail(){ echo "ERROR: $*" >&2; exit 1; }
trap 'echo "Installation failed on line $LINENO. Check $LOG_FILE" >&2' ERR

[ "$(id -u)" -eq 0 ] || fail "Run as root: sudo bash install.sh"
[ -f /etc/os-release ] || fail "/etc/os-release not found"
. /etc/os-release
[ "${ID:-}" = "ubuntu" ] || fail "This installer is prepared for Ubuntu Server. Detected: ${PRETTY_NAME:-unknown}"

if ! ip -o -4 addr show | grep -q " ${PUBLIC_IP}/"; then
  fail "IP $PUBLIC_IP is not assigned to this server. Configure the address before installing."
fi
if ss -ltn 2>/dev/null | awk '{print $4}' | grep -Eq "(^|:)${APP_PORT}$"; then
  fail "TCP port $APP_PORT is already in use. No files or services were changed."
fi
if ! command -v pg_lsclusters >/dev/null 2>&1 || ! pg_lsclusters | grep -q 'online'; then
  fail "No online local PostgreSQL cluster found. Existing databases will not be modified."
fi

printf '\n============================================================\n'
printf ' ISP BILLING INSTALLER 0.2.0\n'
printf ' Target: http://%s:%s\n' "$PUBLIC_IP" "$APP_PORT"
printf ' Database: separate PostgreSQL database ispbilling\n'
printf '============================================================\n\n'
printf 'This installer will NOT modify existing databases, Docker state,\n'
printf 'global PostgreSQL listen/HBA settings, MikroTik configuration, or UFW.\n'
printf 'FreeRADIUS will be installed but kept stopped until router integration.\n\n'

read -r -p "Continue installation? [y/N]: " CONFIRM
[[ "$CONFIRM" =~ ^[Yy]$ ]] || fail "Cancelled by administrator."

read -r -p "Administrator login [admin]: " ADMIN_USER
ADMIN_USER="${ADMIN_USER:-admin}"
[[ "$ADMIN_USER" =~ ^[A-Za-z0-9_.-]{3,64}$ ]] || fail "Use 3-64 characters: letters, digits, dot, underscore or hyphen."
DB_PASSWORD="$(openssl rand -hex 32)"
APP_SECRET="$(openssl rand -hex 48)"

export DEBIAN_FRONTEND=noninteractive
apt-get update
if ! apt-cache show freeradius-postgresql >/dev/null 2>&1; then
  apt-get install -y software-properties-common
  add-apt-repository -y universe
  apt-get update
fi
apt-get install -y --no-install-recommends \
  python3 python3-venv python3-dev build-essential libpq-dev \
  postgresql-client curl ca-certificates openssl \
  freeradius freeradius-postgresql freeradius-utils logrotate

# Create a dedicated service account; do not alter the postgres OS account.
if ! getent group ispbilling >/dev/null; then groupadd --system ispbilling; fi
if ! id ispbilling >/dev/null 2>&1; then
  useradd --system --gid ispbilling --home-dir /nonexistent --shell /usr/sbin/nologin ispbilling
fi

# Preserve any previous project directory rather than overwriting it.
if [ -e "$APP_DIR" ] && [ "$(find "$APP_DIR" -mindepth 1 -maxdepth 1 2>/dev/null | wc -l)" -gt 0 ]; then
  STAMP="$(date +%Y%m%d-%H%M%S)"
  mkdir -p /var/backups/ispbilling-installer
  tar -czf "/var/backups/ispbilling-installer/preinstall-$STAMP.tgz" -C /opt isp-billing
  echo "Previous $APP_DIR copied to /var/backups/ispbilling-installer/preinstall-$STAMP.tgz"
fi
mkdir -p "$APP_DIR" /var/backups/ispbilling
cp -a "$(cd "$(dirname "$0")" && pwd)/." "$APP_DIR/"

# Create a dedicated database role and database. Existing named database with another owner causes a safe stop.
ROLE_EXISTS="$(cd /tmp && sudo -u postgres psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='ispbilling'" | tr -d '[:space:]')"
if [ "$ROLE_EXISTS" != "1" ]; then
  (cd /tmp && sudo -u postgres psql -v ON_ERROR_STOP=1 -c "SET password_encryption='scram-sha-256'; CREATE ROLE ispbilling LOGIN PASSWORD '$DB_PASSWORD';")
else
  (cd /tmp && sudo -u postgres psql -v ON_ERROR_STOP=1 -c "SET password_encryption='scram-sha-256'; ALTER ROLE ispbilling WITH LOGIN PASSWORD '$DB_PASSWORD';")
fi
DB_EXISTS="$(cd /tmp && sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='ispbilling'" | tr -d '[:space:]')"
if [ "$DB_EXISTS" != "1" ]; then
  (cd /tmp && sudo -u postgres createdb -O ispbilling -E UTF8 ispbilling)
else
  DB_OWNER="$(cd /tmp && sudo -u postgres psql -tAc "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname='ispbilling'" | tr -d '[:space:]')"
  [ "$DB_OWNER" = "ispbilling" ] || fail "Database ispbilling already exists but is owned by $DB_OWNER. Refusing to change ownership."
fi

cat > "$APP_DIR/.env" <<ENV
APP_NAME="ISP Billing"
APP_ENV=production
APP_SECRET=$APP_SECRET
DATABASE_URL=postgresql+psycopg2://ispbilling:$DB_PASSWORD@127.0.0.1:5432/ispbilling
DB_PASSWORD=$DB_PASSWORD
COOKIE_SECURE=false
ENV

python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --upgrade 'pip<25.1' wheel
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt"

# Create the application's tables and standard RADIUS SQL tables in its own database.
set -a
. "$APP_DIR/.env"
set +a
export PYTHONDONTWRITEBYTECODE=1
cd "$APP_DIR"
"$APP_DIR/venv/bin/python" - <<'PY'
from app.database import Base, engine
from app import models
Base.metadata.create_all(bind=engine)
print("ISP Billing application schema created.")
PY
PGPASSWORD="$DB_PASSWORD" psql -h 127.0.0.1 -U ispbilling -d ispbilling -v ON_ERROR_STOP=1 -f "$APP_DIR/sql/radius_schema.sql"
unset PGPASSWORD

# Seed the initial administrator interactively; password is not written to .env or shell history.
ISP_ADMIN_USER="$ADMIN_USER" "$APP_DIR/venv/bin/python" "$APP_DIR/scripts/create_admin.py"

# Do not let a default FreeRADIUS package install unexpectedly begin accepting requests.
systemctl disable --now freeradius.service >/dev/null 2>&1 || true

# Application code and secrets are root-owned; runtime user has read/execute access only.
chown -R root:ispbilling "$APP_DIR"
find "$APP_DIR" -type d -exec chmod 750 {} \;
find "$APP_DIR" -type f -exec chmod 640 {} \;
chmod 750 "$APP_DIR/venv/bin/uvicorn" 2>/dev/null || true
find "$APP_DIR/venv/bin" -type f -exec chmod 750 {} \;
chmod 640 "$APP_DIR/.env"

install -o root -g root -m 750 "$APP_DIR/scripts/backup.sh" /usr/local/sbin/ispbilling-backup
install -o root -g root -m 750 "$APP_DIR/scripts/enable-ip-tls.sh" /usr/local/sbin/ispbilling-enable-ip-tls

install -o root -g root -m 644 "$APP_DIR/systemd/ispbilling.service" /etc/systemd/system/ispbilling.service
systemctl daemon-reload
systemctl enable --now ispbilling.service

# Daily encrypted-network-independent PostgreSQL custom-format backup; DB password is read from the protected env file.
cat > /etc/cron.d/ispbilling-backup <<'CRON'
15 2 * * * root /usr/local/sbin/ispbilling-backup >> /var/log/ispbilling-backup.log 2>&1
CRON
chmod 644 /etc/cron.d/ispbilling-backup

sleep 2
if curl -fsS "http://$PUBLIC_IP:$APP_PORT/health" >/tmp/ispbilling-health.json; then
  echo
  echo "============================================================"
  echo " INSTALLATION COMPLETED"
  echo " URL: http://$PUBLIC_IP:$APP_PORT"
  echo " Health: $(cat /tmp/ispbilling-health.json)"
  echo " Database: ispbilling (existing PostgreSQL cluster)"
  echo " FreeRADIUS: installed, stopped pending MikroTik configuration"
  echo " Backup: daily at 02:15, retention 14 days"
  echo " Log: $LOG_FILE"
  echo "============================================================"
else
  systemctl status ispbilling --no-pager -l || true
  journalctl -u ispbilling -n 80 --no-pager || true
  fail "Application did not answer health check. Inspect journalctl -u ispbilling."
fi

unset DB_PASSWORD APP_SECRET
