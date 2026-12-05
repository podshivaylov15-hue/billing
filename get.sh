#!/usr/bin/env bash
# ISP Billing — online installer.
#   curl -fsSL https://raw.githubusercontent.com/podshivaylov15-hue/billing/main/get.sh | sudo bash
# Downloads the repository, then runs install.sh (fresh server) or
# upgrade-0.11.2.sh (if /opt/isp-billing is already installed).
set -Eeuo pipefail
REPO="${ISPBILLING_REPO:-podshivaylov15-hue/billing}"
REF="${ISPBILLING_REF:-main}"
URL="https://github.com/${REPO}/archive/refs/heads/${REF}.tar.gz"

[ "$(id -u)" -eq 0 ] || { echo "Run as root: curl -fsSL ... | sudo bash" >&2; exit 1; }
command -v curl >/dev/null || { apt-get update && apt-get install -y curl; }
command -v tar  >/dev/null || { apt-get update && apt-get install -y tar; }

WORK="$(mktemp -d /tmp/ispbilling.XXXXXX)"
echo "Downloading $URL"
curl -fsSL "$URL" | tar -xz -C "$WORK" --strip-components=1
chmod +x "$WORK"/*.sh "$WORK"/scripts/*.sh 2>/dev/null || true
cd "$WORK"

# Interactive prompts must read from the terminal, not from the curl pipe.
TTY=/dev/null; if ( : </dev/tty ) 2>/dev/null; then TTY=/dev/tty; fi
if [ -f /opt/isp-billing/.env ]; then
  echo "Existing installation found: running upgrade-0.11.2.sh"
  bash ./upgrade-0.11.2.sh <"$TTY"
else
  echo "Fresh installation: running install.sh"
  bash ./install.sh <"$TTY"
fi
echo "Sources kept in $WORK"
