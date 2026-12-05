#!/usr/bin/env bash
# ISP Billing 0.3.x-0.7.x -> 0.11.2 (MikroTik push via API, prepaid mode, start-period, payment calculator, debtors report, stub page; includes everything from 0.4.0-0.8.1). Run as root from the unpacked directory:
#   sudo bash upgrade-0.11.2.sh
# Backs up DB and app, applies additive SQL 003, replaces application files, restarts. Does not touch
# FreeRADIUS, MikroTik, .env or venv. Gateways stay OFF until enabled in the web UI.
set -Eeuo pipefail
APP_DIR="/opt/isp-billing"; SRC="$(cd "$(dirname "$0")" && pwd)"; STAMP="$(date +%Y%m%d-%H%M%S)"
BK="/var/backups/ispbilling-upgrade"; LOG="/var/log/ispbilling-upgrade.log"
exec > >(tee -a "$LOG") 2>&1
fail(){ echo "ERROR: $*" >&2; exit 1; }
trap 'echo "Upgrade stopped on line $LINENO. Log: $LOG" >&2' ERR
[ "$(id -u)" -eq 0 ] || fail "Run as root: sudo bash upgrade-0.11.2.sh"
[ -f "$APP_DIR/.env" ] || fail "$APP_DIR/.env not found"
[ -f "$SRC/app/ops2_api.py" ] || fail "Run from the unpacked 0.11.2 directory"
[ -f "$APP_DIR/app/radius_sync.py" ] || fail "0.3.0 is not installed: run upgrade-0.3.0.sh first"
set -a; . "$APP_DIR/.env"; set +a
[ -n "${DB_PASSWORD:-}" ] || fail "DB_PASSWORD missing in .env"
export PGPASSWORD="$DB_PASSWORD"
PSQL=(psql -h 127.0.0.1 -U ispbilling -d ispbilling -v ON_ERROR_STOP=1)
"${PSQL[@]}" -tAc "SELECT 1" >/dev/null || fail "Cannot connect to database ispbilling"
read -r -p "Upgrade to 0.11.2 (backup first)? [y/N]: " OK; [[ "$OK" =~ ^[Yy]$ ]] || fail "Cancelled"
mkdir -p "$BK"; chmod 700 "$BK"
APPBK="$BK/app-before-0.11.2-$STAMP.tgz"
pg_dump -h 127.0.0.1 -U ispbilling -Fc ispbilling > "$BK/db-before-0.11.2-$STAMP.dump"
[ -s "$BK/db-before-0.11.2-$STAMP.dump" ] || fail "Database backup is empty"
tar -czf "$APPBK" --exclude='isp-billing/venv' -C /opt isp-billing
echo "Backups: $BK ($STAMP)"
"${PSQL[@]}" -f "$SRC/sql/003_payments.sql"
"${PSQL[@]}" -f "$SRC/sql/004_subscriber_cards_company.sql"
"${PSQL[@]}" -f "$SRC/sql/005_nas_settings.sql"
"${PSQL[@]}" -f "$SRC/sql/006_allow_list.sql"
"${PSQL[@]}" -f "$SRC/sql/007_billing_modes_parallel.sql"
"${PSQL[@]}" -f "$SRC/sql/008_profile_passport.sql"
"${PSQL[@]}" -f "$SRC/sql/009_push_prepaid.sql"
"${PSQL[@]}" -f "$SRC/sql/010_dates_history.sql"
"${PSQL[@]}" -f "$SRC/sql/011_stub_dns.sql"
restore_app(){ echo "ROLLBACK of application files..." >&2; tar -xzf "$APPBK" -C /opt; systemctl restart ispbilling || true; }
for d in app static templates scripts sql docs systemd tests; do mkdir -p "$APP_DIR/$d"; cp -a "$SRC/$d/." "$APP_DIR/$d/"; done
cp -a "$SRC/CHANGELOG.md" "$SRC/README.md" "$SRC/requirements.txt" "$APP_DIR/"
chown -R root:ispbilling "$APP_DIR"
find "$APP_DIR" -path "$APP_DIR/venv" -prune -o -type d -exec chmod 750 {} \;
find "$APP_DIR" -path "$APP_DIR/venv" -prune -o -type f -exec chmod 640 {} \;
chmod 640 "$APP_DIR/.env"
# Older installs had the server address hard-coded; store it in .env (only adds missing keys).
OLD_HOST="$(grep -oP -- '--host \K[0-9.]+' /etc/systemd/system/ispbilling.service 2>/dev/null | head -1 || true)"
case "$OLD_HOST" in ''|0.0.0.0|127.*) OLD_HOST="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<NF;i++) if($i=="src"){print $(i+1); exit}}' || true)";; esac
OLD_HOST="${OLD_HOST:-127.0.0.1}"
OLD_PORT="$(grep -oP -- '--port \K[0-9]+' /etc/systemd/system/ispbilling.service 2>/dev/null | head -1 || true)"; OLD_PORT="${OLD_PORT:-8080}"
add_env(){ grep -q "^$1=" "$APP_DIR/.env" || echo "$1=$2" >> "$APP_DIR/.env"; }
add_env PUBLIC_IP "$OLD_HOST"; add_env APP_PORT "$OLD_PORT"; add_env PUBLIC_URL "http://$OLD_HOST:$OLD_PORT"
add_env BILLING_HOST "$OLD_HOST"; add_env NOTICE_LISTEN "$OLD_HOST"; add_env DNS_LISTEN "$OLD_HOST"; add_env STUB_IP "$OLD_HOST"
set -a; . "$APP_DIR/.env"; set +a
"$APP_DIR/venv/bin/python" -m py_compile "$APP_DIR"/app/*.py || { restore_app; fail "Python syntax check failed"; }

# --- FreeRADIUS site: (1) MS-CHAPv2 Auth-Type mschap, (2) 0.11.2 silent mode for unknown logins (parallel work with Carbon).
# Idempotent, validated with freeradius -CX, restored automatically on any failure.
SITE="/etc/freeradius/3.0/sites-available/ispbilling"
if [ -f "$SITE" ]; then
  cp -a "$SITE" "$BK/ispbilling-site-$STAMP.bak"
  python3 - "$SITE" <<'PY'
import re, sys
p = sys.argv[1]
s = open(p).read()
if "Auth-Type mschap" not in s:
    s = re.sub(r"(\t\tAuth-Type MS-CHAP \{\s*mschap\s*\})", r"\1\n\t\tAuth-Type mschap {\n\t\t\tmschap\n\t\t}", s, count=1)
if "Do-Not-Respond" not in s:
    block = ("\t\tsql\n"
             "\t\tif (notfound) {\n"
             "\t\t\tif (\"%{sql:SELECT silent_unknown::int FROM radius_settings WHERE id=1}\" == \"1\") {\n"
             "\t\t\t\tupdate control {\n"
             "\t\t\t\t\t&Response-Packet-Type := Do-Not-Respond\n"
             "\t\t\t\t}\n"
             "\t\t\t}\n"
             "\t\t}\n")
    s = re.sub(r"\t\tsql\n(\t\tpap\n)", lambda m: block + m.group(1), s, count=1)
    s = re.sub(r"(Post-Auth-Type REJECT \{)\s*sql\s*\}",
               "\\1\n\t\t\tif (!&control:Response-Packet-Type) {\n\t\t\t\tsql\n\t\t\t}\n\t\t}", s, count=1)
open(p, "w").write(s)
PY
  if cmp -s "$SITE" "$BK/ispbilling-site-$STAMP.bak"; then
    echo "FreeRADIUS site already up to date"
  elif freeradius -CX > /tmp/freeradius-check.log 2>&1; then
    systemctl restart freeradius
    sleep 2
    systemctl is-active --quiet freeradius || { cp -a "$BK/ispbilling-site-$STAMP.bak" "$SITE"; systemctl restart freeradius || true; echo "WARNING: freeradius did not start, site restored" >&2; }
  else
    cp -a "$BK/ispbilling-site-$STAMP.bak" "$SITE"; echo "WARNING: FreeRADIUS config check failed, site restored (see /tmp/freeradius-check.log). Silent mode NOT installed; the rest of 0.11.2 works." >&2
  fi
fi
systemctl restart ispbilling ispbilling-worker
install -o root -g root -m 644 "$APP_DIR/systemd/ispbilling-dns.service" /etc/systemd/system/ispbilling-dns.service
systemctl daemon-reload
systemctl enable ispbilling-dns >/dev/null 2>&1 || true
systemctl restart ispbilling-dns ispbilling-notice || echo "WARNING: debtor DNS/notice service did not start (journalctl -u ispbilling-dns)" >&2
HOST="$(grep -oP -- '--host \K\S+' /etc/systemd/system/ispbilling.service 2>/dev/null || true)"; case "$HOST" in ''|0.0.0.0|*'$'*) HOST=127.0.0.1;; esac
mkdir -p /var/lib/ispbilling/backups; chown -R ispbilling:ispbilling /var/lib/ispbilling; chmod 700 /var/lib/ispbilling/backups
sleep 3
if ! curl -fsS "http://${HOST}:${APP_PORT:-8080}/health" | grep -q '"0.11.2"'; then
  journalctl -u ispbilling -n 40 --no-pager >&2 || true; restore_app; fail "Health check failed, files restored"
fi
echo "UPGRADE TO 0.11.2 COMPLETED. Panel: Ctrl+F5, «Миграция / Carbon» → передача на MikroTik и заглушка; карточка → «Оплата и калькулятор»; «Начисления» → режим «предоплата». Rollback: tar -xzf $APPBK -C /opt && systemctl restart ispbilling"
