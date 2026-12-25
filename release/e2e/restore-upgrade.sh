#!/bin/bash
# The restore and upgrade test of a release, as an operator runs them. Needs a Linux machine with Docker and no
# other Fadenstack install on it (a CI runner, or a Docker-in-Docker container), python3, uv and curl. On a musl
# system (Alpine, the docker:dind image) also gcc, musl-dev, linux-headers and python3-dev: psutil builds there.
#
#   1. The release before: `uv tool install fadenstack==<from>`, then `faden deploy -y` with the images of its
#      registry. Deploy makes the backup key; its recovery key stays on the server, which restore uses.
#   2. Restore on <from>: rows of the test's own in every database, a snapshot, `faden backup`, more rows,
#      `faden restore`. The databases must equal the snapshot again.
#   3. Upgrade: <to>'s CLI, then `faden upgrade -y` (it takes its own backup first). Nothing may be lost. From
#      0.7.5 on, the upgrade also checks that Grafana, RabbitMQ and Langfuse have passwords of their own, that no
#      published Langfuse key is left, and that the stack's Langfuse project key still signs in.
#   4. Restore on <to>: backup, more rows, restore, equal again.
#
#   bash restore-upgrade.sh <from: a PyPI version> <to: a PyPI version or a wheel file> [work folder]
#
# TO_REGISTRY  where <to>'s images are, when they are not in the registry the install uses: a local registry for
#              a release that is not published yet (e.g. localhost:5000/fadenstack). Set in .env before the upgrade.
# ALLOW        more tables the services write to on their own while the test runs, as <db>.<schema>.<table>,
#              separated by spaces. Their row counts are reported, not judged. Langfuse's built-in rows
#              (evaluation templates, models and prices, dashboards) are always allowed.
#
# Refuses (exit 2) on a machine with a Fadenstack install, its faden command or its containers.
# Prints PASS, FAIL or SKIP per check and exits 1 on any FAIL. Never prints a password or key: the CLI's own
# output (deploy shows the admin's password) goes to logs in the work folder, and a failed step shows only its
# last lines, with every line that names a password or key left out.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
FROM=${1:?from: a PyPI version}
TO=${2:?to: a PyPI version or a wheel file}
WORK=${3:-$HOME/faden-e2e}
# Written by the services on their own at a start: Langfuse adds its built-in evaluation templates, models with
# their prices, and dashboards. A release whose Langfuse worker starts beside its web server (0.7.4) writes part of
# them at the first start and the rest at the next, such as the restore's restart.
LANGFUSE_OWN="langfuse.public.eval_templates langfuse.public.models langfuse.public.prices"
LANGFUSE_OWN="$LANGFUSE_OWN langfuse.public.pricing_tiers langfuse.public.dashboards langfuse.public.dashboard_widgets"
ALLOW="$LANGFUSE_OWN ${ALLOW:-}"
export PATH=$HOME/.local/bin:$PATH
# Never where Fadenstack is installed: the test puts its own CLI over any other (uv tool install --force), adds
# tables of its own to every database and restores over the install.
found=""
[ -e "${FADEN_CONFIG:-$HOME/.config/faden/faden.yaml}" ] && found="${FADEN_CONFIG:-$HOME/.config/faden/faden.yaml}"
[ -d "$HOME/fadenstack" ] && found="$found $HOME/fadenstack"
command -v faden > /dev/null 2>&1 && found="$found the faden command"
names=$(docker ps -a --format '{{.Names}}' 2>/dev/null | grep -E '^faden-' | head -3 | tr '\n' ' ')
[ -n "$names" ] && found="$found containers: $names"
if [ -n "$found" ]; then
  echo "REFUSED  this machine has Fadenstack on it ($found). Run the test on a machine of its own: a CI runner"
  echo "         or a Docker-in-Docker container."
  exit 2
