#!/bin/sh
# Fadenstack gate: starts nginx, and leaves when the service's network goes.
#
# The gate runs in its service's network namespace (network_mode: service:<name> in the compose file).
# A restart of the service (its restart policy, the console) gives the service a new namespace and
# leaves the gate in the old one, with the loopback interface only: the published port then reached
# nothing. The gate stops once that has lasted ten seconds, and its restart policy starts it again,
# in the service's new namespace. It waits because Docker cannot start it while the service is
# stopped, and gives up after that one try; `docker compose restart` restarts the gate itself right
# after the service, well within the wait. The compose file runs this script as the gate's
# entrypoint (sh, so it needs no exec bit) and mounts it read-only.

set -eu

faden_gate_watch() {
    gone=0
    while sleep 2; do
        if [ -n "$(ls /sys/class/net | grep -vx lo)" ]; then
            gone=0
            continue
        fi
        gone=$((gone + 2))
        if [ "$gone" -ge 10 ]; then
            echo "faden gate: the service's network is gone; stopping, to start again in its new one" >&2
            kill -TERM 1
            exit 0
        fi
    done
}

# A token check (bearer.conf) takes its token from its file only, never from the environment, and does
# not start without a usable one. Without GATE_TOKEN the entrypoint would leave "${GATE_TOKEN}" in the
# server block as it is, and that text would pass; an empty token would make "Bearer " pass. The
# characters are those deploy writes, so nothing else reaches the server block, and 43 of them at least
# (secrets.token_urlsafe(32)); deploy writes 64.
unset GATE_TOKEN
templates=${NGINX_ENVSUBST_TEMPLATE_DIR:-/etc/nginx/templates}
if [ -n "${GATE_TOKEN_FILE:-}" ] || grep -qs 'GATE_TOKEN}' "$templates"/*.template; then
    GATE_TOKEN=$(cat "${GATE_TOKEN_FILE:-/nonexistent}" 2>/dev/null || true)
    case "$GATE_TOKEN" in
        "" | *[!A-Za-z0-9_-]*) usable=no ;;
        *) [ "${#GATE_TOKEN}" -ge 43 ] && usable=yes || usable=no ;;
    esac
    if [ "$usable" = no ]; then
        echo "faden gate: no usable token in ${GATE_TOKEN_FILE:-GATE_TOKEN_FILE (not set)}; not starting" \
            "(faden up writes it from .env)" >&2
        exit 1
    fi
    export GATE_TOKEN
fi

faden_gate_watch &
# The image's own entrypoint fills the server block from /etc/nginx/templates, then runs nginx.
exec /docker-entrypoint.sh nginx -g 'daemon off;'
