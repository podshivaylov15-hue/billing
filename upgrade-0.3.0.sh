#!/usr/bin/env bash
# ISP Billing 0.2.x -> 0.3.0 upgrade. Run on the billing server as root from the unpacked directory:
#   sudo bash upgrade-0.3.0.sh
# Backs up first, applies additive SQL, installs code, configures FreeRADIUS (with check + rollback),
# installs worker/notice/reload units. Does NOT touch MikroTik. All automation stays OFF until
# switched on in the web UI. On a failed health check the previous application files are restored.
set -Eeuo pipefail

APP_DIR="/opt/isp-billing"
SRC="$(cd "$(dirname "$0")" && pwd)"
STAMP="$(date +%Y%m%d-%H%M%S)"
BK="/var/backups/ispbilling-upgrade"
FR="/etc/freeradius/3.0"
LOG="/var/log/ispbilling-upgrade.log"
exec > >(tee -a "$LOG") 2>&1
fail(){ echo "ERROR: $*" >&2; exit 1; }
trap 'echo "Upgrade stopped on line $LINENO. Log: $LOG" >&2' ERR

[ "$(id -u)" -eq 0 ] || fail "Run as root: sudo bash upgrade-0.3.0.sh"
[ -f "$APP_DIR/.env" ] || fail "$APP_DIR/.env not found: is 0.2.x installed?"
[ -f "$SRC/app/radius_sync.py" ] || fail "Run from the unpacked 0.3.0 directory"
command -v pg_dump >/dev/null && command -v psql >/dev/null || fail "postgresql-client required"
command -v systemctl >/dev/null || fail "systemd required"

set -a; . "$APP_DIR/.env"; set +a
[ -n "${DB_PASSWORD:-}" ] || fail "DB_PASSWORD missing in .env"
export PGPASSWORD="$DB_PASSWORD"
PSQL=(psql -h 127.0.0.1 -U ispbilling -d ispbilling -v ON_ERROR_STOP=1)
"${PSQL[@]}" -tAc "SELECT 1" >/dev/null || fail "Cannot connect to database ispbilling"

echo "============================================================"
echo " ISP Billing upgrade to 0.3.0"
echo " - backup of database and $APP_DIR -> $BK"
echo " - additive SQL migrations 001 and 002 (idempotent)"
echo " - application files replaced (your .env and venv are kept;"
echo "   local edits of app files are overwritten, they stay in the backup)"
echo " - FreeRADIUS configured and started (UDP 1812/1813: restrict to the router in your firewall)"
echo " - worker, debtor-notice page and reload units installed"
echo " - ALL automation stays OFF until enabled in the web UI"
echo "============================================================"
read -r -p "Continue? [y/N]: " OK
[[ "$OK" =~ ^[Yy]$ ]] || fail "Cancelled"

mkdir -p "$BK"; chmod 700 "$BK"
APPBK="$BK/app-before-0.3.0-$STAMP.tgz"
pg_dump -h 127.0.0.1 -U ispbilling -Fc ispbilling > "$BK/db-before-0.3.0-$STAMP.dump"
[ -s "$BK/db-before-0.3.0-$STAMP.dump" ] || fail "Database backup is empty"
tar -czf "$APPBK" -C /opt isp-billing --exclude='isp-billing/venv'
[ -d "$FR" ] && tar -czf "$BK/freeradius-$STAMP.tgz" -C /etc freeradius
echo "Backups: $BK ($STAMP)"

echo "Applying SQL migrations..."
"${PSQL[@]}" -f "$SRC/sql/001_financial_core_and_subscriber_profile.sql"
"${PSQL[@]}" -f "$SRC/sql/002_radius_automation.sql"

restore_app(){
  echo "ROLLBACK of application files..." >&2
  systemctl disable --now ispbilling-worker ispbilling-notice ispbilling-radius-reload.path 2>/dev/null || true
  tar -xzf "$APPBK" -C /opt
  install -m 644 "$APP_DIR/systemd/ispbilling.service" /etc/systemd/system/ispbilling.service 2>/dev/null || true
  systemctl daemon-reload; systemctl restart ispbilling || true
}

echo "Installing application files..."
for d in app static templates scripts sql docs systemd tests; do
  mkdir -p "$APP_DIR/$d"; cp -a "$SRC/$d/." "$APP_DIR/$d/"
