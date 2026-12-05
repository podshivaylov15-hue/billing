#!/usr/bin/env bash
# ISP Billing 0.11.2 — fresh installation on any Ubuntu/Debian server.
#   sudo bash install.sh
# Non-interactive variables (optional):
#   ISP_PUBLIC_IP=1.2.3.4  ISP_PORT=8080  ISP_ADMIN_USER=admin  ISP_YES=1
#   ISP_ADMIN_PASSWORD is NOT supported on purpose: the password is always typed in.
set -Eeuo pipefail

APP_DIR="/opt/isp-billing"
LOG_FILE="/var/log/ispbilling-install.log"
SRC="$(cd "$(dirname "$0")" && pwd)"
exec > >(tee -a "$LOG_FILE") 2>&1

fail(){ echo "ERROR: $*" >&2; exit 1; }
trap 'echo "Installation failed on line $LINENO. Check $LOG_FILE" >&2' ERR
TTY=/dev/stdin; if ( : </dev/tty ) 2>/dev/null; then TTY=/dev/tty; fi
ask(){ # ask "prompt" default -> REPLY
  local p="$1" d="${2:-}"
  if [ -n "${ISP_YES:-}" ]; then REPLY="$d"; return; fi
  read -r -p "$p" REPLY <"$TTY" || REPLY=""
  REPLY="${REPLY:-$d}"
}

[ "$(id -u)" -eq 0 ] || fail "Run as root: sudo bash install.sh"
[ -f /etc/os-release ] || fail "/etc/os-release not found"
. /etc/os-release
case "${ID:-}" in ubuntu|debian) ;; *) fail "Supported: Ubuntu / Debian. Detected: ${PRETTY_NAME:-unknown}";; esac
command -v systemctl >/dev/null || fail "systemd required"
[ -f "$SRC/app/main.py" ] || fail "Run from the unpacked project directory"
if [ -f "$APP_DIR/.env" ]; then
  fail "ISP Billing is already installed in $APP_DIR. Use: sudo bash upgrade-0.11.2.sh"
fi

# --- Server address (auto-detected, can be changed) ---------------------------------------
DETECTED_IP="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<NF;i++) if($i=="src"){print $(i+1); exit}}' || true)"
[ -n "$DETECTED_IP" ] || DETECTED_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
DETECTED_IP="${DETECTED_IP:-127.0.0.1}"

printf '\n============================================================\n'
printf ' ISP BILLING 0.11.2 INSTALLER\n'
printf '============================================================\n'
ask "Server IP address for the web panel and RADIUS [${ISP_PUBLIC_IP:-$DETECTED_IP}]: " "${ISP_PUBLIC_IP:-$DETECTED_IP}"
PUBLIC_IP="$REPLY"
[[ "$PUBLIC_IP" =~ ^[A-Za-z0-9.:-]+$ ]] || fail "Invalid address: $PUBLIC_IP"
ask "Web panel port [${ISP_PORT:-8080}]: " "${ISP_PORT:-8080}"
APP_PORT="$REPLY"
[[ "$APP_PORT" =~ ^[0-9]{2,5}$ ]] && [ "$APP_PORT" -ge 1 ] && [ "$APP_PORT" -le 65535 ] || fail "Invalid port: $APP_PORT"

# Listen on the address if it is assigned to this host, otherwise (NAT / cloud) on all interfaces.
if ip -o addr show 2>/dev/null | grep -F " ${PUBLIC_IP}/" >/dev/null; then LISTEN_IP="$PUBLIC_IP"; else LISTEN_IP="0.0.0.0"; fi
APP_HOST="0.0.0.0"

if ss -ltn 2>/dev/null | awk '{print $4}' | grep -E "(^|:)${APP_PORT}$" >/dev/null; then
  fail "TCP port $APP_PORT is already in use. Choose another port (ISP_PORT=...)."
fi

printf '\n Panel:     http://%s:%s\n' "$PUBLIC_IP" "$APP_PORT"
printf ' Database:  separate PostgreSQL database "ispbilling" (other databases are not touched)\n'
printf ' Installs:  python3, PostgreSQL (if missing), FreeRADIUS, systemd services\n'
printf ' MikroTik and firewall are NOT changed. All automation stays OFF until enabled in the web UI.\n\n'
ask "Continue installation? [y/N]: " "${ISP_YES:+y}"
[[ "$REPLY" =~ ^[Yy]$ ]] || fail "Cancelled by administrator."

ask "Administrator login [${ISP_ADMIN_USER:-admin}]: " "${ISP_ADMIN_USER:-admin}"
ADMIN_USER="$REPLY"
[[ "$ADMIN_USER" =~ ^[A-Za-z0-9_.-]{3,64}$ ]] || fail "Use 3-64 characters: letters, digits, dot, underscore or hyphen."

