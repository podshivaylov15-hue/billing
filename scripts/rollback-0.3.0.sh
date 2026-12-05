#!/usr/bin/env bash
# Roll back application files to the state saved by upgrade-0.3.0.sh. Database tables stay (additive, harmless).
set -Eeuo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run as root" >&2; exit 1; }
[ $# -eq 1 ] && [ -s "$1" ] || { echo "Usage: $0 /var/backups/ispbilling-upgrade/app-before-0.3.0-STAMP.tgz" >&2; exit 2; }
systemctl disable --now ispbilling-worker ispbilling-notice ispbilling-radius-reload.path 2>/dev/null || true
tar -xzf "$1" -C /opt
install -m 644 /opt/isp-billing/systemd/ispbilling.service /etc/systemd/system/ispbilling.service 2>/dev/null || true
systemctl daemon-reload
systemctl restart ispbilling
echo "Application files restored. FreeRADIUS config backup: /var/backups/ispbilling-upgrade/freeradius-*.tgz (restore manually if needed)."
