#!/bin/bash
# Aura Collections: one-time setup on the owner's Mac. Run it yourself, in Terminal on that Mac:
#
#     curl -fsSL __RELAY_URL__/install.sh | bash
#
# It asks for the relay token (the relay's CLIENT_TOKEN on Render) and, optionally, a test number.
# It installs a private Python, the app, a background service that starts at login, and an
# "Aura Collections" app in Applications. Nothing outside the user's own Library and the app
# icon is touched, and no administrator password is needed.
#
# Safe to run again: data and settings are kept; the app, its Python and the service are repaired.
# Remove with:  bash "$HOME/Library/Application Support/Aura Collections/uninstall.sh"
set -euo pipefail

RELAY_URL="${RELAY_URL:-__RELAY_URL__}"
HOME_DIR="${AURA_HOME:-$HOME/Library/Application Support/Aura Collections}"
LABEL="com.auracollections.app"
PLIST="${AURA_PLIST:-$HOME/Library/LaunchAgents/$LABEL.plist}"
PORT="${AURA_PORT:-8765}"
PY_TAG="20261001"
PY_VERSION="3.12.15"

say()  { printf '\n\033[1m%s\033[0m\n' "$*"; }
fail() { printf '\n\033[31mSetup stopped: %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(uname -s)" = "Darwin" ] || fail "this installer is for macOS"
case "$(uname -m)" in
  arm64)  PY_ARCH=aarch64; PY_SHA=f1ee170bd7bb45bea526c4f9489b41f9c5d978c4cd7a08fd11809de56c39b736 ;;
  x86_64) PY_ARCH=x86_64;  PY_SHA=f350524f5b80b9e1aeb25e39570e59f75edb6926582dc8f6edf2d0c744a7997c ;;
  *) fail "unsupported Mac processor: $(uname -m)" ;;
esac
case "$RELAY_URL" in
  https://*|http://127.0.0.1*) ;;
  *) fail "the relay address looks wrong: $RELAY_URL" ;;
esac

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$HOME_DIR/runtime" "$HOME_DIR/app/versions" "$HOME_DIR/logs" "$HOME_DIR/data"
chmod 700 "$HOME_DIR"

# ---- settings (kept on re-runs) -------------------------------------------------------
ENV_FILE="$HOME_DIR/.env"
if [ -f "$ENV_FILE" ] && grep -q '^RELAY_TOKEN=.' "$ENV_FILE"; then
  say "Keeping the existing settings"
  TOKEN="$(grep '^RELAY_TOKEN=' "$ENV_FILE" | head -1 | cut -d= -f2-)"
  PORT="$(grep '^PORT=' "$ENV_FILE" | head -1 | cut -d= -f2- || true)"; PORT="${PORT:-8765}"
else
  printf 'Relay token (CLIENT_TOKEN from Render; what you type is hidden): ' > /dev/tty
  read -rs TOKEN < /dev/tty; echo > /dev/tty
  [ -n "$TOKEN" ] || fail "no token entered"
  printf 'Test number for test calls, or Enter to call real customers: ' > /dev/tty
  read -r TEST_NUMBER < /dev/tty
  ( umask 077; printf 'RELAY_URL=%s\nRELAY_TOKEN=%s\nTEST_DIAL_NUMBER=%s\nPORT=%s\n' \
      "$RELAY_URL" "$TOKEN" "$TEST_NUMBER" "$PORT" > "$ENV_FILE" )
fi
chmod 600 "$ENV_FILE"
AUTH="Authorization: Bearer $TOKEN"

say "Checking the relay (it can take up to a minute to wake up)"
curl -fsS --retry 2 --retry-delay 5 -m 90 -H "$AUTH" "$RELAY_URL/v1/ping" > /dev/null \
  || fail "the relay can't be reached or rejected the token"

# ---- private Python -------------------------------------------------------------------
if [ ! -x "$HOME_DIR/runtime/python/bin/python3" ]; then
  say "Installing Python $PY_VERSION for this app only"
  NAME="cpython-$PY_VERSION%2B$PY_TAG-$PY_ARCH-apple-darwin-install_only.tar.gz"
  curl -fL --retry 3 -o "$TMP/python.tgz" \
    "https://github.com/astral-sh/python-build-standalone/releases/download/$PY_TAG/$NAME"
  echo "$PY_SHA  $TMP/python.tgz" | shasum -a 256 -c - > /dev/null || fail "the Python download failed its checksum"
  tar -xzf "$TMP/python.tgz" -C "$HOME_DIR/runtime"                # creates runtime/python
fi
[ -x "$HOME_DIR/runtime/env/bin/python" ] || "$HOME_DIR/runtime/python/bin/python3" -m venv "$HOME_DIR/runtime/env"
PY="$HOME_DIR/runtime/env/bin/python"

# ---- the app --------------------------------------------------------------------------
say "Downloading the app"
curl -fsS --retry 3 -m 300 -H "$AUTH" -D "$TMP/headers" -o "$TMP/app.zip" "$RELAY_URL/v1/app/bundle" \
  || fail "the app couldn't be downloaded"
