#!/bin/sh
# Build MemConstruct.app in /Applications, and start it now and at each login.
# Usage: macos/install.sh [remove]
# Set MEMC to use another memc. The default is the memc of this checkout.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
app=/Applications/MemConstruct.app
label=local.mem-construct.tray
agent="$HOME/Library/LaunchAgents/$label.plist"
domain="gui/$(id -u)"

# Stop the app. launchd refuses a new start of the label until the old job is gone.
stop_app() {
  launchctl bootout "$domain/$label" 2>/dev/null || true
  tries=0
  while launchctl print "$domain/$label" >/dev/null 2>&1; do
    if [ "$tries" -ge 50 ]; then
      echo "launchd still runs $label. Stop it, and try again." >&2
      return 1
    fi
    sleep 0.2
    tries=$((tries + 1))
  done
}

app_pid() {
  launchctl print "$domain/$label" 2>/dev/null | sed -n 's/^[[:space:]]*pid = //p' | head -n 1
}

# The app is ready when its memc ui server listens. memc ui binds its port before it prints the address.
app_ready() {
  tries=0
  while [ "$tries" -lt 60 ]; do
    pid=$(app_pid)
    for child in $(pgrep -P "${pid:-0}" 2>/dev/null); do
      if lsof -a -p "$child" -iTCP -sTCP:LISTEN >/dev/null 2>&1; then return 0; fi
    done
    sleep 0.25
    tries=$((tries + 1))
  done
  return 1
}

if [ "${1:-}" = remove ]; then
  stop_app
  rm -f "$agent"
  rm -rf "$app"
  echo "Removed $app and its login item."
  exit 0
fi

memc=${MEMC:-$(dirname "$here")/.venv/bin/memc}
if [ ! -x "$memc" ]; then
  echo "Cannot find memc at $memc. Run make setup, or set MEMC." >&2
  exit 1
fi
# The login item starts in another folder, so save an absolute path.
memc="$(cd "$(dirname "$memc")" && pwd)/$(basename "$memc")"

# Build in a temporary folder, so a failed build keeps the app that runs now.
build=$(mktemp -d)
trap 'rm -rf "$build"' EXIT

# The bundle: an Info.plist that keeps the app out of the Dock, the icon, the program, and an ad-hoc signature.
bundle="$build/MemConstruct.app"
mkdir -p "$bundle/Contents/MacOS" "$bundle/Contents/Resources"
swift "$here/make_icon.swift" "$build/AppIcon.iconset"
iconutil -c icns "$build/AppIcon.iconset" -o "$bundle/Contents/Resources/AppIcon.icns"
plist="$bundle/Contents/Info.plist"
plutil -create xml1 "$plist"
plutil -insert CFBundleIdentifier -string "$label" "$plist"
plutil -insert CFBundleName -string MemConstruct "$plist"
plutil -insert CFBundleExecutable -string MemConstruct "$plist"
plutil -insert CFBundleIconFile -string AppIcon "$plist"
plutil -insert CFBundlePackageType -string APPL "$plist"
plutil -insert CFBundleShortVersionString -string 1.0 "$plist"
plutil -insert LSUIElement -bool true "$plist"
plutil -insert LSMinimumSystemVersion -string 13.0 "$plist"
plutil -insert MemcPath -string "$memc" "$plist"
plutil -insert Checkout -string "$(dirname "$here")" "$plist"
plutil -insert Revision -string "$(git -C "$here" rev-parse HEAD || echo unknown)" "$plist"
cp "$here/update.sh" "$bundle/Contents/Resources/update.sh"
swiftc -O "$here/MemConstructTray.swift" -o "$bundle/Contents/MacOS/MemConstruct"
codesign --force --sign - "$bundle"

# The login item. memc ui runs Git, and it reads the MEMORY_* settings of this shell.
item="$build/$label.plist"
plutil -create xml1 "$item"
plutil -insert Label -string "$label" "$item"
plutil -insert ProgramArguments -array "$item"
plutil -insert ProgramArguments.0 -string "$app/Contents/MacOS/MemConstruct" "$item"
plutil -insert RunAtLoad -bool true "$item"
plutil -insert ProcessType -string Interactive "$item"
plutil -insert KeepAlive -dictionary "$item"
plutil -insert KeepAlive.SuccessfulExit -bool false "$item"
plutil -insert StandardErrorPath -string "$HOME/Library/Logs/MemConstruct.log" "$item"
plutil -insert EnvironmentVariables -dictionary "$item"
plutil -insert EnvironmentVariables.PATH -string "$PATH" "$item"
for name in $(env | sed -n 's/^\(MEMORY_[A-Z0-9_]*\)=.*/\1/p'); do
  plutil -insert "EnvironmentVariables.$name" -string "$(printenv "$name")" "$item"
done

# Keep the login environment when launchd runs the updater.
manual=0
if [ "${1:-}" = update ]; then
  if [ -f "$agent" ]; then cp "$agent" "$item"; else manual=1; fi
fi

# Replace the installed app. Keep the old app and login item until the new app is ready.
old="$build/old"
mkdir -p "$(dirname "$agent")" "$old"
stop_app

# Each step records what it changed, so a restore undoes only those changes.
saved_app=0 saved_agent=0 placed_app=0 placed_agent=0

install_new() {
  if [ -e "$app" ]; then mv "$app" "$old/app" || return 1; saved_app=1; fi
  if [ -e "$agent" ]; then mv "$agent" "$old/agent.plist" || return 1; saved_agent=1; fi
  mv "$bundle" "$app" || return 1
  placed_app=1
  if [ "$manual" = 1 ]; then
    open "$app"
    return $?
  fi
  cp "$item" "$agent" || return 1
  placed_agent=1
  launchctl bootstrap "$domain" "$agent" && app_ready
}

restore_old() {
  stop_app || return 1
  if [ "$placed_app" = 1 ]; then rm -rf "$app" || return 1; fi
  if [ "$placed_agent" = 1 ]; then rm -f "$agent" || return 1; fi
  if [ "$saved_app" = 1 ]; then mv "$old/app" "$app" || return 1; fi
  if [ "$saved_agent" = 1 ]; then
    mv "$old/agent.plist" "$agent" || return 1
    launchctl bootstrap "$domain" "$agent" || return 1
  fi
}

if ! install_new; then
  echo "The new app did not start. See ~/Library/Logs/MemConstruct.log. Restoring the old app." >&2
  if ! restore_old; then
    trap - EXIT  # Keep the backup.
    echo "Could not restore the old app. Its copy is in $old." >&2
  fi
  exit 1
fi
if [ "$manual" = 1 ]; then exit 0; fi
echo "Started $app. It starts again at each login. Remove it with: macos/install.sh remove"