# --- Packages ---------------------------------------------------------------------------
export DEBIAN_FRONTEND=noninteractive
apt-get update
if ! apt-cache show freeradius-postgresql >/dev/null 2>&1 && [ "${ID}" = "ubuntu" ]; then
  apt-get install -y software-properties-common
  add-apt-repository -y universe
  apt-get update
fi
apt-get install -y --no-install-recommends \
  python3 python3-venv python3-dev build-essential libpq-dev \
  postgresql-client curl ca-certificates openssl iproute2 \
  freeradius freeradius-postgresql freeradius-utils logrotate

if ! command -v pg_lsclusters >/dev/null 2>&1 || ! pg_lsclusters 2>/dev/null | grep 'online' >/dev/null; then
  echo "No running local PostgreSQL found: installing PostgreSQL server"
  apt-get install -y postgresql
  systemctl enable --now postgresql
  sleep 3
  pg_lsclusters | grep 'online' >/dev/null || fail "PostgreSQL did not start"
fi
PG_PORT="$(pg_lsclusters -h 2>/dev/null | awk '$4=="online"{print $3; exit}')"
PG_PORT="${PG_PORT:-5432}"

DB_PASSWORD="$(openssl rand -hex 32)"
APP_SECRET="$(openssl rand -hex 48)"

# --- Service account and files ----------------------------------------------------------
getent group ispbilling >/dev/null || groupadd --system ispbilling
id ispbilling >/dev/null 2>&1 || useradd --system --gid ispbilling --home-dir /nonexistent --shell /usr/sbin/nologin ispbilling

if [ -e "$APP_DIR" ] && [ "$(find "$APP_DIR" -mindepth 1 -maxdepth 1 2>/dev/null | wc -l)" -gt 0 ]; then
  STAMP="$(date +%Y%m%d-%H%M%S)"
  mkdir -p /var/backups/ispbilling-installer
  tar -czf "/var/backups/ispbilling-installer/preinstall-$STAMP.tgz" -C /opt isp-billing
  echo "Previous $APP_DIR copied to /var/backups/ispbilling-installer/preinstall-$STAMP.tgz"
fi
mkdir -p "$APP_DIR" /var/backups/ispbilling
cp -a "$SRC/." "$APP_DIR/"
rm -rf "$APP_DIR/.git"

# --- Database ---------------------------------------------------------------------------
PSQL_SU=(sudo -u postgres psql -p "$PG_PORT" -v ON_ERROR_STOP=1)
ROLE_EXISTS="$(cd /tmp && "${PSQL_SU[@]}" -tAc "SELECT 1 FROM pg_roles WHERE rolname='ispbilling'" | tr -d '[:space:]')"
if [ "$ROLE_EXISTS" != "1" ]; then
  (cd /tmp && "${PSQL_SU[@]}" -c "SET password_encryption='scram-sha-256'; CREATE ROLE ispbilling LOGIN PASSWORD '$DB_PASSWORD';")
else
  (cd /tmp && "${PSQL_SU[@]}" -c "SET password_encryption='scram-sha-256'; ALTER ROLE ispbilling WITH LOGIN PASSWORD '$DB_PASSWORD';")
fi
DB_EXISTS="$(cd /tmp && "${PSQL_SU[@]}" -tAc "SELECT 1 FROM pg_database WHERE datname='ispbilling'" | tr -d '[:space:]')"
if [ "$DB_EXISTS" != "1" ]; then
  (cd /tmp && sudo -u postgres createdb -p "$PG_PORT" -O ispbilling -E UTF8 -T template0 ispbilling)
else
  DB_OWNER="$(cd /tmp && "${PSQL_SU[@]}" -tAc "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname='ispbilling'" | tr -d '[:space:]')"
  [ "$DB_OWNER" = "ispbilling" ] || fail "Database ispbilling already exists but is owned by $DB_OWNER. Refusing to change ownership."
fi

cat > "$APP_DIR/.env" <<ENV
APP_NAME="ISP Billing"
APP_ENV=production
APP_SECRET=$APP_SECRET
DATABASE_URL=postgresql+psycopg2://ispbilling:$DB_PASSWORD@127.0.0.1:$PG_PORT/ispbilling
DB_PASSWORD=$DB_PASSWORD
DB_PORT=$PG_PORT
PGPORT=$PG_PORT
COOKIE_SECURE=false
PUBLIC_IP=$PUBLIC_IP
APP_HOST=$APP_HOST
APP_PORT=$APP_PORT
PUBLIC_URL=http://$PUBLIC_IP:$APP_PORT
BILLING_HOST=$PUBLIC_IP
NOTICE_LISTEN=$LISTEN_IP
DNS_LISTEN=$LISTEN_IP
STUB_IP=$PUBLIC_IP
ENV