SHA="$(grep -i '^x-bundle-sha256:' "$TMP/headers" | tr -d '\r' | awk '{print $2}')"
[ -n "$SHA" ] && [ "$(shasum -a 256 "$TMP/app.zip" | awk '{print $1}')" = "$SHA" ] \
  || fail "the app download failed its checksum"
VER="${SHA:0:16}"
if [ ! -f "$HOME_DIR/app/versions/$VER/VERSION" ]; then
  rm -rf "$HOME_DIR/app/versions/.$VER.tmp" "$HOME_DIR/app/versions/$VER"
  mkdir -p "$HOME_DIR/app/versions/.$VER.tmp"
  unzip -q "$TMP/app.zip" -d "$HOME_DIR/app/versions/.$VER.tmp"
  echo "$VER" > "$HOME_DIR/app/versions/.$VER.tmp/VERSION"
  mv "$HOME_DIR/app/versions/.$VER.tmp" "$HOME_DIR/app/versions/$VER"
fi
say "Installing the app's libraries"
"$PY" -m pip install -q --disable-pip-version-check -r "$HOME_DIR/app/versions/$VER/requirements.txt" \
  || fail "the app's libraries couldn't be installed (is the internet connected?)"
ln -sfn "versions/$VER" "$HOME_DIR/app/current"
printf '{"current": "%s", "previous": null, "bad": []}\n' "$VER" > "$HOME_DIR/app/state.json"
cp "$HOME_DIR/app/versions/$VER/mac/launcher.py" "$HOME_DIR/runtime/launcher.py"
cp "$HOME_DIR/app/versions/$VER/mac/uninstall.sh" "$HOME_DIR/uninstall.sh"
chmod +x "$HOME_DIR/uninstall.sh"

# ---- background service: starts at login, restarted if it stops ------------------------
say "Setting it to start automatically"
mkdir -p "$(dirname "$PLIST")"
cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$PY</string><string>-B</string><string>$HOME_DIR/runtime/launcher.py</string></array>
  <key>EnvironmentVariables</key>
  <dict><key>AURA_HOME</key><string>$HOME_DIR</string></dict>
  <key>AssociatedBundleIdentifiers</key><string>com.auracollections.open</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$HOME_DIR/logs/launcher.out</string>
  <key>StandardErrorPath</key><string>$HOME_DIR/logs/launcher.out</string>
</dict>
</plist>
PLIST
if [ -z "${AURA_NO_LAUNCHD:-}" ]; then                     # AURA_NO_LAUNCHD: write it, don't register it
  launchctl bootout "gui/$(id -u)/$LABEL" 2> /dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
fi

# ---- the app icon -----------------------------------------------------------------------
APPS="${AURA_APPS_DIR:-/Applications}"
mkdir -p "$APPS" 2> /dev/null || true
[ -w "$APPS" ] || { APPS="$HOME/Applications"; mkdir -p "$APPS"; }   # /Applications not writable
BUNDLE="$APPS/Aura Collections.app"
rm -rf "$BUNDLE"
mkdir -p "$BUNDLE/Contents/MacOS"
cat > "$BUNDLE/Contents/Info.plist" <<INFO
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Aura Collections</string>
  <key>CFBundleDisplayName</key><string>Aura Collections</string>
  <key>CFBundleIdentifier</key><string>com.auracollections.open</string>
  <key>CFBundleExecutable</key><string>open-dashboard</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
</dict>
</plist>
INFO
cat > "$BUNDLE/Contents/MacOS/open-dashboard" <<OPEN
#!/bin/bash
# Opens the dashboard, starting the background service first if it isn't running.
URL="http://127.0.0.1:$PORT"
if ! curl -fs -m 2 "\$URL/health" > /dev/null; then
  launchctl kickstart "gui/\$(id -u)/$LABEL" > /dev/null 2>&1 || true
  for _ in \$(seq 1 45); do curl -fs -m 1 "\$URL/health" > /dev/null && break; sleep 1; done
fi
open "\$URL"
OPEN
chmod +x "$BUNDLE/Contents/MacOS/open-dashboard"

# ---- start ------------------------------------------------------------------------------
if [ -z "${AURA_NO_LAUNCHD:-}" ]; then
  say "Starting"
  for _ in $(seq 1 90); do curl -fs -m 2 "http://127.0.0.1:$PORT/health" > /dev/null && break; sleep 1; done
  curl -fs -m 2 "http://127.0.0.1:$PORT/health" > /dev/null \
    || fail "the app didn't start; see $HOME_DIR/logs/app.log and launcher.log"
  open "http://127.0.0.1:$PORT"
fi

say "Aura Collections is installed (version $VER)"
cat <<DONE
  Open it:        "Aura Collections" in $APPS (drag it to the Dock to keep it handy)
  Address:        http://127.0.0.1:$PORT  (this Mac only)
  Data:           $HOME_DIR
  Logs:           $HOME_DIR/logs
  Updates:        automatic; checked every 15 minutes, applied when no calls are running
  Remove:         bash "$HOME_DIR/uninstall.sh"   (keeps the data unless you add --delete-data)
DONE