done
cp -a "$SRC/CHANGELOG.md" "$SRC/README.md" "$SRC/requirements.txt" "$APP_DIR/"
rm -f "$APP_DIR/app/models.py.before-router-fix"
mkdir -p /var/lib/ispbilling; chown ispbilling:ispbilling /var/lib/ispbilling; chmod 750 /var/lib/ispbilling
chown -R root:ispbilling "$APP_DIR"
find "$APP_DIR" -path "$APP_DIR/venv" -prune -o -type d -exec chmod 750 {} \;
find "$APP_DIR" -path "$APP_DIR/venv" -prune -o -type f -exec chmod 640 {} \;
chmod 640 "$APP_DIR/.env"
"$APP_DIR/venv/bin/pip" install -q -r "$APP_DIR/requirements.txt"
"$APP_DIR/venv/bin/python" -m py_compile "$APP_DIR"/app/*.py "$APP_DIR"/scripts/*.py || { restore_app; fail "Python syntax check failed"; }

echo "Configuring FreeRADIUS..."
if ! command -v freeradius >/dev/null; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -qq && apt-get install -y --no-install-recommends freeradius freeradius-postgresql freeradius-utils
fi
[ -f "$FR/mods-config/sql/main/postgresql/queries.conf" ] || { restore_app; fail "freeradius-postgresql package missing"; }

fr_rollback(){
  echo "ROLLBACK of FreeRADIUS configuration..." >&2
  rm -f "$FR/sites-enabled/ispbilling" "$FR/mods-enabled/sql"
  [ -e "$FR/sites-available/default" ] && ln -sf ../sites-available/default "$FR/sites-enabled/default"
  systemctl stop freeradius 2>/dev/null || true
}
cat > "$FR/mods-available/sql" <<CONF
# Managed by ISP Billing 0.3.0 (original saved in $BK/freeradius-$STAMP.tgz)
sql {
	driver = "rlm_sql_postgresql"
	dialect = "postgresql"
	server = "127.0.0.1"
	port = 5432
	login = "ispbilling"
	password = "$DB_PASSWORD"
	radius_db = "ispbilling"
	acct_table1 = "radacct"
	acct_table2 = "radacct"
	postauth_table = "radpostauth"
	authcheck_table = "radcheck"
	groupcheck_table = "radgroupcheck"
	authreply_table = "radreply"
	groupreply_table = "radgroupreply"
	usergroup_table = "radusergroup"
	read_groups = yes
	read_profiles = no
	read_clients = yes
	client_table = "nas"
	group_attribute = "SQL-Group"
	delete_stale_sessions = yes
	sql_user_name = "%{User-Name}"
	pool {
		start = 5
		min = 4
		max = 32
		spare = 10
		uses = 0
		retry_delay = 30
		lifetime = 0
		idle_timeout = 60
	}
	\$INCLUDE \${modconfdir}/\${.:name}/main/\${dialect}/queries.conf
}
CONF
cat > "$FR/sites-available/ispbilling" <<'CONF'
# Managed by ISP Billing 0.3.0
server ispbilling {
	listen {
		type = auth
		ipaddr = *
		port = 1812
	}
	listen {
		type = acct
		ipaddr = *
		port = 1813
	}
	authorize {
		filter_username
		preprocess
		sql
		pap
		chap
		mschap
	}
	authenticate {
		Auth-Type PAP {
			pap
		}
		Auth-Type CHAP {
			chap
		}
		Auth-Type MS-CHAP {
			mschap
		}
		Auth-Type mschap {
			mschap
		}
	}
	preacct {
		preprocess
		acct_unique
	}
	accounting {
		sql
	}
	session {
	}
	post-auth {
		sql
		Post-Auth-Type REJECT {
			sql
		}
	}
}
CONF
chown root:freerad "$FR/mods-available/sql" "$FR/sites-available/ispbilling"; chmod 640 "$FR/mods-available/sql" "$FR/sites-available/ispbilling"
ln -sf ../mods-available/sql "$FR/mods-enabled/sql"
ln -sf ../sites-available/ispbilling "$FR/sites-enabled/ispbilling"
rm -f "$FR/sites-enabled/default"

# One NAS client per registered router (secret generated once; never shown in the UI)
"${PSQL[@]}" -tAc "SELECT DISTINCT nas_ip FROM routers WHERE enabled" | while read -r NAS_IP; do
  [ -n "$NAS_IP" ] || continue
  "${PSQL[@]}" -v nas="$NAS_IP" -v secret="$(openssl rand -hex 16)" <<'SQL'
INSERT INTO nas (nasname, shortname, type, secret, description)
SELECT :'nas', 'mikrotik', 'other', :'secret', 'ISP Billing router'
WHERE NOT EXISTS (SELECT 1 FROM nas WHERE nasname = :'nas');
SQL
done

if ! freeradius -CX > /tmp/freeradius-check.log 2>&1; then
  tail -25 /tmp/freeradius-check.log >&2; fr_rollback; restore_app
  fail "FreeRADIUS config check failed (log: /tmp/freeradius-check.log). Application files restored."
fi
systemctl enable freeradius >/dev/null 2>&1 || true
systemctl restart freeradius; sleep 2
systemctl is-active --quiet freeradius || { journalctl -u freeradius -n 30 --no-pager >&2; fr_rollback; restore_app; fail "freeradius did not start"; }

echo "Installing systemd units..."
for u in ispbilling.service ispbilling-worker.service ispbilling-notice.service ispbilling-radius-reload.service ispbilling-radius-reload.path; do
  install -o root -g root -m 644 "$APP_DIR/systemd/$u" "/etc/systemd/system/$u"
done
systemctl daemon-reload
systemctl restart ispbilling
systemctl enable --now ispbilling-worker ispbilling-notice ispbilling-radius-reload.path

sleep 3
URL="http://127.0.0.1:${APP_PORT:-8080}/health"
if ! curl -fsS "$URL" | grep -q '"0.3.0"'; then
  journalctl -u ispbilling -n 40 --no-pager >&2 || true
  restore_app; fail "Health check failed, application files restored"
fi
echo
echo "============================================================"
echo " UPGRADE TO 0.3.0 COMPLETED"
echo " Panel: http://${PUBLIC_IP:-<server-ip>}:${APP_PORT:-8080}  ->  RADIUS / Автоматика"
echo " Everything else (MikroTik setup, import, switches) is in the web UI."
echo " Backups: $BK  |  Rollback: scripts/rollback-0.3.0.sh $APPBK"
echo "============================================================"
