#!/bin/sh
# Build the single-file agent for one Linux platform, or for this Mac.
#
# PyInstaller does not cross-compile: a linux-aarch64 build has to happen on
# linux-aarch64. A container gives that when the host can emulate the target,
# and it also pins the glibc the binary links against -- built on a newer
# distro than the node runs, the agent fails there with a GLIBC version error
# and nothing about that says "rebuild me somewhere older".
#
# When the host cannot produce the target at all -- an x86_64 workstation with
# no arm64 emulation, which is the usual case -- build it on a machine that
# is the target. --remote copies the source there, builds, and brings the
# binary back, leaving nothing behind.
#
#   sh build-binary.sh                             # this machine's arch
#   sh build-binary.sh linux-aarch64               # explicit, needs emulation
#   sh build-binary.sh linux-aarch64 --remote admin@spark-2
#   sh build-binary.sh linux-aarch64 --remote admin@spark-2 \
#        --ssh-key ~/.ssh/id_dgx_spark
#   sh build-binary.sh macos-arm64                 # on an Apple Silicon Mac
#
# A Mac build runs natively (no container can produce Mach-O) in a throwaway
# venv from the same hash-checked lock, unpacked (no UPX) and signed, which is
# what Apple Silicon needs to run it at all. FADEN_MAC_SIGNING picks how:
#
#   adhoc           (default) an ad-hoc signature: development builds, and
#                   the curl install, which sets no quarantine flag
#   hardened-adhoc  ad hoc under the hardened runtime with the release
#                   entitlements plus the library-validation exception ad hoc
#                   needs (macos/entitlements-hardened-adhoc.plist): proves
#                   the rest is enough, without an Apple account
#   developer-id    the release signature: FADEN_MAC_CODESIGN_IDENTITY names
#                   a "Developer ID Application: ... (TEAMID)" identity in the
#                   keychain; refused without one. macos-package.sh then makes
#                   the notarized pkg.
#
# The result lands in dist/, named the way /api/install/plan expects, with
# the licences of the third-party software bundled in it beside it:
#
#   dist/faden-agent-linux-aarch64
#   dist/faden-agent-linux-aarch64.THIRD-PARTY-NOTICES.txt
#
# That is the whole publish step. A backend running from this checkout reads
# dist/ directly, so every node install -- online or air-gapped -- verifies
# against the file you just built. There is no second copy to keep in step;
# there used to be, and the one being served fell a build behind in silence.
# A real deployment has no checkout, and points `agent_binary_dir` at
# wherever its binaries were placed.
set -eu

PLATFORM=""
REMOTE=""
SSH_KEY=""

while [ $# -gt 0 ]; do
  case "$1" in
    --remote) REMOTE="${2:-}"; shift ;;
    --ssh-key) SSH_KEY="${2:-}"; shift ;;
    -h|--help) sed -n '2,47p' "$0"; exit 0 ;;
    -*) echo "Unknown option: $1" >&2; exit 2 ;;
    *) PLATFORM="$1" ;;
  esac
  shift
done

if [ -z "$PLATFORM" ] && [ "$(uname -s)" = Darwin ]; then
  PLATFORM="macos-$(uname -m)"
fi
if [ -z "$PLATFORM" ]; then
  case "$(uname -m)" in
    x86_64|amd64) PLATFORM="linux-x86_64" ;;
    aarch64|arm64) PLATFORM="linux-aarch64" ;;
    *) echo "Unsupported architecture: $(uname -m)" >&2; exit 2 ;;
  esac
fi

case "$PLATFORM" in
  linux-x86_64) DOCKER_PLATFORM="linux/amd64" ;;
  linux-aarch64) DOCKER_PLATFORM="linux/arm64" ;;
  macos-arm64) DOCKER_PLATFORM="" ;;
  *) echo "Unknown platform: $PLATFORM" >&2; exit 2 ;;
esac

SRC=$(cd "$(dirname "$0")" && pwd)
ARTIFACT="faden-agent-$PLATFORM"

# ── a Mac, natively ────────────────────────────────────────────────────────

