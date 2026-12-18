#!/usr/bin/env bash
# Copy t3code.koplugin to a KOReader device over SSH.
#
# Usage:
#   ./scripts/install-ssh.sh <ssh-host> [remote-plugins-dir]
#
# Examples:
#   ./scripts/install-ssh.sh kindle
#   ./scripts/install-ssh.sh root@192.168.1.42 /mnt/onboard/.adds/koreader/plugins

set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <ssh-host> [remote-plugins-dir]" >&2
  echo "Default remote-plugins-dir: /mnt/us/koreader/plugins (Kindle)" >&2
  exit 1
fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLUGIN_DIR="$HERE/t3code.koplugin"
SSH_HOST="$1"
PLUGINS_BASE="${2:-/mnt/us/koreader/plugins}"
DEST="${PLUGINS_BASE%/}/t3code.koplugin"

if ! ssh -o ConnectTimeout=5 -o BatchMode=yes "$SSH_HOST" "test -d '$PLUGINS_BASE'"; then
  echo "Device '$SSH_HOST' is unreachable or '$PLUGINS_BASE' does not exist." >&2
  exit 1
fi

ssh "$SSH_HOST" "mkdir -p '$DEST'"
tar -C "$PLUGIN_DIR" -cf - _meta.lua main.lua | ssh "$SSH_HOST" "tar -C '$DEST' -xf -"
echo "Installed t3code.koplugin to $SSH_HOST:$DEST"
echo "Restart KOReader on your device, then open Tools -> T3 Code."
