#!/usr/bin/env bash
set -euo pipefail
ENV_FILE=/opt/isp-billing/.env
[ -r "$ENV_FILE" ] || { echo "Missing $ENV_FILE" >&2; exit 1; }
set -a
. "$ENV_FILE"
set +a
BACKUP_DIR=/var/backups/ispbilling
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
STAMP=$(date +%Y%m%d-%H%M%S)
export PGPASSWORD="${DB_PASSWORD:?DB_PASSWORD missing}"
pg_dump -h 127.0.0.1 -U ispbilling -d ispbilling -Fc > "$BACKUP_DIR/ispbilling-$STAMP.dump"
unset PGPASSWORD
find "$BACKUP_DIR" -type f -name 'ispbilling-*.dump' -mtime +14 -delete
sha256sum "$BACKUP_DIR/ispbilling-$STAMP.dump" > "$BACKUP_DIR/ispbilling-$STAMP.sha256"
echo "Backup created: $BACKUP_DIR/ispbilling-$STAMP.dump"