if [ "$PLATFORM" = macos-arm64 ]; then
  if [ "$(uname -s)" != Darwin ] || [ "$(uname -m)" != arm64 ]; then
    echo "ERROR: macos-arm64 builds on an Apple Silicon Mac only (PyInstaller does not cross-compile)." >&2
    exit 2
  fi
  if [ -n "$REMOTE" ]; then
    echo "ERROR: --remote builds Linux targets; run this on the Mac itself." >&2
    exit 2
  fi
  command -v uv >/dev/null 2>&1 || { echo "ERROR: the Mac build needs uv (https://docs.astral.sh/uv/)." >&2; exit 1; }
  SIGNING="${FADEN_MAC_SIGNING:-adhoc}"
  case "$SIGNING" in
    adhoc)
      unset FADEN_MAC_CODESIGN_IDENTITY FADEN_MAC_ENTITLEMENTS ;;
    hardened-adhoc)
      FADEN_MAC_CODESIGN_IDENTITY="-"
      FADEN_MAC_ENTITLEMENTS="$SRC/macos/entitlements-hardened-adhoc.plist" ;;
    developer-id)
      case "${FADEN_MAC_CODESIGN_IDENTITY:-}" in
        "Developer ID Application: "*) ;;
        *) echo "ERROR: FADEN_MAC_SIGNING=developer-id needs FADEN_MAC_CODESIGN_IDENTITY=\"Developer ID Application: <name> (<team>)\"." >&2
           exit 1 ;;
      esac
      security find-identity -v -p codesigning | grep -qF "\"$FADEN_MAC_CODESIGN_IDENTITY\"" || {
        echo "ERROR: no valid signing identity \"$FADEN_MAC_CODESIGN_IDENTITY\" in the keychain search list." >&2; exit 1; }
      FADEN_MAC_ENTITLEMENTS="$SRC/macos/entitlements.plist" ;;
    *) echo "ERROR: FADEN_MAC_SIGNING is adhoc, hardened-adhoc or developer-id, not $SIGNING." >&2; exit 2 ;;
  esac
  [ "$SIGNING" = adhoc ] || export FADEN_MAC_CODESIGN_IDENTITY FADEN_MAC_ENTITLEMENTS
  TOOLS=$(mktemp -d -t faden-build-XXXXXX)
  trap 'rm -rf "$TOOLS"' EXIT
  cd "$SRC"
  # The same steps as the container's, with the tools outside the source tree.
  # uv's own Python (python-build-standalone) and nothing else: a system or
  # Homebrew 3.12 links other libraries than the notices name.
  uv venv --quiet --managed-python --python 3.12 "$TOOLS/tools"
  uv pip install --quiet --no-config --python "$TOOLS/tools/bin/python" pip-licenses==5.5.5
  uv venv --quiet --managed-python --python 3.12 "$TOOLS/build"
  uv export --quiet --frozen --no-dev --no-emit-project --extra build -o "$TOOLS/build-requirements.txt"
  uv export --quiet --frozen --no-dev --no-emit-project --no-hashes -o "$TOOLS/requirements.txt"
  # --no-config: uv would otherwise add this project's [tool.uv] constraints, unpinned.
  uv pip install --quiet --no-config --python "$TOOLS/build/bin/python" --require-hashes -r "$TOOLS/build-requirements.txt"
  mkdir -p build dist
  "$TOOLS/build/bin/python" third_party_notices.py write "$TOOLS/requirements.txt" \
    build/THIRD-PARTY-NOTICES.txt --pip-licenses "$TOOLS/tools/bin/pip-licenses"
  # The app that gives the background jobs their name and icon in System Settings (darwin_service.install_app).
  sh macos/app/build.sh build/agent-app.zip
  "$TOOLS/build/bin/pyinstaller" --clean --noconfirm node_agent.spec
  "$TOOLS/build/bin/python" third_party_notices.py check dist/faden-agent "$TOOLS/requirements.txt"
  mv dist/faden-agent "dist/$ARTIFACT"
  cp build/THIRD-PARTY-NOTICES.txt "dist/$ARTIFACT.THIRD-PARTY-NOTICES.txt"
  # Refuse to hand out what a Mac would not run.
  file "dist/$ARTIFACT" | grep -q 'Mach-O 64-bit executable arm64' || {
    echo "ERROR: dist/$ARTIFACT is not an arm64 Mach-O executable." >&2; exit 1; }
  codesign --verify --strict "dist/$ARTIFACT" || {
    echo "ERROR: dist/$ARTIFACT carries no valid signature." >&2; exit 1; }
  if [ "$SIGNING" != adhoc ]; then
    codesign --display --verbose=2 "dist/$ARTIFACT" 2>&1 | grep -q 'flags=.*runtime' || {
      echo "ERROR: dist/$ARTIFACT is not signed with the hardened runtime." >&2; exit 1; }
  fi
  if [ "$SIGNING" = developer-id ]; then
    # The Developer ID and team it claims, not merely a valid signature.
    sh "$SRC/macos-package.sh" verify "dist/$ARTIFACT"
  fi
  # Starting it unpacks and loads every bundled library: under the hardened
  # runtime, this is where a missing entitlement shows.
  "dist/$ARTIFACT" --version
  "dist/$ARTIFACT" license >/dev/null
  "$TOOLS/build/bin/pyi-archive_viewer" --list "dist/$ARTIFACT" | grep -q "agent-app.zip" || {
    echo "ERROR: dist/$ARTIFACT carries no \"Fadenstack Agent.app\"." >&2; exit 1; }
  echo
  case "$SIGNING" in
    developer-id) echo "Built: $SRC/dist/$ARTIFACT (signed: $FADEN_MAC_CODESIGN_IDENTITY, hardened runtime)" ;;
    hardened-adhoc) echo "Built: $SRC/dist/$ARTIFACT (development build, ad-hoc signed, hardened runtime)" ;;
    *) echo "Built: $SRC/dist/$ARTIFACT (development build, ad-hoc signed)" ;;
  esac
  shasum -a 256 "$SRC/dist/$ARTIFACT"
  exit 0
