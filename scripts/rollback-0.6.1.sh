#!/usr/bin/env bash
set -Eeuo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Run as root" >&2; exit 1; }
[ $# -eq 1 ] && [ -s "$1" ] || { echo "Usage: $0 /var/backups/ispbilling-upgrade/app-before-0.6.1-STAMP.tgz" >&2; exit 2; }
tar -xzf "$1" -C /opt && systemctl restart ispbilling ispbilling-worker && echo "Restored. DB tables remain (additive)."