python3 -m venv "$APP_DIR/venv"
"$APP_DIR/venv/bin/pip" install --upgrade 'pip<25.1' wheel
"$APP_DIR/venv/bin/pip" install -r "$APP_DIR/requirements.txt"

set -a; . "$APP_DIR/.env"; set +a
export PYTHONDONTWRITEBYTECODE=1
cd "$APP_DIR"
"$APP_DIR/venv/bin/python" - <<'PY'
from app.database import Base, engine
from app import models
Base.metadata.create_all(bind=engine)
print("ISP Billing application schema created.")
PY
export PGPASSWORD="$DB_PASSWORD"
PSQL=(psql -h 127.0.0.1 -p "$PG_PORT" -U ispbilling -d ispbilling -v ON_ERROR_STOP=1)
"${PSQL[@]}" -f "$APP_DIR/sql/radius_schema.sql"
for f in "$APP_DIR"/sql/0*.sql; do echo "Applying $(basename "$f")"; "${PSQL[@]}" -f "$f"; done
echo "UPDATE radius_settings SET radius_server_ip = :'ip' WHERE id = 1;" | "${PSQL[@]}" -v ip="$PUBLIC_IP"

# Initial administrator: password typed interactively, never stored in .env or shell history.
ISP_ADMIN_USER="$ADMIN_USER" "$APP_DIR/venv/bin/python" "$APP_DIR/scripts/create_admin.py" <"$TTY"

# --- Permissions ------------------------------------------------------------------------
mkdir -p /var/lib/ispbilling/backups
chown -R ispbilling:ispbilling /var/lib/ispbilling; chmod 750 /var/lib/ispbilling; chmod 700 /var/lib/ispbilling/backups
chown -R root:ispbilling "$APP_DIR"
find "$APP_DIR" -path "$APP_DIR/venv" -prune -o -type d -exec chmod 750 {} \;
find "$APP_DIR" -path "$APP_DIR/venv" -prune -o -type f -exec chmod 640 {} \;
find "$APP_DIR/venv/bin" -type f -exec chmod 750 {} \;
chmod 640 "$APP_DIR/.env"

install -o root -g root -m 750 "$APP_DIR/scripts/backup.sh" /usr/local/sbin/ispbilling-backup
install -o root -g root -m 750 "$APP_DIR/scripts/enable-ip-tls.sh" /usr/local/sbin/ispbilling-enable-ip-tls

# --- FreeRADIUS (SQL module + ispbilling site); stays harmless until a router is registered ---
if ! bash "$APP_DIR/scripts/setup-freeradius.sh"; then
  echo "WARNING: FreeRADIUS was not configured (see /tmp/freeradius-check.log). The web panel works; re-run later:" >&2
  echo "         sudo bash $APP_DIR/scripts/setup-freeradius.sh" >&2
fi
unset PGPASSWORD

# --- systemd ----------------------------------------------------------------------------
for u in ispbilling.service ispbilling-worker.service ispbilling-notice.service ispbilling-dns.service \
         ispbilling-radius-reload.service ispbilling-radius-reload.path; do
  install -o root -g root -m 644 "$APP_DIR/systemd/$u" "/etc/systemd/system/$u"
done
systemctl daemon-reload
systemctl enable --now ispbilling.service
systemctl enable --now ispbilling-worker ispbilling-notice ispbilling-dns ispbilling-radius-reload.path || \
  echo "WARNING: an auxiliary service did not start (journalctl -u ispbilling-worker / -notice / -dns)" >&2

cat > /etc/cron.d/ispbilling-backup <<'CRON'
15 2 * * * root /usr/local/sbin/ispbilling-backup >> /var/log/ispbilling-backup.log 2>&1
CRON
chmod 644 /etc/cron.d/ispbilling-backup

sleep 3
if curl -fsS "http://127.0.0.1:$APP_PORT/health" >/tmp/ispbilling-health.json; then
  echo
  echo "============================================================"
  echo " INSTALLATION COMPLETED"
  echo " URL: http://$PUBLIC_IP:$APP_PORT   (login: $ADMIN_USER)"
  echo " Health: $(cat /tmp/ispbilling-health.json)"
  echo " Database: ispbilling (PostgreSQL, port $PG_PORT)"
  echo " Settings: $APP_DIR/.env"
  echo " Backup: daily at 02:15 (/usr/local/sbin/ispbilling-backup)"
  echo " Firewall: open TCP $APP_PORT for staff; UDP 1812/1813 only for your routers."
  echo " Log: $LOG_FILE"
  echo "============================================================"
else
  systemctl status ispbilling --no-pager -l || true
  journalctl -u ispbilling -n 80 --no-pager || true
  fail "Application did not answer health check. Inspect journalctl -u ispbilling."
fi

unset DB_PASSWORD APP_SECRET
