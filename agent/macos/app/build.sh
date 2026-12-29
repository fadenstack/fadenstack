#!/bin/sh
# Build "Fadenstack Agent.app" and zip it for the agent's binary (node_agent.spec), whose installer puts it
# beside the agent (darwin_service.install_app). It only gives the agent's background jobs a name and an icon.
#
#   sh macos/app/build.sh OUT.zip
#
# Signed like the binary: FADEN_MAC_CODESIGN_IDENTITY names the identity, unset or "-" is ad hoc. macOS uses the
# app for a job only when both carry the same team, so an ad-hoc build shows no name.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
OUT=${1:?usage: build.sh OUT.zip}
IDENTITY="${FADEN_MAC_CODESIGN_IDENTITY:--}"
VERSION=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' "$HERE/../../faden_agent/__init__.py")
[ -n "$VERSION" ] || { echo "ERROR: no __version__ in faden_agent/__init__.py" >&2; exit 1; }

umask 022
WORK=$(mktemp -d -t faden-app)
trap 'rm -rf "$WORK"' EXIT
APP="$WORK/Fadenstack Agent.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
xcrun clang -arch arm64 -mmacosx-version-min=26.0 -Os -Wall -Werror -o "$APP/Contents/MacOS/fadenstack-agent" "$HERE/main.c"
cp -X "$HERE/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"
cp -X "$HERE/Info.plist" "$APP/Contents/Info.plist"
for key in CFBundleShortVersionString CFBundleVersion; do
  /usr/libexec/PlistBuddy -c "Set :$key $VERSION" "$APP/Contents/Info.plist"
done
chmod -R u=rwX,go=rX "$APP"
xattr -cr "$APP"
if [ "$IDENTITY" = "-" ]; then
  codesign --force --options runtime --sign - "$APP"
else
  codesign --force --options runtime --timestamp --sign "$IDENTITY" "$APP"
fi
codesign --verify --strict "$APP"
rm -f "$OUT"
ditto -c -k --norsrc --noextattr --keepParent "$APP" "$OUT"
echo "app: $OUT (version $VERSION)"