fi

# The build itself, as one string, so the local and remote paths run exactly
# the same thing. A difference between them would show up as a binary that
# works in one place and not the other, which is the hardest kind to chase.
build_script() {
  cat <<BUILD
set -eu
# Git Bash rewrites anything that looks like a POSIX path in an argument, so
# "-w /src" reached the daemon as "C:/Program Files/Git/src" and every local
# build on Windows died before starting. MSYS_NO_PATHCONV stops that; it is
# an unset variable everywhere else, so the remote path is unchanged.
# The bind source has to go the other way -- the daemon wants C:/... , which
# is what "pwd -W" gives and which fails harmlessly into plain pwd on Linux.
SRCDIR=\$(pwd -W 2>/dev/null || pwd)
MSYS_NO_PATHCONV=1 docker run --rm --platform "$DOCKER_PLATFORM" -v "\$SRCDIR:/src" -w /src \\
  python:3.12-slim-bookworm sh -c '
    set -eu
    # PyInstaller reads the ELF it is bundling: without objdump it stops with
    # "On Linux, objdump is required", which is a build-host problem rather
    # than anything to do with the agent.
    apt-get update -qq && apt-get install -y -qq binutils >/dev/null
    # The tools that make the binary but are not in it, in a venv of their
    # own so they and their dependencies stay out of what PyInstaller sees.
    python -m venv /tmp/tools
    /tmp/tools/bin/pip install --quiet --no-cache-dir uv==0.10.6 pip-licenses==5.5.5
    # Exactly what uv.lock pins, hash-checked: the binary is the lock, not
    # whatever PyPI serves on the day. The agent itself is not installed --
    # PyInstaller reads it from the source tree.
    /tmp/tools/bin/uv export --quiet --frozen --no-dev --no-emit-project \\
      --extra build -o /tmp/build-requirements.txt
    /tmp/tools/bin/uv export --quiet --frozen --no-dev --no-emit-project \\
      --no-hashes -o /tmp/requirements.txt
    pip install --quiet --no-cache-dir --require-hashes -r /tmp/build-requirements.txt
    # The licences of everything bundled, into the binary and beside it.
    python third_party_notices.py write /tmp/requirements.txt \\
      build/THIRD-PARTY-NOTICES.txt --pip-licenses /tmp/tools/bin/pip-licenses
    pyinstaller --clean --noconfirm node_agent.spec
    python third_party_notices.py check dist/faden-agent /tmp/requirements.txt
    mv dist/faden-agent "dist/$ARTIFACT"
    cp build/THIRD-PARTY-NOTICES.txt "dist/$ARTIFACT.THIRD-PARTY-NOTICES.txt"
    # Hand the output back to whoever owns the source.
    #
    # The container is root and the source is a bind mount, so everything it
    # writes -- dist/, build/, the caches -- lands root-owned on the host.
    # On a remote build that left a directory the invoking user could not
    # delete, and the cleanup failed with nothing but "Permission denied".
    chown -R "\$(stat -c "%u:%g" /src)" /src
  '
BUILD
}