fi
mkdir -p "$WORK/logs" "$WORK/snapshots" "$WORK/backups"
cd "$WORK" || exit 2
SNAP=(python3 "$HERE/snapshot.py")
failed=0

step() { echo; echo "=== $*"; }
pass() { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; failed=$((failed + 1)); }
skip() { echo "SKIP  $*"; }
# The last lines of a log, without a line that may hold a secret.
tail_clean() { tail -n "${2:-25}" "$1" | grep -v -i -E "passw|secret|token|recovery key|api.key|salt" || true; }
# A faden command, its output in logs/<name>.log; PASS or FAIL with the log's last lines.
run() {
  local name=$1; shift
  if "$@" > "logs/$name.log" 2>&1 < /dev/null; then
    pass "$name"
  else
    fail "$name (exit $?; logs/$name.log)"; tail_clean "logs/$name.log"
    return 1
  fi
}
install_cli() {
  if [ -f "$1" ]; then
    uv tool install -q --force "$1"
  else
    uv tool install -q --force --refresh "fadenstack==$1"
  fi
  faden --version | head -1
}
newest_backup() { ls -1td "$WORK"/backups/*/ 2>/dev/null | head -1; }
diff_snapshots() {  # expected actual --equal|--kept label [--plus <db>.<schema>.<table>=<n> ...]
  # shellcheck disable=SC2086  # ALLOW is a list
  if "${SNAP[@]}" diff "snapshots/$1.json" "snapshots/$2.json" "$3" "${@:5}" --allow $ALLOW; then
    pass "$4"
  else
    fail "$4"
  fi
}
install_dir() { python3 - <<'PY'
import os, pathlib, re
p = pathlib.Path(os.environ.get("FADEN_CONFIG") or pathlib.Path.home() / ".config/faden/faden.yaml")
m = re.search(r"^install_dir:\s*['\"]?([^'\"\n]+)", p.read_text(encoding="utf-8"), re.M) if p.exists() else None
print(m.group(1) if m else "")
PY
}
# Unhealthy, or restarting again and again: a service without a health check (Langfuse's web) shows only so.
unhealthy() {
  { docker ps --filter health=unhealthy --format '{{.Names}}'; docker ps --filter status=restarting --format '{{.Names}}'; } \
    | sort -u | tr '\n' ' '
}
restore_round() {  # label: probe, backup, more rows, restore, compare
  local label=$1 backup
  "${SNAP[@]}" take "snapshots/$label-before.json" || { fail "$label: snapshot before the backup"; return 1; }
  run "backup-$label" faden backup -y --output-dir "$WORK/backups" || return 1
  backup=$(newest_backup)
  [ -n "$backup" ] || { fail "backup-$label: no backup folder in $WORK/backups"; return 1; }
  "${SNAP[@]}" probe more || { fail "$label: rows after the backup (probe more)"; return 1; }
  "${SNAP[@]}" take "snapshots/$label-changed.json" || { fail "$label: snapshot after the new rows"; return 1; }
  if "${SNAP[@]}" diff "snapshots/$label-before.json" "snapshots/$label-changed.json" --equal > /dev/null; then
    fail "$label: the rows added after the backup do not show (the probe does not work)"
  fi
  run "restore-$label" faden restore "$backup" -y || return 1
  "${SNAP[@]}" take "snapshots/$label-restored.json" || { fail "$label: snapshot after the restore"; return 1; }
  # The restore records itself in the audit log once the data is back: one row more, and it is that one.
  diff_snapshots "$label-before" "$label-restored" --equal "$label: the restore gives back what the backup held" \
    --plus faden_backend.public.audit_events=1
  local last
  last=$(docker exec faden-postgres psql -U postgres -d faden_backend -X -q -t -A \
    -c "SELECT action FROM audit_events ORDER BY seq DESC LIMIT 1" 2>/dev/null)
  [ "$last" = backup.restore ] && pass "$label: the audit log's last event is the restore" \
    || fail "$label: the audit log's last event is '$last', not backup.restore"
  local bad; bad=$(unhealthy)
  [ -z "$bad" ] && pass "$label: no unhealthy or restarting container after the restore" \
    || fail "$label: unhealthy after the restore: $bad"
}
# The checks the 0.7.5 upgrade adds (own passwords, own Langfuse keys). They print names and states only.
own_keys_checks() {
  local env_file=$1
  python3 - "$env_file" <<'PY' && pass "Grafana, RabbitMQ and Langfuse have passwords of their own" \
    || fail "two or more of Grafana, RabbitMQ and Langfuse share a password"
import sys
env = dict(l.split("=", 1) for l in open(sys.argv[1], encoding="utf-8").read().splitlines() if "=" in l and not l.startswith("#"))
values = [env.get(k, "").strip() for k in ("GRAFANA_ADMIN_PASSWORD", "RABBITMQ_ADMIN_PASS", "LANGFUSE_INIT_USER_PASSWORD")]
sys.exit(0 if all(values) and len(set(values)) == len(values) else 1)
PY
  python3 - "$env_file" <<'PY' && pass "no published Langfuse key in .env" || fail "a published Langfuse key is left in .env"
import sys
env = dict(l.split("=", 1) for l in open(sys.argv[1], encoding="utf-8").read().splitlines() if "=" in l and not l.startswith("#"))
sys.exit(1 if env.get("LANGFUSE_SALT", "").strip() == "mysalt" or env.get("LANGFUSE_ENCRYPTION_KEY", "").strip() == "0" * 64 else 0)
PY
  local said rc
  said=$(faden secrets status 2>&1 < /dev/null); rc=$?
  said=$(printf '%s' "$said" | tr -s ' \n' '  ')  # the console wraps long lines
  if [ "$rc" -ne 0 ]; then
    fail "faden secrets status exited $rc"
  elif printf '%s' "$said" | grep -q "(Langfuse) are published defaults"; then
    fail "faden secrets status still warns about published Langfuse keys"
  else
    pass "faden secrets status: no published Langfuse key"
  fi
  # Loki's gate asks for FADEN_LOKI_TOKEN (shared/gate/bearer.conf): without it, 401.
  local code tries=0
  while :; do  # Loki may still be starting: up to three minutes
    code=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:3100/ready)
    case $code in 000|502|503) [ $((tries += 1)) -lt 36 ] && { sleep 5; continue; } ;; esac
    break
  done
  [ "$code" = 401 ] && pass "Loki's gate refuses a request without the token (401)" \
    || fail "Loki answered $code without the token, not 401"
  # Retention runs Loki's compactor, which also serves a delete API: even with the token it must refuse.
  # The token goes to curl on its standard input.
  code=$(python3 - "$env_file" <<'PY' | curl -s -o /dev/null -w '%{http_code}' -K - -X POST \
      'http://127.0.0.1:3100/loki/api/v1/delete?query=%7Bcontainer%3D~%22.%2B%22%7D&start=0'
import sys
env = dict(l.split("=", 1) for l in open(sys.argv[1], encoding="utf-8").read().splitlines() if "=" in l and not l.startswith("#"))
print(f'header = "Authorization: Bearer {env.get("FADEN_LOKI_TOKEN", "").strip()}"')
PY
)
  [ "$code" = 403 ] && pass "Loki's delete API refuses (403)" || fail "Loki's delete API answered $code, not 403"
}
# The stack's Langfuse project key signs in to Langfuse's API. The key goes to curl on its standard input.
langfuse_key_signs_in() {
  local env_file=$1 label=$2 code tries=0
  while :; do  # Langfuse may still be starting: up to five minutes
  code=$(python3 - "$env_file" <<'PY' | curl -s -o /dev/null -w '%{http_code}' -K - http://127.0.0.1:3002/api/public/projects
import sys
env = dict(l.split("=", 1) for l in open(sys.argv[1], encoding="utf-8").read().splitlines() if "=" in l and not l.startswith("#"))
pk, sk = env.get("LANGFUSE_INIT_PROJECT_PUBLIC_KEY", "").strip(), env.get("LANGFUSE_INIT_PROJECT_SECRET_KEY", "").strip()
print(f'user = "{pk}:{sk}"' if pk and sk else 'user = ":"')
PY
)
    case $code in 000|502|503) [ $((tries += 1)) -lt 60 ] && { sleep 5; continue; } ;; esac
    break
  done
  [ "$code" = 200 ] && pass "$label: the Langfuse project key signs in (HTTP 200)" \
    || fail "$label: the Langfuse project key does not sign in (HTTP $code)"
}
at_least_075() { python3 -c "import sys; v=[int(x) for x in sys.argv[1].split('.')[:3]]; sys.exit(0 if v >= [0, 7, 5] else 1)" "$1" 2>/dev/null; }

step "1. Fadenstack $FROM"
install_cli "$FROM" || { fail "install fadenstack $FROM"; exit 1; }
run "deploy-$FROM" faden deploy -y --runtime-images none --tls-name localhost || exit 1
INSTALL=$(install_dir)
[ -f "$INSTALL/.env" ] || { fail "no install found after deploy (faden.yaml names '$INSTALL')"; exit 1; }
echo "install: $INSTALL"
"${SNAP[@]}" probe add || { fail "rows of the test's own in every database (probe add)"; exit 1; }
langfuse_key_signs_in "$INSTALL/.env" "$FROM"

step "2. Restore on $FROM"
restore_round "on-$FROM"

step "3. Upgrade to $TO"
"${SNAP[@]}" take snapshots/pre-upgrade.json || { fail "snapshot before the upgrade"; exit 1; }
install_cli "$TO" > "logs/cli-$(basename "$TO").log" 2>&1 || { fail "install the CLI $TO"; exit 1; }
TO_VERSION=$(faden --version | grep -o -E '[0-9]+\.[0-9]+\.[0-9]+[^ ]*' | head -1)
echo "CLI $TO_VERSION"
if [ -n "${TO_REGISTRY:-}" ]; then
  if grep -q '^REGISTRY=' "$INSTALL/.env"; then
    sed -i "s#^REGISTRY=.*#REGISTRY=$TO_REGISTRY#" "$INSTALL/.env"
  else
    echo "REGISTRY=$TO_REGISTRY" >> "$INSTALL/.env"
  fi
  echo "images from $TO_REGISTRY"
fi
run "upgrade-$TO_VERSION" faden upgrade -y --runtime-images none || exit 1
"${SNAP[@]}" take snapshots/upgraded.json || { fail "snapshot after the upgrade"; exit 1; }
diff_snapshots pre-upgrade upgraded --kept "the upgrade loses no table and no row"
left=$(docker ps -a --format '{{.Names}} {{.Image}}' | grep -E '/fadenstack/[a-z-]+:' | grep -v -E ":$TO_VERSION(-[a-z]+)?\$" || true)
[ -z "$left" ] && pass "every Fadenstack container runs $TO_VERSION" || fail "containers on an earlier image: $left"
bad=$(unhealthy)
[ -z "$bad" ] && pass "no unhealthy or restarting container after the upgrade" || fail "unhealthy after the upgrade: $bad"
if at_least_075 "$TO_VERSION"; then
  own_keys_checks "$INSTALL/.env"
  langfuse_key_signs_in "$INSTALL/.env" "$TO_VERSION"
else
  skip "own passwords and Langfuse keys: they come with 0.7.5"
fi

step "4. Restore on $TO_VERSION"
restore_round "on-$TO_VERSION"

echo
if [ "$failed" -eq 0 ]; then echo "ALL PASSED ($FROM -> $TO_VERSION)"; exit 0; fi
echo "$failed FAILED ($FROM -> $TO_VERSION)"
exit 1
