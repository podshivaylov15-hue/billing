#!/usr/bin/env bash
set -Eeuo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run as root" >&2; exit 1; }
[ $# -ge 1 ] && [ -s "$1" ] || { echo "Usage: $0 /var/backups/ispbilling-upgrade/app-before-0.11.2-STAMP.tgz [/var/backups/ispbilling-upgrade/ispbilling-site-STAMP.bak]" >&2; exit 2; }
tar -xzf "$1" -C /opt
if [ $# -ge 2 ] && [ -s "$2" ]; then cp -a "$2" /etc/freeradius/3.0/sites-available/ispbilling && systemctl restart freeradius; fi
systemctl restart ispbilling ispbilling-worker && echo "Restored. DB tables/columns remain (additive; charge_mode 'prepaid' will be rejected by old code, set it back to 'cycle' first if used)."
