#!/bin/bash
# Removes Aura Collections from this Mac: the background service, the app icon, its Python and
# code. The data (database, uploads, backups) and settings are KEPT unless you add --delete-data.
#
#     bash "$HOME/Library/Application Support/Aura Collections/uninstall.sh" [--delete-data]
set -euo pipefail
HOME_DIR="${AURA_HOME:-$HOME/Library/Application Support/Aura Collections}"
LABEL="com.auracollections.app"

launchctl bootout "gui/$(id -u)/$LABEL" 2> /dev/null || true
rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
rm -rf "/Applications/Aura Collections.app" "$HOME/Applications/Aura Collections.app"
rm -rf "$HOME_DIR/runtime" "$HOME_DIR/app" "$HOME_DIR/logs"

if [ "${1:-}" = "--delete-data" ]; then
  rm -rf "$HOME_DIR"
  echo "Aura Collections removed, including all of its data."
else
  rm -f "$HOME_DIR/uninstall.sh"
  echo "Aura Collections removed. The data and settings are still in: $HOME_DIR"
fi
