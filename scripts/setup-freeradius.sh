#!/usr/bin/env bash
# Configure FreeRADIUS 3 for ISP Billing 0.11.2 (SQL module + "ispbilling" site with MS-CHAP and
# silent mode for unknown logins). Idempotent; validated with freeradius -CX; previous configuration
# is restored automatically on failure. Run as root:  sudo bash scripts/setup-freeradius.sh
set -Eeuo pipefail
APP_DIR="/opt/isp-billing"
FR="/etc/freeradius/3.0"
STAMP="$(date +%Y%m%d-%H%M%S)"
BK="/var/backups/ispbilling-upgrade"
fail(){ echo "ERROR: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || fail "Run as root"
[ -f "$APP_DIR/.env" ] || fail "$APP_DIR/.env not found"
set -a; . "$APP_DIR/.env"; set +a
[ -n "${DB_PASSWORD:-}" ] || fail "DB_PASSWORD missing in .env"
PG_PORT="${DB_PORT:-${PGPORT:-5432}}"
command -v freeradius >/dev/null || fail "freeradius is not installed"
[ -f "$FR/mods-config/sql/main/postgresql/queries.conf" ] || fail "freeradius-postgresql package missing"

mkdir -p "$BK"; chmod 700 "$BK"
tar -czf "$BK/freeradius-$STAMP.tgz" -C /etc freeradius
restore(){
  echo "Restoring previous FreeRADIUS configuration..." >&2
  rm -rf /etc/freeradius; tar -xzf "$BK/freeradius-$STAMP.tgz" -C /etc
  systemctl stop freeradius 2>/dev/null || true
}

cat > "$FR/mods-available/sql" <<CONF
# Managed by ISP Billing (previous config saved in $BK/freeradius-$STAMP.tgz)
sql {
	driver = "rlm_sql_postgresql"
	dialect = "postgresql"
	server = "127.0.0.1"
	port = $PG_PORT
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
# Managed by ISP Billing 0.11.2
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
		if (notfound) {
			if ("%{sql:SELECT silent_unknown::int FROM radius_settings WHERE id=1}" == "1") {
				update control {
					&Response-Packet-Type := Do-Not-Respond
				}
			}
		}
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
			if (!&control:Response-Packet-Type) {
				sql
			}
		}
	}
}
CONF
chown root:freerad "$FR/mods-available/sql" "$FR/sites-available/ispbilling"
chmod 640 "$FR/mods-available/sql" "$FR/sites-available/ispbilling"
ln -sf ../mods-available/sql "$FR/mods-enabled/sql"
ln -sf ../sites-available/ispbilling "$FR/sites-enabled/ispbilling"
rm -f "$FR/sites-enabled/default"

if ! freeradius -CX > /tmp/freeradius-check.log 2>&1; then
  tail -25 /tmp/freeradius-check.log >&2; restore
  fail "FreeRADIUS config check failed (log: /tmp/freeradius-check.log)"
fi
systemctl enable freeradius >/dev/null 2>&1 || true
systemctl restart freeradius; sleep 2
if ! systemctl is-active --quiet freeradius; then
  journalctl -u freeradius -n 30 --no-pager >&2 || true; restore; fail "freeradius did not start"
fi
echo "FreeRADIUS configured (UDP 1812/1813). Restrict these ports to your routers in the firewall."