# ── local ──────────────────────────────────────────────────────────────────

if [ -z "$REMOTE" ]; then
  cd "$SRC"
  build_script | sh
  echo
  echo "Built: $SRC/dist/$ARTIFACT"
  sha256sum "$SRC/dist/$ARTIFACT" 2>/dev/null || shasum -a 256 "$SRC/dist/$ARTIFACT"
  exit 0
fi

# ── remote ─────────────────────────────────────────────────────────────────

SSH="ssh -o StrictHostKeyChecking=accept-new"
SCP="scp -o StrictHostKeyChecking=accept-new"
if [ -n "$SSH_KEY" ]; then
  SSH="$SSH -i $SSH_KEY"
  SCP="$SCP -i $SSH_KEY"
fi

echo "Building $PLATFORM on $REMOTE"

# Check before copying anything: a missing docker on the far end is a clearer
# failure here than half way through a build.
$SSH "$REMOTE" 'command -v docker >/dev/null' || {
  echo "ERROR: no docker on $REMOTE -- the build needs it." >&2
  exit 1
}

REMOTE_ARCH=$($SSH "$REMOTE" 'uname -m')
case "$PLATFORM:$REMOTE_ARCH" in
  linux-aarch64:aarch64|linux-aarch64:arm64|linux-x86_64:x86_64|linux-x86_64:amd64) ;;
  *)
    # Not fatal: the far end may emulate. Say so rather than silently
    # producing a binary for the wrong machine.
    echo "NOTE: $REMOTE is $REMOTE_ARCH, building $PLATFORM -- relies on emulation there."
    ;;
esac

REMOTE_DIR=$($SSH "$REMOTE" 'mktemp -d -t faden-build-XXXXXX')

# Clean up, and say so when it does not work.
#
# This was a trap ending in "|| true", which is how 36MB of source was left
# on a machine that had only lent us a CPU -- silently, because the one thing
# that would have reported it was the thing being suppressed.
cleanup_remote() {
  $SSH "$REMOTE" "rm -rf '$REMOTE_DIR'" >/dev/null 2>&1
  if $SSH "$REMOTE" "test -d '$REMOTE_DIR'" >/dev/null 2>&1; then
    echo "WARNING: could not remove $REMOTE:$REMOTE_DIR -- remove it by hand." >&2
    return 1
  fi
  return 0
}
# Only for the abnormal paths; the normal one calls it explicitly below, so a
# successful build reports a failed cleanup instead of exiting 0 regardless.
trap 'cleanup_remote >/dev/null 2>&1 || true' INT TERM

echo "  syncing source → $REMOTE:$REMOTE_DIR"
# tar over ssh rather than rsync: rsync is not on a Git Bash install and not
# guaranteed on a minimal node, ssh and tar are on both by definition.
# The excludes matter -- .venv alone is hundreds of megabytes and useless on
# the far side, and dist/ would ship a binary for the wrong architecture.
tar -C "$SRC" \
  --exclude=.venv --exclude=dist --exclude=build \
  --exclude=__pycache__ --exclude='*.pyc' --exclude=.git \
  -czf - . | $SSH "$REMOTE" "tar -C $REMOTE_DIR -xzf -"

echo "  building…"
if ! build_script | $SSH "$REMOTE" "cd $REMOTE_DIR && sh"; then
  echo "ERROR: the build failed on $REMOTE." >&2
  cleanup_remote || true
  exit 1
fi

echo "  fetching artifact"
mkdir -p "$SRC/dist"
for FILE in "$ARTIFACT" "$ARTIFACT.THIRD-PARTY-NOTICES.txt"; do
  if ! $SCP "$REMOTE:$REMOTE_DIR/dist/$FILE" "$SRC/dist/$FILE"; then
    echo "ERROR: built on $REMOTE but could not fetch $FILE." >&2
    echo "       Left $REMOTE:$REMOTE_DIR in place so it can be copied by hand." >&2
    exit 1
  fi
done

echo "  cleaning up $REMOTE"
cleanup_remote || true

echo
echo "Built on $REMOTE, fetched to: $SRC/dist/$ARTIFACT"
sha256sum "$SRC/dist/$ARTIFACT" 2>/dev/null || shasum -a 256 "$SRC/dist/$ARTIFACT"
